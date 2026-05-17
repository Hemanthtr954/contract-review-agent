import json
import logging
from abc import ABC, abstractmethod
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.task import PipelineTask, TaskStatus
from app.services import audit

logger = logging.getLogger(__name__)


class AgentError(Exception):
    pass


class BaseAgent(ABC):
    """
    Every pipeline stage inherits from this.

    Guarantees:
    - Idempotent: if stage result already exists in checkpoint, returns it immediately.
    - Retry-aware: caller increments retry_count; after MAX_STAGE_RETRIES the task goes to DLQ.
    - Audit: every run (success or failure) is written to audit_logs before returning.
    """

    stage_name: str  # subclasses must set this

    def __init__(self, db: AsyncSession):
        self.db = db

    async def run(self, task_id: str, document_content: str) -> dict:
        task = await self._load_task(task_id)

        # Idempotency: skip if this stage already completed
        stage_results = json.loads(task.stage_results or "{}")
        if self.stage_name in stage_results:
            logger.info("Stage %s already complete for task %s — skipping", self.stage_name, task_id)
            return stage_results[self.stage_name]

        # Check retry budget
        if task.retry_count >= settings.max_stage_retries:
            await self._move_to_dlq(task, f"Exceeded max retries on stage {self.stage_name}")
            raise AgentError(f"Task {task_id} moved to DLQ after {task.retry_count} retries")

        # Mark stage as running
        task.current_stage = self.stage_name
        task.status = TaskStatus.RUNNING
        await self.db.flush()

        try:
            result = await self._execute(task_id, document_content, stage_results)
        except Exception as exc:
            task.retry_count += 1
            task.error_message = str(exc)
            await self.db.flush()
            await audit.log(
                self.db,
                task_id=task_id,
                stage=self.stage_name,
                action="stage_failed",
                detail={"error": str(exc), "retry_count": task.retry_count},
            )
            raise

        # Checkpoint: save result
        stage_results[self.stage_name] = result
        task.stage_results = json.dumps(stage_results)
        task.error_message = None
        await self.db.flush()

        await audit.log(
            self.db,
            task_id=task_id,
            stage=self.stage_name,
            action="stage_completed",
            detail={"result_keys": list(result.keys()) if isinstance(result, dict) else None},
        )

        return result

    @abstractmethod
    async def _execute(self, task_id: str, document_content: str, prior_results: dict) -> dict:
        """Run the actual agent logic. Must return a JSON-serializable dict."""

    async def _load_task(self, task_id: str) -> PipelineTask:
        result = await self.db.execute(
            select(PipelineTask).where(PipelineTask.id == task_id)
        )
        task = result.scalar_one_or_none()
        if task is None:
            raise AgentError(f"Task {task_id} not found")
        return task

    async def _move_to_dlq(self, task: PipelineTask, reason: str) -> None:
        task.status = TaskStatus.DLQ
        task.error_message = reason
        task.completed_at = datetime.now(timezone.utc)
        await self.db.flush()
        await audit.log(
            self.db,
            task_id=task.id,
            stage=self.stage_name,
            action="moved_to_dlq",
            detail={"reason": reason},
        )
        logger.error("Task %s moved to DLQ: %s", task.id, reason)
