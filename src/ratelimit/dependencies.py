"""Runtime dependency clients and readiness probes."""

from __future__ import annotations

import asyncio
from typing import Protocol

import redis.asyncio as redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .config import Settings

_PROBE_TIMEOUT_SECONDS = 2.0
_CONNECT_TIMEOUT_SECONDS = 2


class DependencyChecks(Protocol):
    """Minimal interface used by the readiness endpoint."""

    async def check_postgres(self) -> bool: ...

    async def check_redis(self) -> bool: ...

    async def aclose(self) -> None: ...


class RuntimeDependencies:
    """Lazily connected PostgreSQL and Redis clients with bounded probes."""

    def __init__(self, settings: Settings) -> None:
        self._engine: AsyncEngine = create_async_engine(
            settings.database_url,
            pool_pre_ping=True,
            connect_args={"connect_timeout": _CONNECT_TIMEOUT_SECONDS},
        )
        self._redis = redis.Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=_PROBE_TIMEOUT_SECONDS,
            socket_timeout=_PROBE_TIMEOUT_SECONDS,
            decode_responses=True,
        )

    async def check_postgres(self) -> bool:
        try:
            async with asyncio.timeout(_PROBE_TIMEOUT_SECONDS):
                async with self._engine.connect() as connection:
                    await connection.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def check_redis(self) -> bool:
        try:
            async with asyncio.timeout(_PROBE_TIMEOUT_SECONDS):
                return bool(await self._redis.ping())
        except Exception:
            return False

    @property
    def redis_client(self) -> redis.Redis:
        return self._redis

    async def aclose(self) -> None:
        try:
            await self._engine.dispose()
        finally:
            await self._redis.aclose()
