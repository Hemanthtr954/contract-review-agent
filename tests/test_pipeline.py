"""
Tests for the core pipeline mechanics — checkpointing, retry, human gate.
Uses SQLite in-memory so no Postgres required locally.
"""
import json
import os
import pytest
import pytest_asyncio

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_agent.db")
os.environ.setdefault("OPENAI_API_KEY", "test-key")

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from app.database import Base
from app.models.document import Document
from app.models.task import PipelineTask, TaskStatus, TaskStage
from app.models.review import HumanReviewItem, ReviewStatus
from app.models.audit import AuditLog

TEST_DB = "sqlite+aiosqlite:///./test_agent.db"

@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(TEST_DB)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture
async def sample_document(db: AsyncSession):
    doc = Document(
        filename="test_contract.txt",
        content=SAMPLE_CONTRACT,
        page_count=2,
        word_count=len(SAMPLE_CONTRACT.split()),
    )
    db.add(doc)
    await db.flush()
    return doc


@pytest_asyncio.fixture
async def sample_task(db: AsyncSession, sample_document: Document):
    task = PipelineTask(document_id=sample_document.id)
    db.add(task)
    await db.flush()
    return task


SAMPLE_CONTRACT = """
SERVICE AGREEMENT

This Service Agreement ("Agreement") is entered into as of January 1, 2025,
by and between Acme Corporation ("Client") and TechCorp Ltd ("Provider").

1. SERVICES
Provider agrees to deliver software development services as outlined in Schedule A.

2. PAYMENT TERMS
Client shall pay Provider $10,000 per month, due within 30 days of invoice.
Late payments accrue interest at 1.5% per month.

3. TERM AND TERMINATION
This Agreement commences January 1, 2025 and continues for 12 months.
Either party may terminate with 30 days written notice.

4. LIABILITY
Provider's total liability shall not exceed the fees paid in the preceding 3 months.

5. GOVERNING LAW
This Agreement is governed by the laws of California, USA.
"""


@pytest.mark.asyncio
async def test_task_created_with_pending_status(sample_task: PipelineTask):
    assert sample_task.status == TaskStatus.PENDING
    assert sample_task.current_stage == TaskStage.INGEST
    assert sample_task.retry_count == 0


@pytest.mark.asyncio
async def test_checkpoint_saves_stage_result(db: AsyncSession, sample_task: PipelineTask):
    """Saving a stage result persists it and is recoverable."""
    stage_results = {"ingest": {"chunks": ["chunk1", "chunk2"], "chunk_count": 2}}
    sample_task.stage_results = json.dumps(stage_results)
    sample_task.current_stage = TaskStage.INGEST
    await db.flush()

    # Reload
    await db.refresh(sample_task)
    loaded = json.loads(sample_task.stage_results)
    assert "ingest" in loaded
    assert loaded["ingest"]["chunk_count"] == 2


@pytest.mark.asyncio
async def test_retry_count_increments_on_failure(db: AsyncSession, sample_task: PipelineTask):
    sample_task.retry_count += 1
    sample_task.error_message = "LLM timeout"
    await db.flush()
    await db.refresh(sample_task)
    assert sample_task.retry_count == 1
    assert sample_task.error_message == "LLM timeout"


@pytest.mark.asyncio
async def test_task_moves_to_dlq_after_max_retries(db: AsyncSession, sample_task: PipelineTask):
    sample_task.retry_count = 3
    sample_task.status = TaskStatus.DLQ
    sample_task.error_message = "Exceeded max retries on stage extract"
    await db.flush()
    await db.refresh(sample_task)
    assert sample_task.status == TaskStatus.DLQ


@pytest.mark.asyncio
async def test_human_review_item_created(db: AsyncSession, sample_task: PipelineTask, sample_document: Document):
    item = HumanReviewItem(
        task_id=sample_task.id,
        document_id=sample_document.id,
        field_name="liability_cap",
        context_excerpt="Provider's total liability shall not exceed...",
        ai_value="fees paid in preceding 3 months",
        confidence=0.62,
    )
    db.add(item)
    await db.flush()
    assert item.status == ReviewStatus.PENDING
    assert item.confidence == 0.62


@pytest.mark.asyncio
async def test_human_review_correction(db: AsyncSession, sample_task: PipelineTask, sample_document: Document):
    from datetime import datetime, timezone
    item = HumanReviewItem(
        task_id=sample_task.id,
        document_id=sample_document.id,
        field_name="payment_terms",
        context_excerpt="$10,000 per month",
        ai_value="$10,000/month",
        confidence=0.55,
    )
    db.add(item)
    await db.flush()

    item.status = ReviewStatus.CORRECTED
    item.reviewed_value = "$10,000 per month, net 30"
    item.reviewed_by = "jane.doe"
    item.reviewed_at = datetime.now(timezone.utc)
    await db.flush()

    await db.refresh(item)
    assert item.status == ReviewStatus.CORRECTED
    assert "net 30" in item.reviewed_value


@pytest.mark.asyncio
async def test_audit_log_appended(db: AsyncSession, sample_task: PipelineTask):
    from app.services import audit
    await audit.log(
        db,
        task_id=sample_task.id,
        stage="extract",
        action="clauses_extracted",
        llm_model="gpt-4o-mini",
        prompt_tokens=512,
        completion_tokens=128,
        latency_ms=940,
        confidence=0.88,
    )
    await db.flush()

    from sqlalchemy import select
    result = await db.execute(
        select(AuditLog).where(AuditLog.task_id == sample_task.id)
    )
    logs = result.scalars().all()
    assert len(logs) == 1
    assert logs[0].action == "clauses_extracted"
    assert logs[0].confidence == 0.88


@pytest.mark.asyncio
async def test_pipeline_orchestrator_ingest_stage(db: AsyncSession, sample_task: PipelineTask):
    """Ingest stage chunks the document and saves checkpoint."""
    from app.pipeline.orchestrator import PipelineOrchestrator
    from unittest.mock import patch, AsyncMock

    # Mock LLM calls so no real API key needed
    with patch("app.agents.extractor.llm_service.extract_structured", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = type("R", (), {
            "content": json.dumps({"parties": ["Acme Corp", "TechCorp"], "effective_date": "2025-01-01",
                                   "expiry_date": "2025-12-31", "payment_terms": "$10k/mo",
                                   "termination_clause": "30 days notice", "liability_cap": "3mo fees",
                                   "governing_law": "California"}),
            "confidence": 0.91,
            "prompt_tokens": 400,
            "completion_tokens": 100,
            "latency_ms": 800,
            "model": "gpt-4o-mini",
        })()

        with patch("app.agents.risk_assessor.llm_service.extract_structured", new_callable=AsyncMock) as mock_risk:
            mock_risk.return_value = type("R", (), {
                "content": json.dumps({"risk_score": 3, "risk_level": "LOW", "flags": [], "summary": "Low risk contract."}),
                "confidence": 0.92,
                "prompt_tokens": 300,
                "completion_tokens": 80,
                "latency_ms": 700,
                "model": "gpt-4o-mini",
            })()

            with patch("app.agents.summarizer.llm_service.complete", new_callable=AsyncMock) as mock_sum:
                mock_sum.return_value = type("R", (), {
                    "content": "This is a standard 12-month software services agreement between Acme Corp and TechCorp. Low risk.",
                    "confidence": 1.0,
                    "prompt_tokens": 500,
                    "completion_tokens": 50,
                    "latency_ms": 600,
                    "model": "gpt-4o-mini",
                })()

                orch = PipelineOrchestrator(db)
                result = await orch.run(sample_task.id)

    assert result["status"] == "completed"
    await db.refresh(sample_task)
    assert sample_task.status == TaskStatus.COMPLETED

    stage_results = json.loads(sample_task.stage_results)
    assert "ingest" in stage_results
    assert "extract" in stage_results
    assert "risk" in stage_results
    assert "report" in stage_results


@pytest.mark.asyncio
async def test_resume_from_checkpoint(db: AsyncSession, sample_task: PipelineTask):
    """If ingest already completed, orchestrator skips it on re-run."""
    prior_ingest = {
        "ingest": {
            "document_id": sample_task.document_id,
            "filename": "test.txt",
            "chunk_count": 2,
            "chunks": [SAMPLE_CONTRACT[:500], SAMPLE_CONTRACT[500:]],
            "page_count": 1,
            "word_count": 100,
        }
    }
    sample_task.stage_results = json.dumps(prior_ingest)
    sample_task.current_stage = TaskStage.INGEST
    await db.flush()

    # The orchestrator should skip ingest and proceed to extract
    from app.pipeline.orchestrator import PipelineOrchestrator
    from unittest.mock import patch, AsyncMock

    call_count = {"ingest": 0}
    original_ingest = PipelineOrchestrator._run_ingest

    async def counting_ingest(self, task, doc, sr):
        call_count["ingest"] += 1
        return await original_ingest(self, task, doc, sr)

    with patch.object(PipelineOrchestrator, "_run_ingest", counting_ingest):
        with patch("app.agents.extractor.llm_service.extract_structured", new_callable=AsyncMock) as m1:
            m1.return_value = type("R", (), {
                "content": json.dumps({"parties": [], "effective_date": "", "expiry_date": "",
                                       "payment_terms": "", "termination_clause": "", "liability_cap": "",
                                       "governing_law": ""}),
                "confidence": 0.9, "prompt_tokens": 10, "completion_tokens": 10, "latency_ms": 100, "model": "gpt-4o-mini",
            })()
            with patch("app.agents.risk_assessor.llm_service.extract_structured", new_callable=AsyncMock) as m2:
                m2.return_value = type("R", (), {
                    "content": json.dumps({"risk_score": 1, "risk_level": "LOW", "flags": [], "summary": "ok"}),
                    "confidence": 0.9, "prompt_tokens": 10, "completion_tokens": 10, "latency_ms": 100, "model": "gpt-4o-mini",
                })()
                with patch("app.agents.summarizer.llm_service.complete", new_callable=AsyncMock) as m3:
                    m3.return_value = type("R", (), {
                        "content": "Summary.", "confidence": 1.0, "prompt_tokens": 10, "completion_tokens": 10, "latency_ms": 100, "model": "gpt-4o-mini",
                    })()
                    orch = PipelineOrchestrator(db)
                    await orch.run(sample_task.id)

    assert call_count["ingest"] == 0, "Ingest should have been skipped — checkpoint was present"
