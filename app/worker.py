from __future__ import annotations

import asyncio
import logging
import time

import anyio

from app.db import SQLiteRAGStore
from app.embedder import Embedder
from app.schemas import SyncTelemetry

logger = logging.getLogger(__name__)


class CoalescingEmbedWorker:
    def __init__(
        self,
        store: SQLiteRAGStore,
        embedder: Embedder,
        debounce_seconds: float = 1.5,
    ) -> None:
        self._store = store
        self._embedder = embedder
        self._debounce_seconds = debounce_seconds
        # Keyed by chunk_id: newer edits cancel & overwrite pending timers
        self._pending_tasks: dict[str, asyncio.Task[SyncTelemetry]] = {}
        # Per-chunk asyncio lock prevents duplicate concurrent embeds of the same chunk
        self._chunk_locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, chunk_id: str) -> asyncio.Lock:
        lock = self._chunk_locks.get(chunk_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chunk_locks[chunk_id] = lock
        return lock

    def schedule(self, chunk_id: str) -> None:
        """Schedules (or resets) the debounce timer for a single chunk."""
        existing = self._pending_tasks.pop(chunk_id, None)
        if existing and not existing.done():
            existing.cancel()

        task = asyncio.create_task(self._debounced_run(chunk_id))
        self._pending_tasks[chunk_id] = task
        task.add_done_callback(lambda t, cid=chunk_id: self._cleanup_task(cid, t))

    def _cleanup_task(self, chunk_id: str, task: asyncio.Task) -> None:
        if self._pending_tasks.get(chunk_id) is task:
            self._pending_tasks.pop(chunk_id, None)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.exception("Background embed failed for chunk %s", chunk_id, exc_info=exc)

    async def _debounced_run(self, chunk_id: str) -> SyncTelemetry:
        await asyncio.sleep(self._debounce_seconds)
        return await self.sync_chunk_now(chunk_id)

    async def sync_chunk_now(self, chunk_id: str) -> SyncTelemetry:
        """Immediately embeds & commits a single chunk with hash + monotonic version gating."""
        # Cancel any sleeping debounce timer for this chunk
        existing = self._pending_tasks.pop(chunk_id, None)
        if existing and not existing.done() and existing is not asyncio.current_task():
            existing.cancel()

        async with self._get_lock(chunk_id):
            target = await anyio.to_thread.run_sync(self._store.get_embed_target, chunk_id)
            if target is None:
                return SyncTelemetry()

            total = await anyio.to_thread.run_sync(self._store.count_chunks, target.doc_id)

            if target.embedded_version >= target.text_version:
                return SyncTelemetry(total_chunks=total, skipped_by_version=1)

            new_hash = target.payload_hash
            if target.content_hash == new_hash:
                await anyio.to_thread.run_sync(
                    self._store.mark_hash_unchanged, target.chunk_id, target.text_version
                )
                return SyncTelemetry(total_chunks=total, skipped_by_hash=1)

            # CPU-bound ONNX inference offloaded off the event loop
            t0 = time.perf_counter()
            vector = await anyio.to_thread.run_sync(self._embedder.embed_one, target.embed_payload)
            embed_ms = (time.perf_counter() - t0) * 1000.0

            committed, db_ms = await anyio.to_thread.run_sync(
                self._store.commit_embedding, target, new_hash, vector
            )
            if not committed:
                return SyncTelemetry(
                    total_chunks=total,
                    skipped_by_version=1,
                    embed_ms=round(embed_ms, 2),
                    db_write_ms=round(db_ms, 2),
                )

            return SyncTelemetry(
                chunks_reembedded=1,
                total_chunks=total,
                embed_ms=round(embed_ms, 2),
                db_write_ms=round(db_ms, 2),
            )

    async def flush_chunks(self, chunk_ids: list[str]) -> SyncTelemetry:
        """Flushes dirty chunks synchronously (used for read-your-writes queries & blur saves)."""
        agg = SyncTelemetry()
        if not chunk_ids:
            return agg

        results = await asyncio.gather(*(self.sync_chunk_now(cid) for cid in chunk_ids))
        for r in results:
            agg.chunks_reembedded += r.chunks_reembedded
            agg.skipped_by_hash += r.skipped_by_hash
            agg.skipped_by_version += r.skipped_by_version
            agg.embed_ms = round(agg.embed_ms + r.embed_ms, 2)
            agg.db_write_ms = round(agg.db_write_ms + r.db_write_ms, 2)
            agg.total_chunks = max(agg.total_chunks, r.total_chunks)
        return agg

    async def shutdown(self) -> None:
        tasks = list(self._pending_tasks.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._pending_tasks.clear()
        