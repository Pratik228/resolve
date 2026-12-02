"""Runtime config. Secrets come from the environment, never from code."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"
    log_level: str = "INFO"
    database_url: str = "sqlite:///./resolve.db"
    checkpoint_database_url: str = ""
    redis_url: str = "redis://localhost:6379/0"
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection: str = "northwind_kb"

    anthropic_api_key: str = ""

    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "https://cloud.langfuse.com"

    demo_spend_cap_usd: float = 5.0
    rate_limit_per_minute: int = 30
    ip_hash_salt: str = "change-me"
    api_cors_origins: str = "http://localhost:3000"

    auto_approve_usd: float = 100.0
    max_steps: int = 12
    max_draft_retries: int = 2
    rerank_top_n: int = 4
    retrieve_k: int = 20

    # off = deterministic rules (CI). replay = recorded Claude outputs, $0. live = Anthropic API, capped.
    # capture = replay, and every miss is queued in evals/recordings/pending/ for an offline model pass.
    resolve_llm: str = "off"
    llm_model: str = "claude-opus-5-5"
    record_llm: bool = False
    # Which recorded outputs replay serves: blind (fresh Claude context, no labels) | dev (written with labels in view)
    llm_recordings: str = "blind"
    retrieval_backend: str = "memory"  # memory (numpy, CI) | qdrant (dense search served by Qdrant at qdrant_url)
    embedding_model: str = "bge-small"  # bge-small | hash-384 (no-download fallback)
    hybrid_bm25_weight: float = 1.0  # RRF weight of BM25 vs dense; 1.0 chosen on the dev split
    reranker: str = "identity"  # identity | minilm (cross-encoder, fastembed)
    query_rewrite: str = "off"  # off | rules | llm

    data_dir: Path = Field(default=ROOT / "data")
    evals_dir: Path = Field(default=ROOT / "evals")

    @property
    def llm_enabled(self) -> bool:
        return self.resolve_llm.strip().lower() in {"replay", "live", "capture"}


@lru_cache
def get_settings() -> Settings:
    return Settings()
