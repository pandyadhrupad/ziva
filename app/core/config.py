"""Application configuration using Pydantic Settings with fail-closed validation."""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnv = Literal["local", "test", "staging", "prod"]
LLMProvider = Literal["gemini", "openai_compatible"]


class Settings(BaseSettings):
    """Typed environment-driven settings for ziva-api."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Runtime environment
    app_env: AppEnv = "local"
    app_name: str = "ziva-api"
    log_level: str = "INFO"
    enable_openapi_docs: bool | None = None
    port: int = Field(default=8000, ge=1, le=65535)

    # Database
    database_url: str = "sqlite+aiosqlite:///./ziva_dev.db"
    db_echo: bool = False
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=10, ge=0, le=100)

    # Worker
    run_inline_worker: bool = False
    worker_poll_interval_seconds: float = Field(default=1.0, gt=0.05, le=60.0)
    worker_lease_seconds: int = Field(default=60, ge=5, le=600)
    worker_max_attempts: int = Field(default=5, ge=1, le=20)
    worker_batch_size: int = Field(default=20, ge=1, le=200)
    worker_retry_base_seconds: int = Field(default=5, ge=1, le=300)

    # Secrets & crypto (required in non-test environments)
    token_encryption_keys: str = ""
    meta_app_secret: str = ""
    meta_verify_token: str = ""
    admin_api_key: str = ""

    # Dev-only Meta token fallback (tightly gated)
    allow_dev_token_fallback: bool = False
    dev_fallback_tenant_slug: str = "ziva-demo"
    meta_sandbox_access_token: str = ""

    # Meta Graph API
    meta_graph_api_version: str = "v27.0"
    meta_graph_base_url: str = "https://graph.facebook.com"
    meta_test_phone_number_id: str = ""
    meta_http_timeout_seconds: float = Field(default=15.0, gt=0.5, le=120.0)
    max_webhook_body_bytes: int = Field(default=2 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)

    # Edge rate limiting (never applied to valid HMAC-signed Meta POST /webhook)
    admin_rate_limit_per_min: int = Field(default=120, ge=1, le=10000)
    invalid_sig_rate_limit_per_min: int = Field(default=30, ge=1, le=10000)

    # LLM configuration
    llm_provider: LLMProvider = "gemini"
    llm_base_url: str = ""
    llm_model: str = "gemini-2.5-flash-lite"
    llm_api_key: str = ""
    llm_max_output_tokens: int = Field(default=400, ge=64, le=400)
    llm_timeout_seconds: float = Field(default=20.0, gt=0.5, le=120.0)
    llm_thinking_budget: int = Field(default=0, ge=0, le=0)

    # Notifications & integrations
    resend_api_key: str = ""
    email_from_address: str = "noreply@ziva.dhrupad.dev"
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    google_sheets_access_token: str = ""
    google_sheets_service_account_json: str = ""

    # Knowledge PDF upload constraints
    max_pdf_upload_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=25 * 1024 * 1024)
    max_pdf_pages: int = Field(default=100, ge=1, le=500)

    # Commerce webhook replay protection
    stripe_tolerance_seconds: int = Field(default=300, ge=30, le=3600)
    custom_webhook_tolerance_seconds: int = Field(default=300, ge=30, le=3600)

    @field_validator("meta_graph_api_version")
    @classmethod
    def _validate_graph_version(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not cleaned.startswith("v"):
            raise ValueError("META_GRAPH_API_VERSION must start with 'v' (e.g., v27.0)")
        return cleaned

    @field_validator("meta_graph_base_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @model_validator(mode="after")
    def _apply_env_defaults(self) -> Settings:
        if self.enable_openapi_docs is None:
            self.enable_openapi_docs = self.app_env != "prod"
        return self

    @property
    def is_prod(self) -> bool:
        return self.app_env == "prod"

    @property
    def is_test(self) -> bool:
        return self.app_env == "test"

    @property
    def encryption_key_list(self) -> list[str]:
        return [k.strip() for k in self.token_encryption_keys.split(",") if k.strip()]

    @property
    def effective_docs_enabled(self) -> bool:
        return bool(self.enable_openapi_docs)

    def dev_token_fallback_allowed_for(self, tenant_slug: str) -> bool:
        """Strictly gate env fallback token to local/test and matching demo slug."""
        return (
            self.app_env in ("local", "test")
            and self.allow_dev_token_fallback
            and bool(self.meta_sandbox_access_token.strip())
            and tenant_slug == self.dev_fallback_tenant_slug
        )

    def validate_startup_secrets(self, *, has_platform_key_in_db: bool = False) -> None:
        """Fail fast if required secrets or safe Cloud Run DB config are missing."""
        if self.app_env == "test":
            return

        missing: list[str] = []
        if not self.meta_app_secret.strip():
            missing.append("META_APP_SECRET")
        if not self.meta_verify_token.strip():
            missing.append("META_VERIFY_TOKEN")
        if not self.encryption_key_list:
            missing.append("TOKEN_ENCRYPTION_KEYS")
        if not has_platform_key_in_db and not self.admin_api_key.strip():
            missing.append(
                "ADMIN_API_KEY (required when no active platform_admin key exists in DB)"
            )

        if missing:
            raise RuntimeError(
                "Refusing to start with missing required secrets: " + ", ".join(missing)
            )

        if self.app_env in ("staging", "prod") and self.allow_dev_token_fallback:
            raise RuntimeError("ALLOW_DEV_TOKEN_FALLBACK must be false in staging/prod.")

        if (os.getenv("K_SERVICE") or self.app_env == "prod") and self.database_url.startswith(
            "sqlite"
        ):
            raise RuntimeError(
                "Cloud Run / production deployments require PostgreSQL, never SQLite."
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()


def clear_settings_cache() -> None:
    """Reset settings cache (used in tests after monkeypatching env)."""
    get_settings.cache_clear()
