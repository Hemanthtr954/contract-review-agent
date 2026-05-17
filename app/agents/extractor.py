import json
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import BaseAgent
from app.models.review import HumanReviewItem
from app.services import audit
from app.services.llm import llm_service
from app.config import settings

logger = logging.getLogger(__name__)

CLAUSE_SCHEMA = {
    "type": "object",
    "properties": {
        "parties": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Full legal names of all contracting parties",
        },
        "effective_date": {"type": "string", "description": "Contract start date (ISO format if possible)"},
        "expiry_date": {"type": "string", "description": "Contract end or expiry date"},
        "payment_terms": {"type": "string", "description": "Payment schedule, amounts, and conditions"},
        "termination_clause": {"type": "string", "description": "Conditions under which either party may terminate"},
        "liability_cap": {"type": "string", "description": "Maximum liability amount or formula"},
        "governing_law": {"type": "string", "description": "Jurisdiction and governing law"},
        "confidentiality": {"type": "string", "description": "Confidentiality and NDA obligations"},
        "intellectual_property": {"type": "string", "description": "IP ownership and license grants"},
    },
    "required": [
        "parties", "effective_date", "expiry_date", "payment_terms",
        "termination_clause", "liability_cap", "governing_law",
    ],
}

SYSTEM_PROMPT = """You are a contract analysis expert. Extract key clauses from legal contracts.
Be precise and quote exact language where possible. If a clause is absent, return null.
Assign a confidence score reflecting how clearly the information appears in the document."""


class ClauseExtractorAgent(BaseAgent):
    stage_name = "extract"

    def __init__(self, db: AsyncSession):
        super().__init__(db)

    async def _execute(self, task_id: str, document_content: str, prior_results: dict) -> dict:
        chunks = prior_results.get("ingest", {}).get("chunks", [document_content])
        full_text = "\n\n".join(chunks[:10])  # cap at ~10 chunks to stay within token limit

        response = await llm_service.extract_structured(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=f"Extract all key clauses from this contract:\n\n{full_text}",
            response_schema=CLAUSE_SCHEMA,
        )

        clauses = json.loads(response.content)
        overall_confidence = response.confidence

        await audit.log(
            self.db,
            task_id=task_id,
            stage=self.stage_name,
            action="clauses_extracted",
            llm_model=response.model,
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
            latency_ms=response.latency_ms,
            confidence=overall_confidence,
        )

        # Flag individual low-confidence fields for human review
        low_confidence_fields = []
        if overall_confidence < settings.confidence_threshold:
            for field, value in clauses.items():
                if value:
                    item = HumanReviewItem(
                        task_id=task_id,
                        document_id=prior_results.get("ingest", {}).get("document_id", ""),
                        field_name=field,
                        context_excerpt=full_text[:500],
                        ai_value=str(value),
                        confidence=overall_confidence,
                    )
                    self.db.add(item)
                    low_confidence_fields.append(field)

        if low_confidence_fields:
            await self.db.flush()
            logger.info("Flagged %d fields for human review (confidence=%.2f)", len(low_confidence_fields), overall_confidence)

        return {
            "clauses": clauses,
            "confidence": overall_confidence,
            "flagged_for_review": low_confidence_fields,
        }
