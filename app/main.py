from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import Settings
from app.db import SQLiteRAGStore
from app.embedder import FastEmbedder
from app.events import GraphEventBus
from app.exceptions import register_exception_handlers
from app.routes import docs, graph, query
from app.worker import CoalescingEmbedWorker


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    store = SQLiteRAGStore(
        db_path=settings.db_path,
        embed_dim=settings.embed_dim,
        graph_knn_k=settings.graph_knn_k,
        graph_min_similarity=settings.graph_min_similarity,
    )
    store.init_schema()
    store.backfill_edges_if_empty()

    embedder = FastEmbedder(model_name=settings.embed_model, dim=settings.embed_dim)
    event_bus = GraphEventBus(max_queue_size=settings.sse_queue_maxsize)
    worker = CoalescingEmbedWorker(
        store=store,
        embedder=embedder,
        event_bus=event_bus,
        debounce_seconds=settings.debounce_seconds,
    )

    app.state.settings = settings
    app.state.store = store
    app.state.embedder = embedder
    app.state.event_bus = event_bus
    app.state.worker = worker

    yield

    await worker.shutdown()


def create_app() -> FastAPI:
    app = FastAPI(title="Live Chunk-Level RAG", docs_url="/swagger", lifespan=lifespan)
    register_exception_handlers(app)
    app.include_router(docs.router)
    app.include_router(query.router)
    app.include_router(graph.router)
    return app


app = create_app()
