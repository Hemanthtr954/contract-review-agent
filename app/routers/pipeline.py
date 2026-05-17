import asyncio
import json
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import SessionLocal, get_db
from app.models.task import PipelineTask, TaskStatus
from app.models.audit import AuditLog
from app.pipeline.orchestrator import PipelineOrchestrator

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/pipeline", tags=["pipeline"])


async def _run_pipeline_background(task_id: str) -> None:
    """Run in background so the HTTP response returns immediately."""
    async with SessionLocal() as db:
        try:
            orchestrator = PipelineOrchestrator(db)
            await orchestrator.run(task_id)
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.error("Pipeline failed for task %s: %s", task_id, exc)


@router.post("/{task_id}/run", status_code=202)
async def run_pipeline(
    task_id: str,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(PipelineTask).where(PipelineTask.id == task_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    if task.status == TaskStatus.COMPLETED:
        raise HTTPException(status_code=409, detail="Task already completed")

    if task.status == TaskStatus.DLQ:
        raise HTTPException(status_code=409, detail="Task is in dead-letter queue — inspect errors before retrying")

    # Set to pending so the background worker picks it up
    task.status = TaskStatus.RUNNING
    await db.flush()

    background_tasks.add_task(_run_pipeline_background, task_id)

    return {
        "task_id": task_id,
        "status": "accepted",
        "message": "Pipeline started. Poll GET /pipeline/{task_id}/status for updates.",
    }


@router.get("/{task_id}/status")
async def get_task_status(task_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(PipelineTask).where(PipelineTask.id == task_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    stage_results = json.loads(task.stage_results or "{}")
    completed_stages = list(stage_results.keys())

    return {
        "task_id": task.id,
        "document_id": task.document_id,
        "status": task.status,
        "current_stage": task.current_stage,
        "completed_stages": completed_stages,
        "retry_count": task.retry_count,
        "error_message": task.error_message,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "completed_at": task.completed_at,
    }


@router.get("/{task_id}/report")
async def get_report(task_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(PipelineTask).where(PipelineTask.id == task_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    if task.status != TaskStatus.COMPLETED:
        raise HTTPException(status_code=409, detail=f"Task not yet completed (status={task.status})")

    stage_results = json.loads(task.stage_results or "{}")
    return stage_results.get("report", {})


@router.get("/{task_id}/audit")
async def get_audit_log(task_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(AuditLog)
        .where(AuditLog.task_id == task_id)
        .order_by(AuditLog.timestamp.asc())
    )
    logs = result.scalars().all()
    return [
        {
            "id": log.id,
            "stage": log.stage,
            "action": log.action,
            "actor": log.actor,
            "llm_model": log.llm_model,
            "prompt_tokens": log.prompt_tokens,
            "completion_tokens": log.completion_tokens,
            "latency_ms": log.latency_ms,
            "confidence": log.confidence,
            "timestamp": log.timestamp,
        }
        for log in logs
    ]


@router.post("/{task_id}/resume", status_code=202)
async def resume_pipeline(
    task_id: str,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Resume a pipeline halted at the human review gate."""
    result = await db.execute(select(PipelineTask).where(PipelineTask.id == task_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    if task.status != TaskStatus.AWAITING_REVIEW:
        raise HTTPException(status_code=409, detail=f"Task is not awaiting review (status={task.status})")

    task.status = TaskStatus.RUNNING
    await db.flush()

    background_tasks.add_task(_run_pipeline_background, task_id)

    return {"task_id": task_id, "status": "resuming"}
