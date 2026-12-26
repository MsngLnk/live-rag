from __future__ import annotations

import asyncio
import logging
import time

import anyio

from app.db import SQLiteRAGStore
from app.embedder import Embedder
from app.events import GraphEventBus
from app.schemas import SyncTelemetry

logger = logging.getLogger(__name__)


class CoalescingEmbedWorker:
    def __init__(
        self,
        store: SQLiteRAGStore,
        embedder: Embedder,
        event_bus: GraphEventBus,
        debounce_seconds: float = 1.5,
    ) -> None:
        self._store = store
        self._embedder = embedder
        self._event_bus = event_bus
        self._debounce_seconds = debounce_seconds
        self._pending_tasks: dict[str, asyncio.Task[SyncTelemetry]] = {}
        self._chunk_locks: dict[str, asyncio.Lock] = {}
        self._bulk_tasks: set[asyncio.Task[None]] = set()

    def _get_lock(self, chunk_id: str) -> asyncio.Lock:
        lock = self._chunk_locks.get(chunk_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chunk_locks[chunk_id] = lock
        return lock

    async def schedule(self, chunk_id: str) -> None:
        """Resets debounce timer for chunk_id and immediately broadcasts chunk_dirty."""
        existing = self._pending_tasks.pop(chunk_id, None)
        if existing and not existing.done():
            existing.cancel()

        node = await anyio.to_thread.run_sync(self._store.get_node_summary, chunk_id)
        if node is not None:
            self._event_bus.publish(
                "chunk_dirty",
                doc_id=node.doc_id,
                data={"node": node.model_dump()},
            )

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
        existing = self._pending_tasks.pop(chunk_id, None)
        if existing and not existing.done() and existing is not asyncio.current_task():
            existing.cancel()

        async with self._get_lock(chunk_id):
            target = await anyio.to_thread.run_sync(self._store.get_embed_target, chunk_id)
            if target is None:
                return SyncTelemetry()

            total = await anyio.to_thread.run_sync(self._store.count_chunks, target.doc_id)

            if target.embedded_version >= target.text_version:
                telemetry = SyncTelemetry(total_chunks=total, skipped_by_version=1)
                self._event_bus.publish(
                    "chunk_skipped",
                    doc_id=target.doc_id,
                    data={
                        "chunk_id": target.chunk_id,
                        "reason": "version",
                        "telemetry": telemetry.model_dump(),
                    },
                )
                return telemetry

            new_hash = target.payload_hash
            if target.content_hash == new_hash:
                await anyio.to_thread.run_sync(
                    self._store.mark_hash_unchanged, target.chunk_id, target.text_version
                )
                node = await anyio.to_thread.run_sync(self._store.get_node_summary, target.chunk_id)
                telemetry = SyncTelemetry(total_chunks=total, skipped_by_hash=1)
                self._event_bus.publish(
                    "chunk_skipped",
                    doc_id=target.doc_id,
                    data={
                        "chunk_id": target.chunk_id,
                        "reason": "hash",
                        "node": node.model_dump() if node else None,
                        "telemetry": telemetry.model_dump(),
                    },
                )
                return telemetry

            # Signal active embedding for this single node
            self._event_bus.publish(
                "chunk_embedding",
                doc_id=target.doc_id,
                data={"chunk_id": target.chunk_id, "version": target.text_version},
            )

            t0 = time.perf_counter()
            vector = await anyio.to_thread.run_sync(self._embedder.embed_one, target.embed_payload)
            embed_ms = (time.perf_counter() - t0) * 1000.0

            commit = await anyio.to_thread.run_sync(
                self._store.commit_embedding, target, new_hash, vector
            )
            if not commit.committed:
                telemetry = SyncTelemetry(
                    total_chunks=total,
                    skipped_by_version=1,
                    embed_ms=round(embed_ms, 2),
                    db_write_ms=round(commit.db_ms, 2),
                )
                self._event_bus.publish(
                    "chunk_skipped",
                    doc_id=target.doc_id,
                    data={
                        "chunk_id": target.chunk_id,
                        "reason": "stale_commit",
                        "telemetry": telemetry.model_dump(),
                    },
                )
                return telemetry

            telemetry = SyncTelemetry(
                chunks_reembedded=1,
                total_chunks=total,
                embed_ms=round(embed_ms, 2),
                db_write_ms=round(commit.db_ms, 2),
                vector_drift=commit.vector_drift,
            )
            self._event_bus.publish(
                "chunk_synced",
                doc_id=target.doc_id,
                data={
                    "node": commit.node.model_dump() if commit.node else None,
                    "edges_added": [e.model_dump() for e in commit.edges_added],
                    "edges_removed": [e.model_dump() for e in commit.edges_removed],
                    "vector_drift": commit.vector_drift,
                    "telemetry": telemetry.model_dump(),
                },
            )
            return telemetry

    async def flush_chunks(self, chunk_ids: list[str]) -> SyncTelemetry:
        agg = SyncTelemetry()
        if not chunk_ids:
            return agg

        results = await asyncio.gather(*(self.sync_chunk_now(cid) for cid in chunk_ids))
        drifts = [r.vector_drift for r in results if r.vector_drift is not None]
        for r in results:
            agg.chunks_reembedded += r.chunks_reembedded
            agg.skipped_by_hash += r.skipped_by_hash
            agg.skipped_by_version += r.skipped_by_version
            agg.embed_ms = round(agg.embed_ms + r.embed_ms, 2)
            agg.db_write_ms = round(agg.db_write_ms + r.db_write_ms, 2)
            agg.total_chunks = max(agg.total_chunks, r.total_chunks)
        if drifts:
            agg.vector_drift = round(sum(drifts) / len(drifts), 6)
        return agg

    def enqueue_bulk_ingest(self, doc_id: str, chunk_ids: list[str]) -> None:
            """Runs zero-debounce, 1-at-a-time background ingestion so live edits never starve."""
            task = asyncio.create_task(self._run_bulk_ingest(doc_id, chunk_ids))
            self._bulk_tasks.add(task)
            task.add_done_callback(self._bulk_tasks.discard)

    async def _run_bulk_ingest(self, doc_id: str, chunk_ids: list[str]) -> None:
        t0 = time.perf_counter()
        total = len(chunk_ids)
        synced = 0
        skipped = 0

        self._event_bus.publish(
            "ingest_started",
            doc_id=doc_id,
            data={"doc_id": doc_id, "total_chunks": total},
        )

        try:
            for cid in chunk_ids:
                # Yield between chunks so live typing & query requests jump ahead
                await asyncio.sleep(0)
                telemetry = await self.sync_chunk_now(cid)
                synced += telemetry.chunks_reembedded
                skipped += telemetry.skipped_by_hash + telemetry.skipped_by_version
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Bulk ingest failed for doc %s", doc_id)
        finally:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self._event_bus.publish(
                "ingest_completed",
                doc_id=doc_id,
                data={
                    "doc_id": doc_id,
                    "total_chunks": total,
                    "synced": synced,
                    "skipped": skipped,
                    "elapsed_ms": elapsed_ms,
                },
            )

    async def shutdown(self) -> None:
        tasks = list(self._pending_tasks.values()) + list(self._bulk_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._pending_tasks.clear()
        self._bulk_tasks.clear()