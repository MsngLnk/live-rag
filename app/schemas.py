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


class DocumentSummary(BaseModel):
    doc_id: str
    title: str
    total_chunks: int
    synced_chunks: int
    updated_at: float

    model_config = ConfigDict(from_attributes=True)


# --- Explicit Block Mutation Ops ---

class ChunkUpsertOp(BaseModel):
    chunk_id: str = Field(..., min_length=1, max_length=128)
    block_type: Literal["heading", "paragraph", "table"] = "paragraph"
    content: str
    position: int = Field(..., ge=0)
    version: int = Field(..., ge=1)
    immediate: bool = False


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
    vector_drift: float | None = None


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
    flush_skipped_bulk: bool = False
    pending_dirty_chunks: int = 0


# --- Real-Time Graph & Data Panel Inspector Schemas ---

class SemanticEdge(BaseModel):
    source_id: str
    target_id: str
    score: float


class StructuralEdge(BaseModel):
    source_id: str
    target_id: str
    relation: Literal["parent", "next"]


class GraphNodeSummary(BaseModel):
    chunk_id: str
    doc_id: str
    block_type: str
    heading_path: str
    parent_id: str | None = None
    prev_id: str | None = None
    next_id: str | None = None
    content_preview: str
    position: int
    text_version: int
    embedded_version: int
    state: Literal["dirty", "synced"]


class GraphSnapshotResponse(BaseModel):
    event_seq: int
    doc_id: str | None = None
    nodes: list[GraphNodeSummary] = Field(default_factory=list)
    semantic_edges: list[SemanticEdge] = Field(default_factory=list)
    structural_edges: list[StructuralEdge] = Field(default_factory=list)


class NeighborDetail(BaseModel):
    chunk_id: str
    direction: Literal["outgoing", "incoming"]
    block_type: str
    heading_path: str
    content_preview: str
    score: float


class NodeDetailResponse(BaseModel):
    chunk_id: str
    doc_id: str
    doc_title: str
    block_type: str
    heading_path: str
    parent_id: str | None = None
    prev_id: str | None = None
    next_id: str | None = None
    position: int
    content: str
    embed_text: str
    content_hash: str | None = None
    text_version: int
    embedded_version: int
    state: Literal["dirty", "synced"]
    updated_at: float
    neighbors: list[NeighborDetail] = Field(default_factory=list)
    vector_preview: list[float] = Field(default_factory=list)
    
    
class UploadDocumentResponse(BaseModel):
    doc_id: str
    title: str
    filename: str
    total_chunks: int
    ingest_status: Literal["queued"] = "queued"
    parse_ms: float
    db_write_ms: float