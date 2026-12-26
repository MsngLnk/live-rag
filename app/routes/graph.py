import asyncio
from collections.abc import AsyncGenerator

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from app.config import Settings
from app.db import SQLiteRAGStore
from app.dependencies import get_event_bus, get_settings, get_store
from app.events import GraphEventBus
from app.schemas import GraphSnapshotResponse, NodeDetailResponse

router = APIRouter(tags=["graph"])


@router.get("/graph/snapshot", response_model=GraphSnapshotResponse)
def get_graph_snapshot(
    doc_id: str | None = Query(default=None),
    store: SQLiteRAGStore = Depends(get_store),
    event_bus: GraphEventBus = Depends(get_event_bus),
) -> GraphSnapshotResponse:
    seq = event_bus.current_seq
    nodes, semantic_edges, structural_edges = store.get_graph_snapshot(doc_id=doc_id)
    return GraphSnapshotResponse(
        event_seq=seq,
        doc_id=doc_id,
        nodes=nodes,
        semantic_edges=semantic_edges,
        structural_edges=structural_edges,
    )


@router.get("/graph/nodes/{chunk_id}", response_model=NodeDetailResponse)
def get_node_detail(
    chunk_id: str,
    vector_preview: int = Query(default=8, ge=0, le=64),
    store: SQLiteRAGStore = Depends(get_store),
) -> NodeDetailResponse:
    return store.get_node_detail(chunk_id=chunk_id, vector_preview_len=vector_preview)


@router.get("/events")
async def stream_events(
    request: Request,
    doc_id: str | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    event_bus: GraphEventBus = Depends(get_event_bus),
) -> StreamingResponse:
    sub = event_bus.subscribe(doc_id=doc_id)

    async def event_generator() -> AsyncGenerator[str, None]:
        try:
            # Initial handshake comment confirms stream is open
            yield f": connected seq={event_bus.current_seq}\n\n"
            while not event_bus.is_closed:
                if await request.is_disconnected():
                    break
                try:
                    envelope = await asyncio.wait_for(
                        sub.queue.get(),
                        timeout=settings.sse_heartbeat_seconds,
                    )
                    if envelope is None:
                        break
                    yield event_bus.format_sse(envelope)
                except asyncio.TimeoutError:
                    if event_bus.is_closed:
                        break
                    yield ": keepalive\n\n"
        finally:
            event_bus.unsubscribe(sub)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )