import asyncio
import logging
import time

import anyio
from fastapi import APIRouter, Depends

from app.config import Settings
from app.db import SQLiteRAGStore
from app.dependencies import get_embedder, get_settings, get_store, get_worker
from app.embedder import Embedder
from app.schemas import QueryRequest, QueryResponse
from app.worker import CoalescingEmbedWorker

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/rag", tags=["retrieval"])


@router.post("/query", response_model=QueryResponse)
async def query_rag(
    payload: QueryRequest,
    settings: Settings = Depends(get_settings),
    store: SQLiteRAGStore = Depends(get_store),
    embedder: Embedder = Depends(get_embedder),
    worker: CoalescingEmbedWorker = Depends(get_worker),
) -> QueryResponse:
    # 1. Read-your-writes: flush dirty chunks before retrieval (bounded by timeout)
    dirty_ids = await anyio.to_thread.run_sync(store.get_dirty_chunk_ids, payload.doc_id)
    flushed_count = 0
    flush_timed_out = False
    t_flush = time.perf_counter()

    if dirty_ids:
        try:
            telemetry = await asyncio.wait_for(
                worker.flush_chunks(dirty_ids),
                timeout=settings.flush_timeout_seconds,
            )
            flushed_count = telemetry.chunks_reembedded
        except asyncio.TimeoutError:
            flush_timed_out = True
            logger.warning("Dirty chunk flush exceeded %.0fms; using raw fallback", settings.flush_timeout_seconds * 1000)

    flush_ms = round((time.perf_counter() - t_flush) * 1000.0, 2)

    # 2. Hybrid Search (sqlite-vec + FTS5 + RRF)
    t_search = time.perf_counter()
    query_vec = await anyio.to_thread.run_sync(embedder.embed_one, payload.query)
    results = await anyio.to_thread.run_sync(
        store.hybrid_search,
        payload.query,
        query_vec,
        payload.top_k,
        payload.doc_id,
        settings.rrf_k,
    )

    # 3. If flush timed out, inject still-dirty raw blocks so fresh edits are never missed
    if flush_timed_out:
        raw_dirty = await anyio.to_thread.run_sync(store.get_dirty_chunks_raw, payload.doc_id)
        seen = {r.chunk_id for r in results}
        for item in raw_dirty:
            if item.chunk_id not in seen:
                results.insert(0, item)

    search_ms = round((time.perf_counter() - t_search) * 1000.0, 2)

    return QueryResponse(
        query=payload.query,
        results=results[: payload.top_k],
        flushed_dirty_chunks=flushed_count,
        flush_timed_out=flush_timed_out,
        flush_ms=flush_ms,
        search_ms=search_ms,
    )
    