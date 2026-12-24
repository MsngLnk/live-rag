from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator


# --- Document Schemas ---

class DocumentCreate(BaseModel):
    doc_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=256)

    @field_validator("title")
    @classmethod
    def strip_title(cls, v: str) -> str:
        return v.strip()


class DocumentTitleUpdate(BaseModel):
    title: str = Field(..., min_length=1, max_length=256)


class DocumentResponse(BaseModel):
    doc_id: str
    title: str
    updated_at: float

    model_config = ConfigDict(from_attributes=True)


# --- Explicit Block Mutation Ops ---

class ChunkUpsertOp(BaseModel):
    chunk_id: str = Field(..., min_length=1, max_length=128)
    block_type: Literal["heading", "paragraph", "table"] = "paragraph"
    content: str
    position: int = Field(..., ge=0)
    version: int = Field(..., ge=1)
    immediate: bool = False  # Set True on editor blur/explicit save to skip debounce


class ChunkOrderItem(BaseModel):
    chunk_id: str
    position: int = Field(..., ge=0)


class ChunkReorderOp(BaseModel):
    order: list[ChunkOrderItem] = Field(default_factory=list)


# --- Telemetry & Mutation Responses ---

class SyncTelemetry(BaseModel):
    chunks_reembedded: int = 0
    total_chunks: int = 0
    skipped_by_hash: int = 0
    skipped_by_version: int = 0
    queued_for_embed: int = 0
    embed_ms: float = 0.0
    db_write_ms: float = 0.0


class MutationResponse(BaseModel):
    status: Literal["accepted", "synced", "skipped", "deleted", "reordered"]
    doc_id: str
    affected_chunk_ids: list[str] = Field(default_factory=list)
    telemetry: SyncTelemetry


class ChunkResponse(BaseModel):
    chunk_id: str
    doc_id: str
    block_type: str
    heading_path: str
    content: str
    position: int
    text_version: int
    embedded_version: int

    model_config = ConfigDict(from_attributes=True)


# --- Hybrid RAG Query Schemas ---

class QueryRequest(BaseModel):
    query: str = Field(..., min_length=1)
    doc_id: str | None = None
    top_k: int = Field(default=5, ge=1, le=50)


class RetrievedChunk(BaseModel):
    chunk_id: str
    doc_id: str
    heading_path: str
    content: str
    rrf_score: float
    source: Literal["hybrid", "vector", "fts", "dirty_fallback"]


class QueryResponse(BaseModel):
    query: str
    results: list[RetrievedChunk] = Field(default_factory=list)
    flushed_dirty_chunks: int = 0
    flush_timed_out: bool = False
    flush_ms: float = 0.0
    search_ms: float = 0.0