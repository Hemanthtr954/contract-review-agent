import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_REVIEW = "awaiting_review"
    COMPLETED = "completed"
    FAILED = "failed"
    DLQ = "dlq"  # dead letter — failed after all retries


class TaskStage(str, Enum):
    INGEST = "ingest"
    EXTRACT = "extract"
    RISK = "risk"
    HUMAN_GATE = "human_gate"
    REPORT = "report"
    DONE = "done"


STAGE_ORDER = [
    TaskStage.INGEST,
    TaskStage.EXTRACT,
    TaskStage.RISK,
    TaskStage.HUMAN_GATE,
    TaskStage.REPORT,
    TaskStage.DONE,
]


class PipelineTask(Base):
    __tablename__ = "pipeline_tasks"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    document_id: Mapped[str] = mapped_column(String, ForeignKey("documents.id"), nullable=False)

    status: Mapped[str] = mapped_column(String(50), default=TaskStatus.PENDING)
    current_stage: Mapped[str] = mapped_column(String(50), default=TaskStage.INGEST)

    # JSON blob: {"ingest": {...}, "extract": {...}, ...}
    stage_results: Mapped[str] = mapped_column(Text, default="{}")

    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
