"""Optional live dependency check for /readyz."""

from __future__ import annotations

import os

import httpx
import pytest
from ratelimit.config import Settings
from ratelimit.main import create_app

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_readyz_against_live_dependencies() -> None:
    if os.environ.get("RUN_INTEGRATION") != "1":
        pytest.skip(
            "set RUN_INTEGRATION=1 with local PostgreSQL and Redis running to run"
        )

    settings = Settings.from_env()
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http_client:
            response = await http_client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "dependencies": {"postgres": "ready", "redis": "ready"},
    }
