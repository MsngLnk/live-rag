from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    db_path: str = "live_rag.db"
    embed_model: str = "BAAI/bge-small-en-v1.5"
    embed_dim: int = 384
    debounce_seconds: float = 1.5
    flush_timeout_seconds: float = 0.2
    rrf_k: int = 60

    # Real-time graph & SSE settings
    graph_knn_k: int = 3
    graph_min_similarity: float = 0.35
    sse_heartbeat_seconds: float = 15.0
    sse_queue_maxsize: int = 256
    
    # Document upload & mid-ingest query guardrails
    max_upload_bytes: int = 15 * 1024 * 1024  # 15 MB
    upload_max_paragraph_words: int = 350
    query_max_sync_flush: int = 5

    model_config = {"env_prefix": "LIVERAG_"}