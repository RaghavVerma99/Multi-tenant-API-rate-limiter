"""Optional live PostgreSQL test for idempotent plan seeding."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import delete, select

from ratelimit.config import Settings
from ratelimit.db import Database
from ratelimit.models import Plan
from ratelimit.seed import seed_plans

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_seed_plans_is_idempotent() -> None:
    if os.environ.get("RUN_INTEGRATION") != "1":
        pytest.skip("set RUN_INTEGRATION=1 with local PostgreSQL and Redis running to run")

    settings = Settings.from_env()
    database = Database(settings.database_url)
    try:
        await database.create_schema()
        await seed_plans(settings)
        await seed_plans(settings)
        async with database.session_factory() as session:
            rows = (await session.execute(select(Plan).where(Plan.name.in_(["starter", "growth"])))).scalars().all()
            names = sorted(row.name for row in rows)
            assert names == ["growth", "starter"]
        # cleanup only the seeded demo plans created by name
        async with database.session_factory() as session:
            await session.execute(delete(Plan).where(Plan.name.in_([f"starter", "growth"])))
            await session.commit()
    finally:
        await database.dispose()
