import json
import logging
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import BaseAgent
from app.models.task import PipelineTask, TaskStatus
from app.services import audit
from app.services.llm import llm_service

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a contract analyst writing for a non-lawyer business executive.
Write a clear, concise summary covering: what this contract does, who the parties are,
key obligations, financial terms, and the top risks flagged. Use plain English.
Max 300 words."""


class SummarizerAgent(BaseAgent):
    stage_name = "report"

    def __init__(self, db: AsyncSession):
        super().__init__(db)

    async def _execute(self, task_id: str, document_content: str, prior_results: dict) -> dict:
        clauses = prior_results.get("extract", {}).get("clauses", {})
        risk = prior_results.get("risk", {})
        reviewed_corrections = prior_results.get("human_gate", {}).get("corrections", {})

        # Merge human corrections over AI extractions
        final_clauses = {**clauses, **reviewed_corrections}

        user_prompt = (
            f"Write an executive summary for this contract review.\n\n"
            f"Key clauses:\n{json.dumps(final_clauses, indent=2)}\n\n"
            f"Risk assessment: {risk.get('risk_level')} (score: {risk.get('risk_score')}/10)\n"
            f"Risk summary: {risk.get('summary')}\n\n"
            f"Top risk flags:\n" +
            "\n".join(
                f"- [{f['severity']}] {f['clause']}: {f['issue']}"
                for f in risk.get("flags", [])[:5]
            )
        )

        response = await llm_service.complete(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )

        await audit.log(
            self.db,
            task_id=task_id,
            stage=self.stage_name,
            action="report_generated",
            llm_model=response.model,
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
            latency_ms=response.latency_ms,
        )

        # Mark the task complete
        from sqlalchemy import select
        result = await self.db.execute(
            select(PipelineTask).where(PipelineTask.id == task_id)
        )
        task = result.scalar_one_or_none()
        if task:
            task.status = TaskStatus.COMPLETED
            task.completed_at = datetime.now(timezone.utc)

        return {
            "executive_summary": response.content,
            "final_clauses": final_clauses,
            "risk_level": risk.get("risk_level"),
            "risk_score": risk.get("risk_score"),
            "risk_flags": risk.get("flags", []),
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
