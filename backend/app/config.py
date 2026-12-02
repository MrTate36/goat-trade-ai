"""Application configuration loaded from environment variables.

Secrets (JWT key, vault key, broker keys, LLM key) are only ever read on the
server. Nothing in this module is exposed to the frontend.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


@dataclass
class Settings:
    env: str = field(default_factory=lambda: os.getenv("APP_ENV", "development"))
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", "sqlite:///./goat_trade.db"))
    redis_url: str | None = field(default_factory=lambda: os.getenv("REDIS_URL") or None)

    # Security
    jwt_secret: str = field(default_factory=lambda: os.getenv("JWT_SECRET", ""))
    jwt_ttl_minutes: int = field(default_factory=lambda: _int("JWT_TTL_MINUTES", 30))
    # Fernet key (urlsafe base64, 32 bytes) used to encrypt broker credentials,
    # TOTP secrets and notification channel secrets at rest.
    vault_key: str = field(default_factory=lambda: os.getenv("VAULT_KEY", ""))
    cookie_secure: bool = field(default_factory=lambda: _bool("COOKIE_SECURE", False))
    allow_registration: bool = field(default_factory=lambda: _bool("ALLOW_REGISTRATION", True))
    public_app_url: str = field(default_factory=lambda: os.getenv("PUBLIC_APP_URL", "http://localhost:3000"))

    # Market data
    market_data_provider: str = field(default_factory=lambda: os.getenv("MARKET_DATA_PROVIDER", "simulated"))
    max_quote_staleness_s: float = field(default_factory=lambda: _float("MAX_QUOTE_STALENESS_S", 15.0))

    # Scanner
    scanner_enabled: bool = field(default_factory=lambda: _bool("SCANNER_ENABLED", True))
    scanner_interval_s: int = field(default_factory=lambda: _int("SCANNER_INTERVAL_S", 60))
    approval_ttl_s: int = field(default_factory=lambda: _int("APPROVAL_TTL_S", 180))
    grant_ttl_s: int = field(default_factory=lambda: _int("GRANT_TTL_S", 30))

    # AI (explanations / chat only - never used for numbers or execution)
    anthropic_model: str = field(default_factory=lambda: os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5"))
    ai_enabled: bool = field(default_factory=lambda: _bool("AI_ENABLED", True))

    # News / calendar (optional real providers)
    finnhub_api_key: str | None = field(default_factory=lambda: os.getenv("FINNHUB_API_KEY") or None)

    def __post_init__(self) -> None:
        if not self.jwt_secret:
            if self.env == "production":
                raise RuntimeError("JWT_SECRET must be set in production")
            self.jwt_secret = secrets.token_urlsafe(48)
        if not self.vault_key:
            if self.env == "production":
                raise RuntimeError("VAULT_KEY must be set in production")
            # Dev only: ephemeral key -> stored credentials unreadable after restart.
            from cryptography.fernet import Fernet

            self.vault_key = Fernet.generate_key().decode()


settings = Settings()
