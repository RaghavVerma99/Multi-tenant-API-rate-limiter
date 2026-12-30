"""Regression tests for framework errors using the standard API envelope."""

from __future__ import annotations

import uuid

import httpx
import pytest


@pytest.fixture
def api_app(app_factory, fake_factory, key_repository):
    return app_factory(fake_factory(), key_repository=key_repository)


@pytest.fixture
async def api_client(api_app):
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


@pytest.fixture
def admin_headers(settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.admin_api_key}"}


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("delete", "/admin/v1/keys/not-a-uuid", {}),
        (
            "post",
            f"/admin/v1/tenants/{uuid.uuid4()}/keys",
            {"json": {"unexpected": "field"}},
        ),
        (
            "post",
            f"/admin/v1/tenants/{uuid.uuid4()}/keys",
            {"json": {"name": 123}},
        ),
    ],
)
async def test_validation_errors_use_neutral_envelope(
    api_client, admin_headers, method, path, kwargs
) -> None:
    response = await getattr(api_client, method)(
        path,
        headers=admin_headers,
        **kwargs,
    )

    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": "Request validation failed",
        }
    }
    assert "detail" not in response.text


async def test_malformed_json_uses_neutral_envelope_without_reflecting_body(
    api_client, admin_headers
) -> None:
    raw_body = '{"name":"sensitive-token-value"'

    response = await api_client.post(
        f"/admin/v1/tenants/{uuid.uuid4()}/keys",
        headers={**admin_headers, "Content-Type": "application/json"},
        content=raw_body.encode("utf-8"),
    )

    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": "Request validation failed",
        }
    }
    assert "sensitive-token-value" not in response.text
    assert "detail" not in response.text


async def test_unknown_route_and_wrong_method_use_standard_envelope(api_client) -> None:
    hidden_path = "/does-not-exist/sensitive-token-value"
    missing = await api_client.get(hidden_path)
    wrong_method = await api_client.put("/healthz")

    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "no-store"
    assert missing.json() == {
        "error": {"code": "NOT_FOUND", "message": "Not found"}
    }
    assert "sensitive-token-value" not in missing.text

    assert wrong_method.status_code == 405
    assert wrong_method.headers["cache-control"] == "no-store"
    assert "GET" in {
        method.strip() for method in wrong_method.headers["allow"].split(",")
    }
    assert wrong_method.json() == {
        "error": {"code": "METHOD_NOT_ALLOWED", "message": "Method not allowed"}
    }

    assert "detail" not in missing.text
    assert "detail" not in wrong_method.text


async def test_unexpected_errors_use_neutral_envelope_without_reflection(
    api_app,
) -> None:
    @api_app.get("/_test/boom")
    async def boom() -> None:
        raise RuntimeError("sensitive-token-value postgresql://user:secret@hidden/db")

    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        response = await http_client.get("/_test/boom")

    assert response.status_code == 500
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "error": {
            "code": "INTERNAL_SERVER_ERROR",
            "message": "Internal server error",
        }
    }
    assert "sensitive-token-value" not in response.text
    assert "postgresql://" not in response.text
    assert "detail" not in response.text
