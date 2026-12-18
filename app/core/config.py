"""
Application Configuration and Environment Settings.
Validated at startup using Pydantic Settings (PEP 621 / Pydantic v2).
"""

from functools import lru_cache
from typing import Literal, Optional

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Application Mode
    ENVIRONMENT: Literal["development", "testing", "production"] = "development"
    LOG_LEVEL: str = "INFO"
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # PostgreSQL Connection Strings
    # Toggle USE_RDS=false (via env or .env) to route runtime, Alembic, and pytest to local pgvector
    USE_RDS: bool = True
    # Async driver for FastAPI runtime queries (non-superuser app_user enforces RLS)
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/support_ai_db"
    # Sync/admin driver for Alembic database migrations and seeding
    DATABASE_URL_SYNC: str = "postgresql+psycopg://postgres:postgres@localhost:5432/support_ai_db"
    DATABASE_ADMIN_URL: Optional[str] = None
    LOCAL_DATABASE_URL: str = "postgresql+asyncpg://app_user:app_pass@localhost:5433/support_ai_db"
    LOCAL_DATABASE_ADMIN_URL: str = (
        "postgresql+asyncpg://postgres:postgres@localhost:5433/support_ai_db"
    )
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 5

    # JWT Authentication & Cryptographic Parameters
    JWT_SECRET_KEY: str = "dev-secret-key-change-in-production-min-32-chars"
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    JWT_ISSUER: str = "support-ai-backend"
    JWT_AUDIENCE: str = "support-ai-services"
    # Redis Configuration & Caching
    REDIS_URL: str = "redis://localhost:6379/0"
    USER_CACHE_TTL_SECONDS: int = 300  # 5-minute cache TTL for user sessions (Cache-Aside)

    # Internal Service-to-Service HMAC Request Signing & Orchestrator HITL Callback
    INTERNAL_SERVICE_KEY: str = "dev-internal-service-key-change-in-production"
    INTERNAL_SIGNATURE_MAX_SKEW_SECONDS: int = 60
    ALLOWED_INTERNAL_SERVICES: str = "mcp-service,agent-orchestrator"
    ORCHESTRATOR_INTERNAL_URL: Optional[str] = None

    # External Independent RAG Microservice Integration (Option A)
    RAG_SERVICE_URL: Optional[str] = None
    RAG_SERVICE_TOKEN: Optional[str] = None
    RAG_TIMEOUT_SECONDS: float = 30.0
    RAG_MAX_UPLOAD_BYTES: int = 25 * 1024 * 1024

    # Cursor-Based Keyset Pagination & Export Controls
    DEFAULT_PAGE_SIZE: int = 10
    MAX_PAGE_SIZE: int = 50
    PAGINATION_CURSOR_TTL_SECONDS: int = 3600
    PAGINATION_COUNT_STATEMENT_TIMEOUT_MS: int = 1500
    PAGINATION_COUNT_CACHE_TTL_SECONDS: int = 15
    PAGINATION_EXPORT_MAX_ROWS: int = 5000

    # Pydantic v2 Settings Configuration
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # Ignore extra environment variables not defined here
    )

    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        """Apply USE_RDS toggle and reject empty, short, or dev secrets in production."""
        if not self.USE_RDS:
            self.DATABASE_URL = self.LOCAL_DATABASE_URL
            self.DATABASE_ADMIN_URL = self.LOCAL_DATABASE_ADMIN_URL
            self.DATABASE_URL_SYNC = self.LOCAL_DATABASE_ADMIN_URL

        if self.ENVIRONMENT == "production":
            for field_name in ("JWT_SECRET_KEY", "INTERNAL_SERVICE_KEY"):
                val = (getattr(self, field_name) or "").strip()
                if not val or len(val) < 32 or val.startswith("dev-"):
                    raise ValueError(
                        f"{field_name} must be a non-default secret of at least 32 characters in production"
                    )
        return self

    @property
    def migration_database_url(self) -> str:
        """
        Return the asyncpg connection URL used for schema migrations and seeding.
        Allows runtime DATABASE_URL to run as non-superuser 'app_user' while
        Alembic and seeders retain table-owner privileges.
        """
        raw_url = self.DATABASE_ADMIN_URL or self.DATABASE_URL_SYNC or self.DATABASE_URL
        if raw_url.startswith("postgresql+psycopg://"):
            return raw_url.replace("postgresql+psycopg://", "postgresql+asyncpg://", 1)
        if raw_url.startswith("postgresql://"):
            return raw_url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return raw_url


@lru_cache
def get_settings() -> Settings:
    """
    Returns a cached singleton instance of application settings.
    Ensures .env is read once during application startup.
    """
    return Settings()
