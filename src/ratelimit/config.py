"""Environment-based application settings."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


class SettingsError(ValueError):
    """Raised when required configuration is missing or malformed."""


_REQUIRED_VARIABLES = ("DATABASE_URL", "REDIS_URL", "ADMIN_API_KEY")

DEFAULT_MAX_WEIGHTED_COST = 10_000
MAX_WEIGHTED_COST_LIMIT = 100_000


@dataclass(frozen=True)
class Settings:
    """Runtime configuration loaded from the environment."""

    app_env: str
    database_url: str = field(repr=False)
    redis_url: str = field(repr=False)
    admin_api_key: str = field(repr=False)
    max_weighted_cost: int = DEFAULT_MAX_WEIGHTED_COST

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        if env is None:
            load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)
            env = os.environ

        missing = [
            name
            for name in _REQUIRED_VARIABLES
            if not str(env.get(name, "")).strip()
        ]
        if missing:
            raise SettingsError(
                "Missing required configuration: " + ", ".join(missing)
            )

        database_url = str(env["DATABASE_URL"]).strip()
        redis_url = str(env["REDIS_URL"]).strip()
        admin_api_key = str(env["ADMIN_API_KEY"]).strip()

        if not database_url.startswith(("postgresql://", "postgresql+psycopg://")):
            raise SettingsError("DATABASE_URL must be a PostgreSQL URL")
        if not redis_url.startswith(("redis://", "rediss://")):
            raise SettingsError("REDIS_URL must be a Redis URL")

        app_env = str(env.get("APP_ENV", "local")).strip() or "local"

        raw_max_cost = str(
            env.get("MAX_WEIGHTED_COST", str(DEFAULT_MAX_WEIGHTED_COST))
        ).strip()
        try:
            max_weighted_cost = int(raw_max_cost)
        except ValueError:
            raise SettingsError("MAX_WEIGHTED_COST must be an integer") from None
        if not 1 <= max_weighted_cost <= MAX_WEIGHTED_COST_LIMIT:
            raise SettingsError(
                f"MAX_WEIGHTED_COST must be between 1 and {MAX_WEIGHTED_COST_LIMIT}"
            )

        return cls(
            app_env=app_env,
            database_url=database_url,
            redis_url=redis_url,
            admin_api_key=admin_api_key,
            max_weighted_cost=max_weighted_cost,
        )
