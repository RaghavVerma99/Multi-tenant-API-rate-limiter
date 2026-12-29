"""Health and readiness endpoint tests."""

from __future__ import annotations

import httpx
import pytest
from ratelimit.main import create_app


async def test_healthz_reports_liveness_without_touching_dependencies(client) -> None:
    http_client, dependencies = client

    response = await http_client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert dependencies.calls == {"postgres": 0, "redis": 0}


async def test_readyz_returns_200_when_both_dependencies_are_ready(client) -> None:
    http_client, dependencies = client

    response = await http_client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "dependencies": {"postgres": "ready", "redis": "ready"},
    }
    assert dependencies.calls == {"postgres": 1, "redis": 1}


@pytest.mark.parametrize(
    ("postgres", "redis", "expected"),
    [
        (
            False,
            True,
            {
                "status": "not_ready",
                "dependencies": {"postgres": "unavailable", "redis": "ready"},
            },
        ),
        (
            True,
            False,
            {
                "status": "not_ready",
                "dependencies": {"postgres": "ready", "redis": "unavailable"},
            },
        ),
        (
            False,
            False,
            {
                "status": "not_ready",
                "dependencies": {"postgres": "unavailable", "redis": "unavailable"},
            },
        ),
    ],
)
async def test_readyz_returns_503_when_a_dependency_is_unavailable(
    app_factory, fake_factory, postgres: bool, redis: bool, expected: dict
) -> None:
    dependencies = fake_factory(postgres=postgres, redis=redis)
    app = app_factory(dependencies)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        response = await http_client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == expected
    assert dependencies.calls == {"postgres": 1, "redis": 1}


async def test_readyz_sanitizes_probe_exceptions(
    app_factory, fake_factory
) -> None:
    dependencies = fake_factory(raise_postgres=True)
    app = app_factory(dependencies)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        response = await http_client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "dependencies": {"postgres": "unavailable", "redis": "ready"},
    }
    assert "leaked" not in response.text
    assert "postgresql://" not in response.text
    assert "redis://" not in response.text


async def test_openapi_lists_m1_health_routes(client) -> None:
    http_client, _ = client

    response = await http_client.get("/openapi.json")

    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/healthz" in paths
    assert "/readyz" in paths
    assert "503" in paths["/readyz"]["get"]["responses"]


async def test_lifespan_closes_injected_dependencies(app_factory, fake_factory) -> None:
    dependencies = fake_factory()
    app = app_factory(dependencies)

    async with app.router.lifespan_context(app):
        assert dependencies.closed is False

    assert dependencies.closed is True
