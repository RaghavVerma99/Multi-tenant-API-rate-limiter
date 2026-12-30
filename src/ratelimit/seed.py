"""Idempotent local plan seeding for the M2 control plane."""

from __future__ import annotations

import asyncio

from sqlalchemy import select

from .config import Settings
from .db import Database
from .loop import selector_loop_factory
from .models import Plan

DEFAULT_PLANS = [
    {
        "name": "starter",
        "scope": "tenant",
        "algorithm": "fixed_window",
        "limit_value": 60,
        "window_seconds": 60,
        "capacity": None,
        "refill_rate_per_second": None,
    },
    {
        "name": "growth",
        "scope": "tenant",
        "algorithm": "token_bucket",
        "limit_value": None,
        "window_seconds": None,
        "capacity": 40,
        "refill_rate_per_second": 10,
    },
]


async def seed_plans(settings: Settings | None = None) -> list[str]:
    resolved = settings or Settings.from_env()
    database = Database(resolved.database_url)
    try:
        await database.create_schema()
        created: list[str] = []
        async with database.session_factory() as session:
            for plan_data in DEFAULT_PLANS:
                existing = await session.scalar(select(Plan).where(Plan.name == plan_data["name"]))
                if existing is None:
                    session.add(Plan(**plan_data, is_active=True))
                    created.append(plan_data["name"])
            await session.commit()
        return created
    finally:
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(seed_plans(), loop_factory=selector_loop_factory)
