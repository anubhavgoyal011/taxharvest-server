"""Runtime settings from environment variables (12-factor). No secrets in code."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _csv(name: str, default: str) -> tuple[str, ...]:
    return tuple(s.strip() for s in os.environ.get(name, default).split(",") if s.strip())


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


@dataclass(frozen=True)
class Settings:
    env: str = field(default_factory=lambda: _env("TH_ENV", "dev"))
    allowed_origins: tuple[str, ...] = field(
        default_factory=lambda: _csv("TH_ALLOWED_ORIGINS", "https://anubhavgoyal011.github.io,http://localhost:8000")
    )
    rules_file: str | None = field(default_factory=lambda: _env("TH_RULES_FILE"))
    max_body_bytes: int = field(default_factory=lambda: int(_env("TH_MAX_BODY_BYTES", "1000000")))
    engine_timeout_s: float = field(default_factory=lambda: float(_env("TH_ENGINE_TIMEOUT_S", "2.0")))
    teaser_per_hour_per_ip: int = field(default_factory=lambda: int(_env("TH_TEASER_PER_HOUR", "20")))
    # Shared access code that grants a season subscription (POST /v1/subscriptions/redeem)
    # until payments land. Leave unset to disable codes.
    dev_entitlement_token: str | None = field(default_factory=lambda: _env("TH_DEV_ENTITLEMENT_TOKEN"))
    # Dev only: directory of the built web app to serve at "/" (same origin as the API).
    static_dir: str | None = field(default_factory=lambda: _env("TH_STATIC_DIR"))

    # --- accounts -----------------------------------------------------------
    # Unset outside dev = accounts are off (sign-in and full plans answer 503) while the
    # free teaser keeps working.
    database_url: str | None = field(
        default_factory=lambda: _env("DATABASE_URL", "sqlite:///./taxharvest-dev.db" if _env("TH_ENV", "dev") == "dev" else None)
    )
    # Public base URL of this API (for the OAuth redirect), e.g. https://taxharvest-api.onrender.com
    public_url: str = field(default_factory=lambda: _env("TH_PUBLIC_URL", "http://localhost:8765"))
    google_client_id: str | None = field(default_factory=lambda: _env("GOOGLE_CLIENT_ID"))
    google_client_secret: str | None = field(default_factory=lambda: _env("GOOGLE_CLIENT_SECRET"))
    # Signs the short-lived OAuth state cookie. Must be set (and long) in production.
    session_secret: str = field(default_factory=lambda: _env("TH_SESSION_SECRET", "dev-only-insecure-secret-change-me"))
    session_days: int = field(default_factory=lambda: int(_env("TH_SESSION_DAYS", "7")))
    redeem_per_hour_per_ip: int = field(default_factory=lambda: int(_env("TH_REDEEM_PER_HOUR", "10")))

    # --- payments (Razorpay) ------------------------------------------------
    razorpay_key_id: str | None = field(default_factory=lambda: _env("RAZORPAY_KEY_ID"))
    razorpay_key_secret: str | None = field(default_factory=lambda: _env("RAZORPAY_KEY_SECRET"))
    razorpay_webhook_secret: str | None = field(default_factory=lambda: _env("RAZORPAY_WEBHOOK_SECRET"))
    price_paise: int = field(default_factory=lambda: int(_env("TH_PRICE_PAISE", "99900")))
    gst_bps: int = field(default_factory=lambda: int(_env("TH_GST_BPS", "1800")))

    @property
    def payments_configured(self) -> bool:
        return bool(self.razorpay_key_id and self.razorpay_key_secret)

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"

    @property
    def oauth_redirect_uri(self) -> str:
        return self.public_url.rstrip("/") + "/v1/auth/google/callback"

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    def check(self) -> None:
        """Fail fast on unsafe production config."""
        if not self.is_dev and self.database_url:
            if len(self.session_secret) < 32 or self.session_secret.startswith("dev-only"):
                raise RuntimeError("TH_SESSION_SECRET must be set to a long random value outside dev")
            if self.database_url.startswith("sqlite"):
                raise RuntimeError("DATABASE_URL must point at Postgres outside dev")
