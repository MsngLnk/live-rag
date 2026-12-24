from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    db_path: str = "live_rag.db"
    embed_model: str = "BAAI/bge-small-en-v1.5"
    embed_dim: int = 384
    debounce_seconds: float = 1.5
    flush_timeout_seconds: float = 0.2
    rrf_k: int = 60

    model_config = {"env_prefix": "LIVERAG_"}
    