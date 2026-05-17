import json
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import BaseAgent
from app.models.review import HumanReviewItem
from app.services import audit
from app.services.llm import llm_service
from app.config import settings

logger = logging.getLogger(__name__)

RISK_SCHEMA = {
    "type": "object",
    "properties": {
        "risk_score": {
            "type": "number",
            "description": "Overall contract risk score 0-10 (10 = highest risk)",
        },
        "risk_level": {
            "type": "string",
            "enum": ["LOW", "MEDIUM", "HIGH", "CRITICAL"],
        },
        "flags": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "clause": {"type": "string"},
                    "issue": {"type": "string"},
                    "severity": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH", "CRITICAL"]},
                    "recommendation": {"type": "string"},
                },
                "required": ["clause", "issue", "severity", "recommendation"],
            },
            "description": "List of specific risk flags with recommended actions",
        },
        "summary": {"type": "string", "description": "1-2 sentence risk summary for non-lawyers"},
    },
    "required": ["risk_score", "risk_level", "flags", "summary"],
}

SYSTEM_PROMPT = """You are a senior contract risk analyst at a law firm.
Identify risky, unusual, or missing clauses compared to standard commercial contracts.
Flag: unlimited liability, auto-renewal traps, one-sided termination rights,
missing IP clauses, unusually short notice periods, penalty clauses.
Be specific and actionable. Rate severity honestly."""


class RiskAssessorAgent(BaseAgent):
    stage_name = "risk"

    def __init__(self, db: AsyncSession):
        super().__init__(db)

    async def _execute(self, task_id: str, document_content: str, prior_results: dict) -> dict:
        clauses = prior_results.get("extract", {}).get("clauses", {})
        chunks = prior_results.get("ingest", {}).get("chunks", [document_content])
        full_text = "\n\n".join(chunks[:10])

        clause_summary = json.dumps(clauses, indent=2)
        user_prompt = (
            f"Assess the risk of this contract.\n\n"
            f"Extracted clauses:\n{clause_summary}\n\n"
            f"Full contract text:\n{full_text[:3000]}"
        )

        response = await llm_service.extract_structured(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            response_schema=RISK_SCHEMA,
        )

        risk_data = json.loads(response.content)

        await audit.log(
            self.db,
            task_id=task_id,
            stage=self.stage_name,
            action="risk_assessed",
            llm_model=response.model,
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
            latency_ms=response.latency_ms,
            confidence=response.confidence,
            detail={"risk_level": risk_data.get("risk_level"), "risk_score": risk_data.get("risk_score")},
        )

        # Flag CRITICAL/HIGH risks for human review
        document_id = prior_results.get("ingest", {}).get("document_id", "")
        for flag in risk_data.get("flags", []):
            if flag["severity"] in ("CRITICAL", "HIGH") and response.confidence < settings.confidence_threshold:
                item = HumanReviewItem(
                    task_id=task_id,
                    document_id=document_id,
                    field_name=f"risk_flag:{flag['clause']}",
                    context_excerpt=flag["issue"],
                    ai_value=json.dumps(flag),
                    confidence=response.confidence,
                )
                self.db.add(item)

        await self.db.flush()

        return {
            "risk_score": risk_data["risk_score"],
            "risk_level": risk_data["risk_level"],
            "flags": risk_data["flags"],
            "summary": risk_data["summary"],
            "confidence": response.confidence,
        }
