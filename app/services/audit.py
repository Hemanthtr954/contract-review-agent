import json

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog


async def log(
    db: AsyncSession,
    *,
    stage: str,
    action: str,
    actor: str = "system",
    task_id: str | None = None,
    document_id: str | None = None,
    llm_model: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: int = 0,
    confidence: float | None = None,
    detail: dict | None = None,
) -> None:
    entry = AuditLog(
        task_id=task_id,
        document_id=document_id,
        stage=stage,
        action=action,
        actor=actor,
        llm_model=llm_model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency_ms,
        confidence=confidence,
        detail=json.dumps(detail) if detail else None,
    )
    db.add(entry)
    await db.flush()
