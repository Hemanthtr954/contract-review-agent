import json
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.extractor import ClauseExtractorAgent
from app.agents.risk_assessor import RiskAssessorAgent
from app.agents.summarizer import SummarizerAgent
from app.models.document import Document
from app.models.review import HumanReviewItem, ReviewStatus
from app.models.task import PipelineTask, TaskStage, TaskStatus
from app.services import audit

logger = logging.getLogger(__name__)


class PipelineOrchestrator:
    """
    Runs a contract review pipeline with full stage checkpointing.

    If the process crashes at any stage, calling run() again with the same
    task_id resumes from exactly where it left off — completed stages are
    skipped, in-progress stages restart from the beginning of that stage.

    Stage order:
      INGEST → EXTRACT → RISK → HUMAN_GATE → REPORT → DONE
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def run(self, task_id: str) -> dict:
        task = await self._load_task(task_id)
        document = await self._load_document(task.document_id)

        stage_results = json.loads(task.stage_results or "{}")

        # ── Stage 1: INGEST ──────────────────────────────────────────────
        if TaskStage.INGEST not in stage_results:
            stage_results = await self._run_ingest(task, document, stage_results)

        # ── Stage 2: EXTRACT ─────────────────────────────────────────────
        if TaskStage.EXTRACT not in stage_results:
            agent = ClauseExtractorAgent(self.db)
            result = await agent.run(task_id, document.content)
            stage_results[TaskStage.EXTRACT] = result
            await self._save_checkpoint(task, stage_results, TaskStage.EXTRACT)

        # ── Stage 3: RISK ────────────────────────────────────────────────
        if TaskStage.RISK not in stage_results:
            agent = RiskAssessorAgent(self.db)
            result = await agent.run(task_id, document.content)
            stage_results[TaskStage.RISK] = result
            await self._save_checkpoint(task, stage_results, TaskStage.RISK)

        # ── Stage 4: HUMAN_GATE ──────────────────────────────────────────
        if TaskStage.HUMAN_GATE not in stage_results:
            gate_result = await self._run_human_gate(task, stage_results)
            if gate_result is None:
                # Pending human review — halt here, resume when done
                task.status = TaskStatus.AWAITING_REVIEW
                task.current_stage = TaskStage.HUMAN_GATE
                await self.db.flush()
                return {"status": "awaiting_review", "task_id": task_id}
            stage_results[TaskStage.HUMAN_GATE] = gate_result
            await self._save_checkpoint(task, stage_results, TaskStage.HUMAN_GATE)

        # ── Stage 5: REPORT ──────────────────────────────────────────────
        if TaskStage.REPORT not in stage_results:
            agent = SummarizerAgent(self.db)
            result = await agent.run(task_id, document.content)
            stage_results[TaskStage.REPORT] = result
            await self._save_checkpoint(task, stage_results, TaskStage.DONE)

        task.status = TaskStatus.COMPLETED
        task.current_stage = TaskStage.DONE
        task.completed_at = datetime.now(timezone.utc)
        await self.db.flush()

        await audit.log(
            self.db,
            task_id=task_id,
            document_id=task.document_id,
            stage="pipeline",
            action="pipeline_completed",
        )

        return {"status": "completed", "task_id": task_id, "report": stage_results.get(TaskStage.REPORT)}

    async def _run_ingest(self, task: PipelineTask, document: Document, stage_results: dict) -> dict:
        """Split document into chunks and store metadata."""
        chunks = self._chunk_text(document.content, chunk_size=1500, overlap=150)

        result = {
            "document_id": document.id,
            "filename": document.filename,
            "page_count": document.page_count,
            "word_count": document.word_count,
            "chunk_count": len(chunks),
            "chunks": chunks,
        }

        stage_results[TaskStage.INGEST] = result
        await self._save_checkpoint(task, stage_results, TaskStage.INGEST)

        await audit.log(
            self.db,
            task_id=task.id,
            document_id=document.id,
            stage=TaskStage.INGEST,
            action="document_ingested",
            detail={"chunks": len(chunks), "words": document.word_count},
        )

        return stage_results

    async def _run_human_gate(self, task: PipelineTask, stage_results: dict) -> dict | None:
        """
        Check if there are pending human review items for this task.
        If all are resolved, collect corrections and return them.
        If any are still pending, return None to halt the pipeline.
        """
        result = await self.db.execute(
            select(HumanReviewItem).where(HumanReviewItem.task_id == task.id)
        )
        items = result.scalars().all()

        if not items:
            # Nothing needed review
            return {"corrections": {}, "reviewed_count": 0}

        pending = [i for i in items if i.status == ReviewStatus.PENDING]
        if pending:
            logger.info(
                "Task %s halted at human gate — %d items pending review",
                task.id, len(pending),
            )
            return None

        # All reviewed — collect corrections
        corrections = {}
        for item in items:
            if item.status == ReviewStatus.CORRECTED and item.reviewed_value:
                corrections[item.field_name] = item.reviewed_value

        await audit.log(
            self.db,
            task_id=task.id,
            stage=TaskStage.HUMAN_GATE,
            action="human_review_completed",
            detail={"total_items": len(items), "corrections": len(corrections)},
        )

        return {"corrections": corrections, "reviewed_count": len(items)}

    async def _save_checkpoint(
        self, task: PipelineTask, stage_results: dict, completed_stage: str
    ) -> None:
        task.stage_results = json.dumps(stage_results)
        task.current_stage = completed_stage
        await self.db.flush()
        logger.info("Checkpoint saved: task=%s stage=%s", task.id, completed_stage)

    async def _load_task(self, task_id: str) -> PipelineTask:
        result = await self.db.execute(
            select(PipelineTask).where(PipelineTask.id == task_id)
        )
        task = result.scalar_one_or_none()
        if task is None:
            raise ValueError(f"Task {task_id} not found")
        return task

    async def _load_document(self, document_id: str) -> Document:
        result = await self.db.execute(
            select(Document).where(Document.id == document_id)
        )
        doc = result.scalar_one_or_none()
        if doc is None:
            raise ValueError(f"Document {document_id} not found")
        return doc

    @staticmethod
    def _chunk_text(text: str, chunk_size: int = 1500, overlap: int = 150) -> list[str]:
        words = text.split()
        chunks, i = [], 0
        while i < len(words):
            chunk = " ".join(words[i: i + chunk_size])
            chunks.append(chunk)
            i += chunk_size - overlap
        return chunks or [text]
