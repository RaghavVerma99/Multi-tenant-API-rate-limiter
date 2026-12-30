"""Admin API-key issuance and revocation endpoint tests."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from ratelimit.api_keys import digest_api_key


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


@pytest.fixture
def tenant_id(key_repository) -> uuid.UUID:
    return key_repository.seed_tenant("Alpha tenant")


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-admin-credential"},
        {"Authorization": "Basic dW5pdC10ZXN0"},
        {"Authorization": "Bearer"},
    ],
)
async def test_issue_key_requires_valid_admin_credential(
    api_client, key_repository, tenant_id, headers
) -> None:
    response = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json() == {
        "error": {
            "code": "UNAUTHORIZED",
            "message": "Invalid or missing credential",
        }
    }
    assert key_repository.keys == {}
    assert key_repository.create_commits == 0


async def test_issue_key_returns_secret_once_and_stores_only_prefix_and_digest(
    api_client, key_repository, tenant_id, admin_headers
) -> None:
    response = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=admin_headers,
        json={"name": "CI key"},
    )

    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"id", "prefix", "secret", "status"}
    assert body["status"] == "active"
    assert body["secret"].startswith(f"{body['prefix']}.")

    stored = key_repository.keys[uuid.UUID(body["id"])]
    assert stored.tenant_id == tenant_id
    assert stored.name == "CI key"
    assert stored.status == "active"
    assert stored.key_prefix == body["prefix"]
    assert stored.key_digest == digest_api_key(body["secret"])
    assert body["secret"].encode("utf-8") not in stored.key_digest
    assert body["secret"] not in repr(stored)
    assert key_repository.create_commits == 1


async def test_issue_key_without_body_uses_default_name(
    api_client, key_repository, tenant_id, admin_headers
) -> None:
    response = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=admin_headers,
    )

    assert response.status_code == 201
    stored = key_repository.keys[uuid.UUID(response.json()["id"])]
    assert stored.name == "default"


async def test_issue_two_keys_returns_distinct_one_time_secrets(
    api_client, tenant_id, admin_headers
) -> None:
    first = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=admin_headers,
        json={"name": "same name"},
    )
    second = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=admin_headers,
        json={"name": "same name"},
    )

    assert first.status_code == 201
    assert second.status_code == 201
    first_body = first.json()
    second_body = second.json()
    assert first_body["id"] != second_body["id"]
    assert first_body["prefix"] != second_body["prefix"]
    assert first_body["secret"] != second_body["secret"]
    assert set(first_body) == set(second_body) == {"id", "prefix", "secret", "status"}


async def test_issue_key_unknown_tenant_returns_404(
    api_client, key_repository, admin_headers
) -> None:
    response = await api_client.post(
        f"/admin/v1/tenants/{uuid.uuid4()}/keys",
        headers=admin_headers,
    )

    assert response.status_code == 404
    assert response.json() == {
        "error": {"code": "NOT_FOUND", "message": "Tenant not found"}
    }
    assert key_repository.keys == {}
    assert key_repository.create_commits == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "   "},
        {"name": "x" * 101},
        {"expires_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()},
        {"expires_at": "2030-01-01T00:00:00"},
        {"expires_at": 1893456000},
        {"expires_at": 1893456000.0},
        {"unexpected": "field"},
    ],
)
async def test_issue_key_rejects_invalid_payloads_without_creating_key(
    api_client, key_repository, tenant_id, admin_headers, payload
) -> None:
    response = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=admin_headers,
        json=payload,
    )

    assert response.status_code == 422
    assert key_repository.keys == {}
    assert key_repository.create_commits == 0


async def test_issue_key_accepts_future_expiry(
    api_client, key_repository, tenant_id, admin_headers
) -> None:
    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    response = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=admin_headers,
        json={"expires_at": expires_at.isoformat()},
    )

    assert response.status_code == 201
    stored = key_repository.keys[uuid.UUID(response.json()["id"])]
    assert stored.expires_at == expires_at


async def test_revoke_key_commits_before_204(
    api_client, key_repository, tenant_id, admin_headers
) -> None:
    stored, _ = key_repository.seed_key(tenant_id, name="revoke me")

    response = await api_client.delete(
        f"/admin/v1/keys/{stored.id}",
        headers=admin_headers,
    )

    assert response.status_code == 204
    assert response.content == b""
    assert key_repository.keys[stored.id].status == "revoked"
    assert key_repository.revoke_commits == 1


async def test_revoke_already_revoked_key_is_idempotent_204(
    api_client, key_repository, tenant_id, admin_headers
) -> None:
    stored, _ = key_repository.seed_key(tenant_id, status="revoked")

    response = await api_client.delete(
        f"/admin/v1/keys/{stored.id}",
        headers=admin_headers,
    )

    assert response.status_code == 204
    assert key_repository.keys[stored.id].status == "revoked"


async def test_revoke_unknown_key_returns_404(
    api_client, key_repository, admin_headers
) -> None:
    response = await api_client.delete(
        f"/admin/v1/keys/{uuid.uuid4()}",
        headers=admin_headers,
    )

    assert response.status_code == 404
    assert response.json() == {
        "error": {"code": "NOT_FOUND", "message": "Key not found"}
    }
    assert key_repository.revoke_commits == 0


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/admin/v1/tenants/{tenant_id}/keys"),
        ("delete", "/admin/v1/keys/{key_id}"),
    ],
)
async def test_admin_key_routes_require_admin_credential(
    api_client, key_repository, tenant_id, method, path
) -> None:
    key, _ = key_repository.seed_key(tenant_id)
    resolved = path.format(tenant_id=tenant_id, key_id=key.id)

    response = await getattr(api_client, method)(resolved)

    assert response.status_code == 401
    assert key_repository.keys[key.id].status == "active"


async def test_admin_key_routes_return_503_when_database_unavailable(
    api_client, key_repository, tenant_id, admin_headers
) -> None:
    key, _ = key_repository.seed_key(tenant_id)
    key_repository.unavailable = True

    issue_response = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=admin_headers,
    )
    revoke_response = await api_client.delete(
        f"/admin/v1/keys/{key.id}",
        headers=admin_headers,
    )

    for response in (issue_response, revoke_response):
        assert response.status_code == 503
        assert response.json() == {
            "error": {
                "code": "SERVICE_UNAVAILABLE",
                "message": "Database unavailable",
            }
        }
        assert "postgresql" not in response.text
        assert "redis" not in response.text


async def test_admin_key_operations_never_log_secret_digest_or_admin_credential(
    api_client, key_repository, tenant_id, admin_headers, settings, caplog
) -> None:
    with caplog.at_level(logging.DEBUG):
        issue_response = await api_client.post(
            f"/admin/v1/tenants/{tenant_id}/keys",
            headers=admin_headers,
            json={"name": "log check"},
        )
        body = issue_response.json()
        await api_client.delete(
            f"/admin/v1/keys/{body['id']}",
            headers=admin_headers,
        )

    secret = body["secret"]
    digest_hex = digest_api_key(secret).hex()
    assert secret not in caplog.text
    assert digest_hex not in caplog.text
    assert settings.admin_api_key not in caplog.text
    assert secret not in issue_response.text.replace(secret, "", 1)


async def test_issue_key_rejects_oversized_body_without_creating_key(
    api_client, key_repository, tenant_id, admin_headers
) -> None:
    oversized_body = b'{"name":"ok"}' + b" " * 20_000

    response = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers={**admin_headers, "Content-Type": "application/json"},
        content=oversized_body,
    )

    assert response.status_code == 413
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "error": {
            "code": "PAYLOAD_TOO_LARGE",
            "message": "Request body too large",
        }
    }
    assert key_repository.keys == {}
    assert key_repository.create_commits == 0


async def test_issue_key_rejects_streamed_oversized_body_without_content_length(
    api_client, key_repository, tenant_id, admin_headers
) -> None:
    async def oversized_chunks():
        yield b'{"name":"ok"}'
        for _ in range(5):
            yield b" " * 5000

    response = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers={**admin_headers, "Content-Type": "application/json"},
        content=oversized_chunks(),
    )

    assert response.status_code == 413
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "error": {
            "code": "PAYLOAD_TOO_LARGE",
            "message": "Request body too large",
        }
    }
    assert key_repository.keys == {}
    assert key_repository.create_commits == 0


async def test_openapi_lists_key_admin_routes_and_bearer_scheme(api_client) -> None:
    response = await api_client.get("/openapi.json")

    assert response.status_code == 200
    schema = response.json()
    paths = schema["paths"]
    issue = paths["/admin/v1/tenants/{tenant_id}/keys"]["post"]
    revoke = paths["/admin/v1/keys/{key_id}"]["delete"]
    assert issue["responses"]["201"]
    assert "401" in issue["responses"]
    assert "404" in issue["responses"]
    assert "503" in issue["responses"]
    assert revoke["responses"]["204"]
    assert "401" in revoke["responses"]
    assert "404" in revoke["responses"]
    assert "AdminBearer" in schema["components"]["securitySchemes"]


async def test_openapi_references_error_envelope_for_admin_error_responses(
    api_client,
) -> None:
    response = await api_client.get("/openapi.json")

    assert response.status_code == 200
    schema = response.json()
    paths = schema["paths"]

    for operation in (
        paths["/admin/v1/tenants/{tenant_id}/keys"]["post"],
        paths["/admin/v1/keys/{key_id}"]["delete"],
    ):
        for status_code in ("401", "404", "413", "422", "503"):
            content = operation["responses"][status_code]["content"]
            assert content["application/json"]["schema"] == {
                "$ref": "#/components/schemas/ErrorEnvelope"
            }

    assert "ErrorEnvelope" in schema["components"]["schemas"]
    assert "ErrorDetail" in schema["components"]["schemas"]
