"""Database engine/session helpers and local schema bootstrap."""

from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from .config import Settings
from .loop import selector_loop_factory
from .models import Base

_CONNECT_TIMEOUT_SECONDS = 2


class Database:
    """Owns the async PostgreSQL engine and session factory."""

    def __init__(self, database_url: str) -> None:
        self.engine: AsyncEngine = create_async_engine(
            database_url,
            pool_pre_ping=True,
            connect_args={"connect_timeout": _CONNECT_TIMEOUT_SECONDS},
        )
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            self.engine, expire_on_commit=False
        )

    async def create_schema(self) -> None:
        """Create the identity tables if they do not exist."""
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def dispose(self) -> None:
        await self.engine.dispose()


async def init_schema(settings: Settings | None = None) -> None:
    resolved_settings = settings or Settings.from_env()
    database = Database(resolved_settings.database_url)
    try:
        await database.create_schema()
    finally:
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(init_schema(), loop_factory=selector_loop_factory)
