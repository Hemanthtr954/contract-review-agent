import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.database import init_db
from app.routers import documents, health, pipeline, review

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    yield


app = FastAPI(
    title="Contract Review Agent Framework",
    description=(
        "Fault-tolerant multi-agent pipeline for contract review. "
        "Features: stage checkpointing, automatic retry, confidence-gated human review, "
        "full audit trail."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(documents.router)
app.include_router(pipeline.router)
app.include_router(review.router)


@app.get("/", include_in_schema=False)
async def serve_ui():
    return FileResponse("frontend/index.html")
