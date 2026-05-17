import io

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.document import Document
from app.models.task import PipelineTask

router = APIRouter(prefix="/documents", tags=["documents"])


def _extract_text(content_bytes: bytes, filename: str) -> tuple[str, int]:
    """Extract plain text from uploaded file. Returns (text, page_count)."""
    if filename.lower().endswith(".pdf"):
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(content_bytes))
            text = "\n\n".join(page.extract_text() or "" for page in reader.pages)
            return text, len(reader.pages)
        except Exception:
            pass
    # Fallback: treat as plain text
    return content_bytes.decode("utf-8", errors="replace"), 1


@router.post("/", status_code=201)
async def upload_document(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    content_bytes = await file.read()
    if len(content_bytes) > 10 * 1024 * 1024:  # 10 MB limit
        raise HTTPException(status_code=413, detail="File too large (max 10 MB)")

    text, page_count = _extract_text(content_bytes, file.filename or "upload.txt")
    if not text.strip():
        raise HTTPException(status_code=422, detail="Could not extract text from document")

    doc = Document(
        filename=file.filename or "upload.txt",
        content=text,
        page_count=page_count,
        word_count=len(text.split()),
    )
    db.add(doc)
    await db.flush()

    task = PipelineTask(document_id=doc.id)
    db.add(task)
    await db.flush()

    return {
        "document_id": doc.id,
        "task_id": task.id,
        "filename": doc.filename,
        "page_count": doc.page_count,
        "word_count": doc.word_count,
        "message": "Document uploaded. POST /pipeline/{task_id}/run to start review.",
    }


@router.get("/")
async def list_documents(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Document).order_by(Document.created_at.desc()).limit(50))
    docs = result.scalars().all()
    return [
        {
            "id": d.id,
            "filename": d.filename,
            "page_count": d.page_count,
            "word_count": d.word_count,
            "created_at": d.created_at,
        }
        for d in docs
    ]


@router.get("/{document_id}")
async def get_document(document_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Document).where(Document.id == document_id))
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    return {"id": doc.id, "filename": doc.filename, "page_count": doc.page_count, "word_count": doc.word_count}
