from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # GitHub App
    github_app_id: str = ""
    github_app_slug: str = ""  # github.com/apps/{slug}; looked up via GET /app when empty
    github_app_private_key_path: Path = Path("/app/keys/github-app.pem")
    github_webhook_secret: str = ""
    github_api_url: str = "https://api.github.com"
    github_web_url: str = "https://github.com"
    bot_mention: str = "@codeagent"

    # Databases
    postgres_url: str = "postgresql+asyncpg://codeagent:password@postgres:5432/codeagent"
    redis_url: str = "redis://redis:6379/0"

    # LLM
    groq_api_key: str = ""
    groq_api_url: str = "https://api.groq.com/openai/v1/chat/completions"
    groq_model: str = "openai/gpt-oss-120b"  # final synthesis, PR descriptions
    groq_fallback_model: str = "openai/gpt-oss-20b"  # routing/reflection, and fallback for the main model
    groq_reasoning_effort: str = "low"  # gpt-oss reasoning budget; empty string omits the parameter
    ollama_llm_model: str = "qwen2.5:7b"
    llm_max_retries: int = 3
    llm_timeout_seconds: float = 120.0
    ollama_llm_timeout_seconds: float = 300.0
    # Groq's free tier allows ~8k tokens/minute per model, so prompts are budgeted in characters.
    llm_context_char_budget: int = 16_000
    reflection_context_char_budget: int = 4_000

    # Embeddings
    ollama_url: str = "http://ollama:11434"
    embedding_model: str = "nomic-embed-text"
    # nomic-embed-text has a hard 2048-token context; code tokenises at ~3 chars/token, so embedding input
    # is capped (the stored chunk keeps its full content).
    embedding_max_chars: int = 6000
    embedding_batch_size: int = 16
    embedding_max_retries: int = 3
    embedding_timeout_seconds: float = 60.0

    # ChromaDB
    chromadb_url: str = "http://chromadb:8000"

    # Indexing
    repos_dir: Path = Path("/repos")
    graph_db_filename: str = "graph.db"
    max_file_size_bytes: int = 500_000
    max_chunk_tokens: int = 1500
    skip_dirs: list[str] = Field(
        default_factory=lambda: [
            "node_modules", ".git", "vendor", "dist", "build", "__pycache__",
            ".venv", "venv", ".tox", ".mypy_cache", ".next", "target",
        ]
    )
    stale_job_minutes: int = 30
    git_timeout_seconds: int = 600
    git_max_attempts: int = 3
    github_timeout_seconds: int = 20
    github_max_retries: int = 3

    # Agent
    retrieval_top_k: int = 8
    retrieval_max_per_round: int = 12  # best hits kept after merging the top-k of every sub-query
    agent_max_iterations: int = 3
    traversal_max_neighbors: int = 20

    # PR generator
    pr_max_files: int = 50
    pr_patch_char_budget: int = 12_000

    log_level: str = "INFO"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])

    # Web sign-in: GitHub OAuth through the GitHub App's own client credentials
    github_client_id: str = ""
    github_client_secret: str = ""
    github_oauth_url: str = "https://github.com/login/oauth"
    oauth_redirect_uri: str = "http://localhost:8090/auth/callback"
    oauth_scope: str = "read:user repo"
    oauth_state_ttl_seconds: int = 600
    frontend_url: str = "http://localhost:3000"
    # Named JWT_SECRET_KEY in .env for continuity; no JWTs are issued. It derives the key that encrypts
    # each user's GitHub token inside their Redis session.
    jwt_secret_key: str = ""
    session_ttl_seconds: int = 28800
    session_cookie_secure: bool = False
    permission_cache_seconds: int = 900

    # Per-user query rate limit (token bucket): burst of 8, then one question per 20 s.
    rate_limit_capacity: int = 8
    rate_limit_refill_per_second: float = 0.05

    @property
    def asyncpg_dsn(self) -> str:
        # asyncpg speaks plain postgresql:// — strip the SQLAlchemy dialect suffix if present.
        return self.postgres_url.replace("postgresql+asyncpg://", "postgresql://", 1)

    @property
    def chromadb_host(self) -> str:
        return urlparse(self.chromadb_url).hostname or "localhost"

    @property
    def chromadb_port(self) -> int:
        return urlparse(self.chromadb_url).port or 8000

    @property
    def chromadb_ssl(self) -> bool:
        return urlparse(self.chromadb_url).scheme == "https"


@lru_cache
def get_settings() -> Settings:
    return Settings()
