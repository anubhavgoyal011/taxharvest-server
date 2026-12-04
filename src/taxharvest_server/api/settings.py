"""Runtime settings from environment variables (12-factor). No secrets in code."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _csv(name: str, default: str) -> tuple[str, ...]:
    return tuple(s.strip() for s in os.environ.get(name, default).split(",") if s.strip())


@dataclass(frozen=True)
class Settings:
    env: str = field(default_factory=lambda: os.environ.get("TH_ENV", "dev"))
    allowed_origins: tuple[str, ...] = field(
        default_factory=lambda: _csv(
            "TH_ALLOWED_ORIGINS", "https://anubhavgoyal011.github.io,http://localhost:8000"
        )
    )
    rules_file: str | None = field(default_factory=lambda: os.environ.get("TH_RULES_FILE"))
    max_body_bytes: int = field(default_factory=lambda: int(os.environ.get("TH_MAX_BODY_BYTES", 1_000_000)))
    engine_timeout_s: float = field(default_factory=lambda: float(os.environ.get("TH_ENGINE_TIMEOUT_S", 2.0)))
    teaser_per_hour_per_ip: int = field(default_factory=lambda: int(os.environ.get("TH_TEASER_PER_HOUR", 20)))
    # Shared unlock code standing in for real entitlements until login + payments land
    # (phase 3). Works in any environment when set; leave unset to require payment.
    dev_entitlement_token: str | None = field(default_factory=lambda: os.environ.get("TH_DEV_ENTITLEMENT_TOKEN"))
    # Dev only: directory of the built web app to serve at "/" (same origin as the API).
    static_dir: str | None = field(default_factory=lambda: os.environ.get("TH_STATIC_DIR"))

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"
