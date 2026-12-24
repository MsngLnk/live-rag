from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import Settings
from app.db import SQLiteRAGStore
from app.embedder import FastEmbedder
from app.exceptions import register_exception_handlers
from app.routes import docs, query
from app.worker import CoalescingEmbedWorker


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    store = SQLiteRAGStore(db_path=settings.db_path, embed_dim=settings.embed_dim)
    store.init_schema()

    embedder = FastEmbedder(model_name=settings.embed_model, dim=settings.embed_dim)
    worker = CoalescingEmbedWorker(
        store=store,
        embedder=embedder,
        debounce_seconds=settings.debounce_seconds,
    )

    app.state.settings = settings
    app.state.store = store
    app.state.embedder = embedder
    app.state.worker = worker

    yield

    await worker.shutdown()


def create_app() -> FastAPI:
    app = FastAPI(title="Live Chunk-Level RAG", lifespan=lifespan)
    register_exception_handlers(app)
    app.include_router(docs.router)
    app.include_router(query.router)
    return app


app = create_app()
