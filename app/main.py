from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import Settings
from app.db import SQLiteRAGStore
from app.embedder import FastEmbedder
from app.events import GraphEventBus
from app.exceptions import register_exception_handlers
from app.routes import docs, graph, query, ui
from app.worker import CoalescingEmbedWorker
from pathlib import Path
from fastapi.staticfiles import StaticFiles
import asyncio

def _install_uvicorn_exit_hook(event_bus: GraphEventBus) -> None:
    """Closes active SSE streams the instant Uvicorn sets server.should_exit = True."""
    try:
        import uvicorn
    except ImportError:
        return

    loop = asyncio.get_running_loop()
    uvicorn.Server._live_rag_bus = event_bus
    uvicorn.Server._live_rag_loop = loop

    if isinstance(getattr(uvicorn.Server, "should_exit", None), property):
        return

    def get_should_exit(self) -> bool:
        return bool(self.__dict__.get("should_exit", False))

    def set_should_exit(self, value: bool) -> None:
        self.__dict__["should_exit"] = value
        if value:
            bus = getattr(uvicorn.Server, "_live_rag_bus", None)
            target_loop = getattr(uvicorn.Server, "_live_rag_loop", None)
            if bus is not None and target_loop is not None and not target_loop.is_closed():
                target_loop.call_soon_threadsafe(bus.close)

    uvicorn.Server.should_exit = property(get_should_exit, set_should_exit)
    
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
    _install_uvicorn_exit_hook(event_bus)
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
    
    event_bus.close()
    await worker.shutdown()


def create_app() -> FastAPI:
    app = FastAPI(title="Live Chunk-Level RAG", docs_url="/swagger", lifespan=lifespan)
    register_exception_handlers(app)

    static_dir = Path(__file__).resolve().parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    app.include_router(ui.router)
    app.include_router(docs.router)
    app.include_router(query.router)
    app.include_router(graph.router)
    return app


app = create_app()
