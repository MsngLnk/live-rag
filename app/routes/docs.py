import time
import anyio
from fastapi import APIRouter, Depends, File, status, Form, UploadFile

import re
from pathlib import Path

from app.config import Settings
from app.exceptions import FileTooLargeError
from app.parsers import parse_uploaded_file

from app.db import SQLiteRAGStore
from app.dependencies import get_event_bus, get_store, get_worker, get_settings
from app.events import GraphEventBus
from app.schemas import (
    ChunkReorderOp,
    ChunkResponse,
    ChunkUpsertOp,
    DocumentCreate,
    DocumentResponse,
    DocumentSummary,
    DocumentTitleUpdate,
    MutationResponse,
    SyncTelemetry,
    UploadDocumentResponse,
)
from app.worker import CoalescingEmbedWorker

router = APIRouter(prefix="/docs", tags=["documents"])


@router.get("", response_model=list[DocumentSummary])
def list_documents(
    store: SQLiteRAGStore = Depends(get_store),
) -> list[DocumentSummary]:
    docs = store.list_documents()
    return [DocumentSummary.model_validate(d) for d in docs]


@router.post("", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED)
def create_document(
    payload: DocumentCreate,
    store: SQLiteRAGStore = Depends(get_store),
) -> DocumentResponse:
    doc = store.create_document(payload.doc_id, payload.title)
    return DocumentResponse.model_validate(doc)


@router.post("/upload", response_model=UploadDocumentResponse, status_code=status.HTTP_201_CREATED)
async def upload_document(
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    doc_id: str | None = Form(default=None),
    settings: Settings = Depends(get_settings),
    store: SQLiteRAGStore = Depends(get_store),
    worker: CoalescingEmbedWorker = Depends(get_worker),
) -> UploadDocumentResponse:
    filename = file.filename or "untitled.txt"

    # Stream-read with hard cap so oversized uploads fail fast without exhausting RAM
    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        buf = await file.read(1024 * 1024)
        if not buf:
            break
        total_bytes += len(buf)
        if total_bytes > settings.max_upload_bytes:
            limit_mb = settings.max_upload_bytes // (1024 * 1024)
            raise FileTooLargeError(f"File exceeds {limit_mb} MB upload limit.")
        chunks.append(buf)
    data = b"".join(chunks)

    # Parse off the event loop
    t_parse = time.perf_counter()
    parsed = await anyio.to_thread.run_sync(
        parse_uploaded_file, data, filename, settings.upload_max_paragraph_words
    )
    parse_ms = round((time.perf_counter() - t_parse) * 1000.0, 2)

    # Title resolution: explicit form title -> first heading / file metadata -> cleaned filename
    cleaned_stem = re.sub(r"[-_]+", " ", Path(filename).stem).strip() or "Untitled Document"
    resolved_title = (
        (title.strip() if title and title.strip() else None)
        or parsed.suggested_title
        or cleaned_stem
    )

    block_tuples = [(b.block_type, b.content) for b in parsed.blocks]
    final_doc_id, chunk_ids, db_ms = await anyio.to_thread.run_sync(
        store.bulk_create_document_with_chunks,
        resolved_title,
        block_tuples,
        doc_id.strip() if doc_id and doc_id.strip() else None,
    )

    # Kick off 1-at-a-time background ingestion (streams SSE progress immediately)
    worker.enqueue_bulk_ingest(final_doc_id, chunk_ids)

    return UploadDocumentResponse(
        doc_id=final_doc_id,
        title=resolved_title,
        filename=filename,
        total_chunks=len(chunk_ids),
        parse_ms=parse_ms,
        db_write_ms=db_ms,
    )


@router.get("/{doc_id}/chunks", response_model=list[ChunkResponse])
def list_chunks(
    doc_id: str,
    store: SQLiteRAGStore = Depends(get_store),
) -> list[ChunkResponse]:
    rows = store.list_chunks(doc_id)
    return [ChunkResponse.model_validate(r) for r in rows]


@router.patch("/{doc_id}/title", response_model=MutationResponse)
async def update_title(
    doc_id: str,
    payload: DocumentTitleUpdate,
    store: SQLiteRAGStore = Depends(get_store),
    worker: CoalescingEmbedWorker = Depends(get_worker),
) -> MutationResponse:
    t0 = time.perf_counter()
    affected = await anyio.to_thread.run_sync(store.update_document_title, doc_id, payload.title)
    db_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    for cid in affected:
        await worker.schedule(cid)

    return MutationResponse(
        status="accepted",
        doc_id=doc_id,
        affected_chunk_ids=affected,
        telemetry=SyncTelemetry(
            total_chunks=len(affected),
            queued_for_embed=len(affected),
            db_write_ms=db_ms,
        ),
    )


@router.put("/{doc_id}/chunks", response_model=MutationResponse)
async def upsert_chunk(
    doc_id: str,
    op: ChunkUpsertOp,
    store: SQLiteRAGStore = Depends(get_store),
    worker: CoalescingEmbedWorker = Depends(get_worker),
) -> MutationResponse:
    t0 = time.perf_counter()
    accepted, affected, total = await anyio.to_thread.run_sync(
        store.upsert_chunk,
        doc_id,
        op.chunk_id,
        op.block_type,
        op.content,
        op.position,
        op.version,
    )
    db_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    if not accepted:
        return MutationResponse(
            status="skipped",
            doc_id=doc_id,
            telemetry=SyncTelemetry(total_chunks=total, skipped_by_version=1, db_write_ms=db_ms),
        )

    if op.immediate:
        telemetry = await worker.flush_chunks(affected)
        telemetry.db_write_ms = round(telemetry.db_write_ms + db_ms, 2)
        return MutationResponse(
            status="synced",
            doc_id=doc_id,
            affected_chunk_ids=affected,
            telemetry=telemetry,
        )

    for cid in affected:
        await worker.schedule(cid)

    return MutationResponse(
        status="accepted",
        doc_id=doc_id,
        affected_chunk_ids=affected,
        telemetry=SyncTelemetry(
            total_chunks=total,
            queued_for_embed=len(affected),
            db_write_ms=db_ms,
        ),
    )


@router.delete("/{doc_id}/chunks/{chunk_id}", response_model=MutationResponse)
async def delete_chunk(
    doc_id: str,
    chunk_id: str,
    store: SQLiteRAGStore = Depends(get_store),
    worker: CoalescingEmbedWorker = Depends(get_worker),
    event_bus: GraphEventBus = Depends(get_event_bus),
) -> MutationResponse:
    t0 = time.perf_counter()
    fanout_ids, edges_added, edges_removed, total = await anyio.to_thread.run_sync(
        store.delete_chunk, doc_id, chunk_id
    )
    db_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    event_bus.publish(
        "chunk_deleted",
        doc_id=doc_id,
        data={
            "chunk_id": chunk_id,
            "edges_added": [e.model_dump() for e in edges_added],
            "edges_removed": [e.model_dump() for e in edges_removed],
            "total_chunks": total,
        },
    )

    for cid in fanout_ids:
        await worker.schedule(cid)

    return MutationResponse(
        status="deleted",
        doc_id=doc_id,
        affected_chunk_ids=[chunk_id, *fanout_ids],
        telemetry=SyncTelemetry(
            total_chunks=total,
            queued_for_embed=len(fanout_ids),
            db_write_ms=db_ms,
        ),
    )


@router.post("/{doc_id}/reorder", response_model=MutationResponse)
async def reorder_chunks(
    doc_id: str,
    op: ChunkReorderOp,
    store: SQLiteRAGStore = Depends(get_store),
    worker: CoalescingEmbedWorker = Depends(get_worker),
    event_bus: GraphEventBus = Depends(get_event_bus),
) -> MutationResponse:
    t0 = time.perf_counter()
    order_pairs = [(item.chunk_id, item.position) for item in op.order]
    fanout_ids, nodes, structural_edges, total = await anyio.to_thread.run_sync(
        store.reorder_chunks, doc_id, order_pairs
    )
    db_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    event_bus.publish(
        "chunks_reordered",
        doc_id=doc_id,
        data={
            "nodes": [n.model_dump() for n in nodes],
            "structural_edges": [e.model_dump() for e in structural_edges],
        },
    )

    for cid in fanout_ids:
        await worker.schedule(cid)

    return MutationResponse(
        status="reordered",
        doc_id=doc_id,
        affected_chunk_ids=fanout_ids,
        telemetry=SyncTelemetry(
            total_chunks=total,
            queued_for_embed=len(fanout_ids),
            db_write_ms=db_ms,
        ),
    )