from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.review import HumanReviewItem, ReviewStatus
from app.services import audit

router = APIRouter(prefix="/review", tags=["review"])


class ReviewDecision(BaseModel):
    status: ReviewStatus  # "approved" or "corrected"
    reviewed_value: str | None = None
    reviewer_note: str | None = None
    reviewed_by: str = "reviewer"


@router.get("/pending")
async def list_pending(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(HumanReviewItem)
        .where(HumanReviewItem.status == ReviewStatus.PENDING)
        .order_by(HumanReviewItem.confidence.asc())  # lowest confidence first
    )
    items = result.scalars().all()
    return [
        {
            "id": i.id,
            "task_id": i.task_id,
            "document_id": i.document_id,
            "field_name": i.field_name,
            "context_excerpt": i.context_excerpt,
            "ai_value": i.ai_value,
            "confidence": i.confidence,
            "created_at": i.created_at,
        }
        for i in items
    ]


@router.post("/{item_id}/decide")
async def decide(
    item_id: str,
    decision: ReviewDecision,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(HumanReviewItem).where(HumanReviewItem.id == item_id)
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Review item not found")

    if item.status != ReviewStatus.PENDING:
        raise HTTPException(status_code=409, detail="Item already reviewed")

    if decision.status == ReviewStatus.CORRECTED and not decision.reviewed_value:
        raise HTTPException(status_code=422, detail="reviewed_value required when status=corrected")

    item.status = decision.status
    item.reviewed_value = decision.reviewed_value or item.ai_value
    item.reviewer_note = decision.reviewer_note
    item.reviewed_by = decision.reviewed_by
    item.reviewed_at = datetime.now(timezone.utc)
    await db.flush()

    await audit.log(
        db,
        task_id=item.task_id,
        document_id=item.document_id,
        stage="human_gate",
        action="item_reviewed",
        actor=decision.reviewed_by,
        detail={
            "item_id": item_id,
            "field": item.field_name,
            "decision": decision.status,
            "corrected": decision.status == ReviewStatus.CORRECTED,
        },
    )

    return {"item_id": item_id, "status": item.status, "message": "Review recorded."}


@router.get("/task/{task_id}")
async def list_task_reviews(task_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(HumanReviewItem)
        .where(HumanReviewItem.task_id == task_id)
        .order_by(HumanReviewItem.created_at.asc())
    )
    items = result.scalars().all()
    return [
        {
            "id": i.id,
            "field_name": i.field_name,
            "ai_value": i.ai_value,
            "confidence": i.confidence,
            "status": i.status,
            "reviewed_value": i.reviewed_value,
            "reviewed_by": i.reviewed_by,
            "reviewed_at": i.reviewed_at,
        }
        for i in items
    ]
