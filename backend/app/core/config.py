"""Application configuration loaded from environment variables."""

from typing import Any, Dict, List, Literal, Optional, get_args

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_JWT_SECRET = "change-me-to-a-long-random-string"
MIN_JWT_SECRET_LEN = 32


PIIType = Literal["email", "phone", "credit_card", "us_ssn", "ca_sin", "iban"]


class TierLimits:
    # `models` is enforced on every query/agent request (app/api/deps/access.py). Entries are
    # exact model names, provider wildcards like "ollama:*", or "*" for everything.
    TIERS = {
        "free": {
            "requests_per_minute": 10,
            "documents_per_month": 50,
            "storage_gb": 1,
            "max_collections": 5,
            "concurrent_queries": 2,
            "models": ["gpt-4o-mini", "claude-haiku-4-5"],
        },
        "pro": {
            "requests_per_minute": 60,
            "documents_per_month": 1000,
            "storage_gb": 50,
            "max_collections": 50,
            "concurrent_queries": 10,
            "models": [
                "gpt-4o", "gpt-4o-mini", "claude-haiku-4-5", "claude-sonnet-5-5", "claude-opus-5-5",
            ],
        },
        "enterprise": {
            "requests_per_minute": 300,
            "documents_per_month": -1,  # unlimited
            "storage_gb": 500,
            "max_collections": -1,
            "concurrent_queries": 50,
            "models": ["*"],
        },
    }

    @classmethod
    def get(cls, tier: str) -> dict:
        return cls.TIERS.get(tier, cls.TIERS["free"])


class Settings(BaseSettings):
    # App
    app_name: str = "AgentRAG"
    app_env: str = "development"
    app_debug: bool = True
    cors_origins: str = "http://localhost:3000,http://localhost:3001,http://localhost:5173"
    max_upload_size_mb: int = 100
    log_level: str = "INFO"

    # Brute-force protection: stricter, IP-keyed limit for unauthenticated auth
    # endpoints (login/register/refresh), independent of tenant tier.
    auth_rate_limit_per_minute: int = 10
    # Only trust X-Forwarded-For / X-Real-IP when running behind a proxy you control
    # (e.g. an ingress/LB). If false, the IP comes from the direct socket so clients
    # cannot spoof their identity to evade IP rate limits.
    trust_proxy_headers: bool = False

    # Database
    database_url: str = "postgresql+asyncpg://agentrag:agentrag@localhost:5432/agentrag"
    database_sync_url: str = "postgresql://agentrag:agentrag@localhost:5432/agentrag"

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # MinIO
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_bucket: str = "agentrag"
    minio_use_ssl: bool = False

    # JWT
    jwt_secret: str = "change-me-to-a-long-random-string"
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 30
    jwt_refresh_token_expire_days: int = 7

    # OAuth2
    google_client_id: Optional[str] = None
    google_client_secret: Optional[str] = None
    github_client_id: Optional[str] = None
    github_client_secret: Optional[str] = None
    oauth_redirect_base: str = "http://localhost:3000/auth/callback"

    # LLM
    openai_api_key: Optional[str] = None
    anthropic_api_key: Optional[str] = None
    cohere_api_key: Optional[str] = None
    # Tavily API key for the agent web_search tool (C4). When unset, web search is
    # not offered and the tool reports itself as unconfigured rather than faking results.
    web_search_api_key: Optional[str] = None

    # External API resilience (F11): explicit timeout + bounded retries for all
    # LLM/embedding/rerank calls, so a hung or flaky upstream fails fast and self-heals.
    external_api_timeout_seconds: float = 30.0
    external_api_max_retries: int = 3

    # Model defaults. LLM model strings may be bare ("gpt-4o", "claude-opus-5-5") or
    # provider-qualified ("anthropic:claude-opus-5-5", "ollama:llama3.1:8b") — see app/llm/registry.py.
    default_embedding_model: str = "text-embedding-3-small"
    default_embedding_dimensions: int = 1536
    default_llm_model: str = "gpt-4o"
    # Cheap model for helper calls: HyDE / multi-query rewrites, multi-hop follow-ups, the
    # LLM-as-judge evaluator, agent summarize/compare tools. With Claude: "claude-haiku-4-5".
    default_fast_model: str = "gpt-4o-mini"
    # Output cap for answers. Generous on purpose — hitting the cap truncates mid-sentence, and
    # on thinking models the cap also covers thinking tokens.
    llm_max_output_tokens: int = 16000
    # Extra OpenAI-compatible (or Anthropic-compatible, "kind": "anthropic") providers by name,
    # as JSON. e.g. {"ollama": {"base_url": "http://ollama:11434/v1"}}. See app/llm/registry.py.
    llm_endpoints: Dict[str, Dict[str, Any]] = {}
    # Opt Claude requests into the server-side refusal fallback (fallbacks="default"): a request a
    # safety classifier declines is re-run on Anthropic's recommended fallback model in-call.
    anthropic_refusal_fallback: bool = True
    default_reranker_model: str = "rerank-english-v3.0"
    # Optional local cross-encoder (sentence-transformers) used for re-ranking when no
    # Cohere key is set, e.g. "cross-encoder/ms-marco-MiniLM-L-6-v2". Heavy (pulls torch).
    local_reranker_model: Optional[str] = None
    # Model for contextual compression, conversation summaries and graph extraction — simple
    # extraction tasks (A2). Unset = DEFAULT_FAST_MODEL, so a Claude-only deployment stays on Claude.
    default_compression_model: Optional[str] = None

    # Conversation memory (competitive-phase item 2): bound the chat history sent to the
    # generator so long sessions can't blow the context window or inflate cost. The most
    # recent `conversation_recent_messages` messages are kept verbatim (trimmed to
    # `conversation_token_budget` tokens); older turns are distilled into a running summary
    # (via `compression_model`) when `conversation_summary_enabled`.
    conversation_recent_messages: int = 6
    conversation_token_budget: int = 1500
    conversation_summary_enabled: bool = True

    # Guardrails (docs/learn/blocks/06-guardrails.md). A request can switch PII redaction, moderation
    # and grounding on, never off. Injection screening of retrieved text is set only here.
    guardrail_injection: Literal["off", "heuristic", "llm"] = "heuristic"
    guardrail_injection_action: Literal["remove", "flag"] = "remove"
    guardrail_pii: Literal["off", "redact"] = "off"
    # Not empty: redaction that redacts nothing would look enabled.
    guardrail_pii_types: List[PIIType] = Field(default=list(get_args(PIIType)), min_length=1)
    guardrail_moderation: Literal["off", "llm"] = "off"
    guardrail_grounding: Literal["off", "llm"] = "off"

    # Query embedding cache (competitive-phase item 5): cache query embeddings in Redis so a
    # repeated question skips the embedding API call. Keyed by (model, sha256(text)). Fail-soft.
    embedding_cache_enabled: bool = True
    embedding_cache_ttl_seconds: int = 86400

    # Celery
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    @property
    def compression_model(self) -> str:
        return self.default_compression_model or self.default_fast_model

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @model_validator(mode="after")
    def _embedding_dimensions_match_model(self):
        """Fail at startup, not at the first upload, when the vector size can't be right.

        ``chunks.embedding`` is a fixed-size column (see app/services/rag/vector_schema.py), so
        the configured model must produce exactly DEFAULT_EMBEDDING_DIMENSIONS numbers.
        """
        from app.core.embedding_models import known_dimensions

        expected = known_dimensions(self.default_embedding_model)
        if expected is not None and expected != self.default_embedding_dimensions:
            raise ValueError(
                f"DEFAULT_EMBEDDING_MODEL={self.default_embedding_model!r} produces {expected}-dimensional "
                f"vectors but DEFAULT_EMBEDDING_DIMENSIONS={self.default_embedding_dimensions}. "
                f"Set DEFAULT_EMBEDDING_DIMENSIONS={expected}."
            )
        return self

    @model_validator(mode="after")
    def _reject_insecure_defaults_outside_dev(self):
        """Fail fast at startup if running outside development with default secrets.

        A weak/default JWT secret lets anyone forge tokens; default object-store
        credentials expose every stored document. Better to crash loudly on boot than
        to run silently insecure. Development keeps the convenient defaults.
        """
        if self.app_env == "development":
            return self

        problems = []
        if self.jwt_secret == DEFAULT_JWT_SECRET:
            problems.append("JWT_SECRET is still the default placeholder")
        elif len(self.jwt_secret) < MIN_JWT_SECRET_LEN:
            problems.append(f"JWT_SECRET must be at least {MIN_JWT_SECRET_LEN} characters")
        if self.minio_access_key == "minioadmin" or self.minio_secret_key == "minioadmin":
            problems.append("MinIO credentials are still the default 'minioadmin'")

        if problems:
            raise ValueError(
                f"Insecure configuration for APP_ENV={self.app_env!r}: "
                + "; ".join(problems)
                + ". Set strong values in the environment, or use APP_ENV=development locally."
            )
        return self

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


settings = Settings()
