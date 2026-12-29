"""Tenant API-key authentication dependency tests."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import Depends
from ratelimit.api_keys import digest_api_key
from ratelimit.auth import AuthenticatedKey, get_authenticated_key


@pytest.fixture
def auth_app(app_factory, fake_factory, key_repository):
    app = app_factory(fake_factory(), key_repository=key_repository)

    @app.get("/_test/whoami")
    async def whoami(
        identity: AuthenticatedKey = Depends(get_authenticated_key),
    ) -> dict[str, str]:
        return {"tenant_id": str(identity.tenant_id), "key_id": str(identity.key_id)}

    return app


@pytest.fixture
async def api_client(auth_app):
    transport = httpx.ASGITransport(app=auth_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


@pytest.fixture
def admin_headers(settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.admin_api_key}"}


@pytest.fixture
def tenant_id_factory(key_repository):
    def _make(name: str = "Test tenant") -> uuid.UUID:
        return key_repository.seed_tenant(name)

    return _make


async def _issue_key(
    api_client: httpx.AsyncClient,
    admin_headers: dict[str, str],
    tenant_id: uuid.UUID,
    *,
    name: str = "test key",
) -> dict:
    response = await api_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=admin_headers,
        json={"name": name},
    )
    assert response.status_code == 201
    return response.json()


async def test_valid_key_returns_tenant_and_key_identity(
    api_client, key_repository, tenant_id_factory, admin_headers
) -> None:
    tenant_id = tenant_id_factory()
    issued = await _issue_key(api_client, admin_headers, tenant_id)

    response = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued["secret"]},
    )

    assert response.status_code == 200
    assert response.json() == {
        "tenant_id": str(tenant_id),
        "key_id": issued["id"],
    }
    assert key_repository.auth_lookups == 1


async def test_missing_or_malformed_key_returns_401_without_db_lookup(
    api_client, key_repository
) -> None:
    no_header = await api_client.get("/_test/whoami")
    malformed = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": "not-a-valid-api-key"},
    )
    whitespace = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": " rl_live_aaaaaaaa.bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb "},
    )

    for response in (no_header, malformed, whitespace):
        assert response.status_code == 401
        assert response.json() == {
            "error": {
                "code": "UNAUTHORIZED",
                "message": "Invalid or missing credential",
            }
        }
    assert key_repository.auth_lookups == 0


async def test_unknown_prefix_returns_401_after_db_lookup(
    api_client, key_repository
) -> None:
    response = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": f"rl_live_deadbeef.{'a' * 43}"},
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"
    assert key_repository.auth_lookups == 1


async def test_wrong_secret_for_valid_prefix_returns_401(
    api_client, key_repository, tenant_id_factory, admin_headers
) -> None:
    tenant_id = tenant_id_factory()
    issued = await _issue_key(api_client, admin_headers, tenant_id)
    wrong_secret = f"{issued['prefix']}.{'b' * 43}"

    response = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": wrong_secret},
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"
    assert wrong_secret not in response.text
    assert digest_api_key(wrong_secret).hex() not in response.text
    assert key_repository.auth_lookups == 1


async def test_expired_key_returns_401(
    api_client, key_repository, tenant_id_factory, admin_headers
) -> None:
    tenant_id = tenant_id_factory()
    issued = await _issue_key(api_client, admin_headers, tenant_id)
    key_repository.set_key_expiry(
        uuid.UUID(issued["id"]),
        datetime.now(timezone.utc) - timedelta(seconds=1),
    )

    response = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued["secret"]},
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"
    assert key_repository.auth_lookups == 1


async def test_key_with_future_expiry_is_valid(
    api_client, key_repository, tenant_id_factory, admin_headers
) -> None:
    tenant_id = tenant_id_factory()
    issued = await _issue_key(api_client, admin_headers, tenant_id)
    key_repository.set_key_expiry(
        uuid.UUID(issued["id"]),
        datetime.now(timezone.utc) + timedelta(minutes=5),
    )

    response = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued["secret"]},
    )

    assert response.status_code == 200
    assert response.json()["key_id"] == issued["id"]


async def test_revoked_key_returns_401_on_next_request_after_commit(
    api_client, key_repository, tenant_id_factory, admin_headers
) -> None:
    tenant_id = tenant_id_factory()
    issued = await _issue_key(api_client, admin_headers, tenant_id)
    before = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued["secret"]},
    )
    assert before.status_code == 200
    assert key_repository.revoke_commits == 0

    delete_response = await api_client.delete(
        f"/admin/v1/keys/{issued['id']}",
        headers=admin_headers,
    )
    after = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued["secret"]},
    )

    assert delete_response.status_code == 204
    assert key_repository.revoke_commits == 1
    assert key_repository.keys[uuid.UUID(issued["id"])].status == "revoked"
    assert after.status_code == 401
    assert after.json()["error"]["code"] == "UNAUTHORIZED"
    assert after.json()["error"]["message"] == "Invalid or missing credential"
    assert issued["secret"] not in after.text


async def test_suspended_tenant_returns_403_for_valid_key(
    api_client, key_repository, tenant_id_factory, admin_headers
) -> None:
    tenant_id = tenant_id_factory()
    issued = await _issue_key(api_client, admin_headers, tenant_id)

    key_repository.set_tenant_status(tenant_id, "suspended")
    suspended = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued["secret"]},
    )
    key_repository.set_tenant_status(tenant_id, "active")
    reactivated = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued["secret"]},
    )

    assert suspended.status_code == 403
    assert suspended.json() == {
        "error": {"code": "TENANT_SUSPENDED", "message": "Tenant is suspended"}
    }
    assert reactivated.status_code == 200
    assert reactivated.json()["tenant_id"] == str(tenant_id)


async def test_revoked_or_unknown_key_on_suspended_tenant_returns_401(
    api_client, key_repository, tenant_id_factory
) -> None:
    tenant_id = tenant_id_factory()
    revoked_key, revoked_generated = key_repository.seed_key(tenant_id, status="revoked")
    key_repository.set_tenant_status(tenant_id, "suspended")

    revoked_response = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": revoked_generated.full_key},
    )
    unknown_response = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": f"rl_live_ffffffff.{'c' * 43}"},
    )

    assert revoked_key.status == "revoked"
    assert revoked_response.status_code == 401
    assert unknown_response.status_code == 401


async def test_key_status_is_checked_in_postgresql_on_every_request(
    api_client, key_repository, tenant_id_factory, admin_headers
) -> None:
    tenant_id = tenant_id_factory()
    issued = await _issue_key(api_client, admin_headers, tenant_id)
    headers = {"X-API-Key": issued["secret"]}

    first = await api_client.get("/_test/whoami", headers=headers)
    second = await api_client.get("/_test/whoami", headers=headers)
    key_repository.set_key_status(uuid.UUID(issued["id"]), "revoked")
    third = await api_client.get("/_test/whoami", headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 401
    assert key_repository.auth_lookups == 3
    assert key_repository.revoke_commits == 0


async def test_cross_tenant_keys_resolve_only_their_own_tenant(
    api_client, key_repository, tenant_id_factory, admin_headers
) -> None:
    tenant_a = tenant_id_factory("Tenant A")
    tenant_b = tenant_id_factory("Tenant B")
    issued_a = await _issue_key(api_client, admin_headers, tenant_a, name="shared name")
    issued_b = await _issue_key(api_client, admin_headers, tenant_b, name="shared name")

    response_a = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued_a["secret"]},
    )
    response_b = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued_b["secret"]},
    )
    injected = await api_client.get(
        f"/_test/whoami?tenant_id={tenant_b}",
        headers={
            "X-API-Key": issued_a["secret"],
            "X-Tenant-Id": str(tenant_b),
        },
    )

    assert response_a.json() == {"tenant_id": str(tenant_a), "key_id": issued_a["id"]}
    assert response_b.json() == {"tenant_id": str(tenant_b), "key_id": issued_b["id"]}
    assert injected.json() == {"tenant_id": str(tenant_a), "key_id": issued_a["id"]}
    assert key_repository.keys[uuid.UUID(issued_a["id"])].tenant_id == tenant_a
    assert key_repository.keys[uuid.UUID(issued_b["id"])].tenant_id == tenant_b


async def test_revoking_one_tenant_key_does_not_affect_another_tenant(
    api_client, key_repository, tenant_id_factory, admin_headers
) -> None:
    tenant_a = tenant_id_factory("Tenant A")
    tenant_b = tenant_id_factory("Tenant B")
    issued_a = await _issue_key(api_client, admin_headers, tenant_a)
    issued_b = await _issue_key(api_client, admin_headers, tenant_b)

    delete_b = await api_client.delete(
        f"/admin/v1/keys/{issued_b['id']}",
        headers=admin_headers,
    )
    response_a = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued_a["secret"]},
    )
    response_b = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued_b["secret"]},
    )

    assert delete_b.status_code == 204
    assert response_a.status_code == 200
    assert response_a.json()["tenant_id"] == str(tenant_a)
    assert response_b.status_code == 401
    assert key_repository.keys[uuid.UUID(issued_a["id"])].status == "active"
    assert key_repository.keys[uuid.UUID(issued_b["id"])].status == "revoked"


async def test_authentication_returns_503_when_database_unavailable(
    api_client, key_repository, tenant_id_factory, admin_headers
) -> None:
    tenant_id = tenant_id_factory()
    issued = await _issue_key(api_client, admin_headers, tenant_id)
    key_repository.unavailable = True

    response = await api_client.get(
        "/_test/whoami",
        headers={"X-API-Key": issued["secret"]},
    )

    assert response.status_code == 503
    assert response.json() == {
        "error": {"code": "SERVICE_UNAVAILABLE", "message": "Database unavailable"}
    }
    assert issued["secret"] not in response.text
    assert "postgresql" not in response.text


async def test_authentication_never_logs_key_digest_or_admin_credential(
    api_client, tenant_id_factory, admin_headers, settings, caplog
) -> None:
    tenant_id = tenant_id_factory()
    with caplog.at_level(logging.DEBUG):
        issued = await _issue_key(api_client, admin_headers, tenant_id)
        valid = await api_client.get(
            "/_test/whoami",
            headers={"X-API-Key": issued["secret"]},
        )
        wrong = await api_client.get(
            "/_test/whoami",
            headers={"X-API-Key": f"{issued['prefix']}.{'d' * 43}"},
        )

    assert valid.status_code == 200
    assert wrong.status_code == 401
    assert issued["secret"] not in caplog.text
    assert digest_api_key(issued["secret"]).hex() not in caplog.text
    assert settings.admin_api_key not in caplog.text
