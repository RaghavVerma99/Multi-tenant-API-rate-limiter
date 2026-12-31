from __future__ import annotations

import uuid

import httpx
import pytest


@pytest.fixture
def admin_headers(settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.admin_api_key}"}


@pytest.fixture
def api_app(app_factory, fake_factory, key_repository):
    return app_factory(fake_factory(), key_repository=key_repository)


@pytest.fixture
async def api_client(api_app):
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


async def test_create_tenant_requires_admin_and_returns_201(api_client, key_repository, admin_headers) -> None:
    plan_id = key_repository.seed_plan(name="starter")

    missing_auth = await api_client.post("/admin/v1/tenants", json={"name": "Acme", "plan_id": str(plan_id)})
    assert missing_auth.status_code == 401

    response = await api_client.post(
        "/admin/v1/tenants",
        headers=admin_headers,
        json={"name": "Acme", "plan_id": str(plan_id)},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Acme"
    assert body["plan_id"] == str(plan_id)
    assert body["status"] == "active"
    uuid.UUID(body["id"])


async def test_create_tenant_rejects_unknown_plan(api_client, admin_headers) -> None:
    response = await api_client.post(
        "/admin/v1/tenants",
        headers=admin_headers,
        json={"name": "Acme", "plan_id": str(uuid.uuid4())},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_patch_tenant_updates_plan_and_status(api_client, key_repository, admin_headers) -> None:
    plan_a = key_repository.seed_plan(name="a")
    plan_b = key_repository.seed_plan(name="b")
    tenant_id = key_repository.seed_tenant(name="Tenant", plan_id=plan_a)

    response = await api_client.patch(
        f"/admin/v1/tenants/{tenant_id}",
        headers=admin_headers,
        json={"plan_id": str(plan_b), "status": "suspended"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "id": str(tenant_id),
        "name": "Tenant",
        "plan_id": str(plan_b),
        "status": "suspended",
    }


async def test_patch_tenant_rejects_unknown_tenant_or_plan(api_client, key_repository, admin_headers) -> None:
    plan_id = key_repository.seed_plan()
    tenant_id = key_repository.seed_tenant(plan_id=plan_id)

    missing_tenant = await api_client.patch(
        f"/admin/v1/tenants/{uuid.uuid4()}",
        headers=admin_headers,
        json={"status": "suspended"},
    )
    missing_plan = await api_client.patch(
        f"/admin/v1/tenants/{tenant_id}",
        headers=admin_headers,
        json={"plan_id": str(uuid.uuid4())},
    )

    assert missing_tenant.status_code == 404
    assert missing_plan.status_code == 404
    assert missing_plan.json()["error"]["message"] == "Plan not found"


async def test_tenant_policy_put_get_delete_round_trip(api_client, key_repository, admin_headers) -> None:
    plan_id = key_repository.seed_plan(name="plan")
    tenant_id = key_repository.seed_tenant(plan_id=plan_id)

    put_response = await api_client.put(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
        json={"algorithm": "fixed_window", "limit": 10, "window_seconds": 30},
    )
    assert put_response.status_code == 200
    body = put_response.json()
    assert body["owner_id"] == str(tenant_id)
    assert body["route_id"] is None
    assert body["algorithm"] == "fixed_window"
    assert body["quota"] == {"limit": 10, "window_seconds": 30}

    effective = await api_client.get(
        f"/admin/v1/tenants/{tenant_id}/effective-policy",
        headers=admin_headers,
        params={"route_id": "demo.resource"},
    )
    assert effective.status_code == 200
    eff = effective.json()
    assert eff["source"] == "tenant_override"
    assert eff["scope"] == "tenant"
    assert eff["quota"] == {"limit": 10, "window_seconds": 30}

    delete_response = await api_client.delete(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
    )
    assert delete_response.status_code == 204

    after = await api_client.get(
        f"/admin/v1/tenants/{tenant_id}/effective-policy",
        headers=admin_headers,
        params={"route_id": "demo.resource"},
    )
    assert after.status_code == 200
    assert after.json()["source"] == "plan_default"


async def test_route_specific_overrides_follow_precedence(api_client, key_repository, admin_headers) -> None:
    plan_id = key_repository.seed_plan(name="plan", scope="tenant", algorithm="fixed_window", limit_value=100, window_seconds=60)
    tenant_id = key_repository.seed_tenant(plan_id=plan_id)
    key, _ = key_repository.seed_key(tenant_id)

    # tenant override
    r = await api_client.put(f"/admin/v1/tenants/{tenant_id}/policy", headers=admin_headers, json={"algorithm": "fixed_window", "limit": 50, "window_seconds": 60})
    assert r.status_code == 200
    # route tenant override
    r = await api_client.put(f"/admin/v1/tenants/{tenant_id}/policy", headers=admin_headers, json={"route_id": "demo.resource", "algorithm": "fixed_window", "limit": 40, "window_seconds": 60})
    assert r.status_code == 200
    # key override
    r = await api_client.put(f"/admin/v1/keys/{key.id}/policy", headers=admin_headers, json={"algorithm": "fixed_window", "limit": 30, "window_seconds": 60})
    assert r.status_code == 200
    # route key override
    r = await api_client.put(f"/admin/v1/keys/{key.id}/policy", headers=admin_headers, json={"route_id": "demo.resource", "algorithm": "fixed_window", "limit": 20, "window_seconds": 60})
    assert r.status_code == 200

    effective = await api_client.get(
        f"/admin/v1/tenants/{tenant_id}/effective-policy",
        headers=admin_headers,
        params={"route_id": "demo.resource", "api_key_id": str(key.id)},
    )
    assert effective.status_code == 200
    body = effective.json()
    assert body["source"] == "api_key_route_override"
    assert body["scope"] == "api_key"
    assert body["quota"]["limit"] == 20

    # different route falls back to key override
    other_route = await api_client.get(
        f"/admin/v1/tenants/{tenant_id}/effective-policy",
        headers=admin_headers,
        params={"route_id": "demo.weighted", "api_key_id": str(key.id)},
    )
    assert other_route.json()["source"] == "api_key_override"
    assert other_route.json()["quota"]["limit"] == 30


async def test_effective_policy_rejects_key_from_other_tenant(api_client, key_repository, admin_headers) -> None:
    plan_id = key_repository.seed_plan()
    tenant_a = key_repository.seed_tenant(plan_id=plan_id)
    tenant_b = key_repository.seed_tenant(plan_id=plan_id)
    key_b, _ = key_repository.seed_key(tenant_b)

    response = await api_client.get(
        f"/admin/v1/tenants/{tenant_a}/effective-policy",
        headers=admin_headers,
        params={"route_id": "demo.resource", "api_key_id": str(key_b.id)},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_policy_routes_reject_invalid_payloads(api_client, key_repository, admin_headers) -> None:
    plan_id = key_repository.seed_plan()
    tenant_id = key_repository.seed_tenant(plan_id=plan_id)

    bad_route = await api_client.put(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
        json={"route_id": "nope", "algorithm": "fixed_window", "limit": 1, "window_seconds": 1},
    )
    bad_shape = await api_client.put(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
        json={"algorithm": "token_bucket", "limit": 1, "window_seconds": 1},
    )
    missing = await api_client.put(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
        json={"algorithm": "fixed_window", "limit": 1},
    )

    assert bad_route.status_code == 422
    assert bad_shape.status_code == 422
    assert missing.status_code == 422


async def test_effective_policy_fails_closed_when_plan_missing(api_client, key_repository, admin_headers) -> None:
    # tenant points to no active plan
    plan_id = key_repository.seed_plan(is_active=False)
    tenant_id = key_repository.seed_tenant(plan_id=plan_id)

    response = await api_client.get(
        f"/admin/v1/tenants/{tenant_id}/effective-policy",
        headers=admin_headers,
        params={"route_id": "demo.resource"},
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


async def test_policy_admin_routes_require_auth(api_client, key_repository) -> None:
    plan_id = key_repository.seed_plan()
    tenant_id = key_repository.seed_tenant(plan_id=plan_id)
    response = await api_client.get(
        f"/admin/v1/tenants/{tenant_id}/effective-policy",
        params={"route_id": "demo.resource"},
    )
    assert response.status_code == 401


async def test_list_plans_requires_admin_and_returns_bounded_summary(
    api_client, key_repository, admin_headers
) -> None:
    key_repository.seed_plan(
        name="token-plan",
        scope="api_key",
        algorithm="token_bucket",
        limit_value=None,
        window_seconds=None,
        capacity=10,
        refill_rate_per_second="2.5",
        policy_version=4,
    )
    key_repository.seed_plan(name="fixed-plan")

    unauthorized = await api_client.get("/admin/v1/plans")
    response = await api_client.get("/admin/v1/plans", headers=admin_headers)

    assert unauthorized.status_code == 401
    assert response.status_code == 200
    plans = response.json()
    assert [plan["name"] for plan in plans] == ["fixed-plan", "token-plan"]
    fixed, token = plans
    assert fixed["algorithm"] == "fixed_window"
    assert fixed["quota"] == {"limit": 60, "window_seconds": 60}
    assert token["scope"] == "api_key"
    assert token["version"] == 4
    assert token["quota"] == {"capacity": 10, "refill_rate_per_second": 2.5}
    assert "secret" not in response.text


async def test_policy_update_increments_version_and_updates_diagnostics(
    api_client, key_repository, admin_headers
) -> None:
    plan_id = key_repository.seed_plan()
    tenant_id = key_repository.seed_tenant(plan_id=plan_id)

    first = await api_client.put(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
        json={"algorithm": "fixed_window", "limit": 5, "window_seconds": 60},
    )
    second = await api_client.put(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
        json={"algorithm": "sliding_window_log", "limit": 7, "window_seconds": 30},
    )
    effective = await api_client.get(
        f"/admin/v1/tenants/{tenant_id}/effective-policy",
        headers=admin_headers,
        params={"route_id": "demo.resource"},
    )

    assert first.status_code == 200 and first.json()["version"] == 1
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["version"] == 2
    assert second.json()["algorithm"] == "sliding_window_log"
    assert second.json()["quota"] == {"limit": 7, "window_seconds": 30}
    body = effective.json()
    assert body["version"] == 2
    assert body["source"] == "tenant_override"
    assert body["scope"] == "tenant"
    assert body["algorithm"] == "sliding_window_log"
    assert body["quota"] == {"limit": 7, "window_seconds": 30}


async def test_policy_override_delete_and_recreate_gets_new_policy_identity(
    api_client, key_repository, admin_headers
) -> None:
    plan_id = key_repository.seed_plan(algorithm="sliding_window_log", limit_value=9, window_seconds=60)
    tenant_id = key_repository.seed_tenant(plan_id=plan_id)

    created = await api_client.put(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
        json={"route_id": "usage.read", "algorithm": "fixed_window", "limit": 2, "window_seconds": 30},
    )
    deleted = await api_client.delete(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
        params={"route_id": "usage.read"},
    )
    reverted = await api_client.get(
        f"/admin/v1/tenants/{tenant_id}/effective-policy",
        headers=admin_headers,
        params={"route_id": "usage.read"},
    )
    recreated = await api_client.put(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
        json={"route_id": "usage.read", "algorithm": "fixed_window", "limit": 3, "window_seconds": 30},
    )

    assert created.json()["version"] == 1
    assert deleted.status_code == 204
    assert reverted.json()["source"] == "plan_default"
    assert reverted.json()["algorithm"] == "sliding_window_log"
    assert reverted.json()["quota"] == {"limit": 9, "window_seconds": 60}
    assert recreated.json()["version"] == 1
    assert recreated.json()["id"] != created.json()["id"]


async def test_plan_default_scope_is_preserved_without_overrides(
    api_client, key_repository, admin_headers
) -> None:
    plan_id = key_repository.seed_plan(
        scope="api_key",
        algorithm="token_bucket",
        limit_value=None,
        window_seconds=None,
        capacity=10,
        refill_rate_per_second=2,
    )
    tenant_id = key_repository.seed_tenant(plan_id=plan_id)
    key, _ = key_repository.seed_key(tenant_id)

    response = await api_client.get(
        f"/admin/v1/tenants/{tenant_id}/effective-policy",
        headers=admin_headers,
        params={"route_id": "demo.weighted", "api_key_id": str(key.id)},
    )

    body = response.json()
    assert body["source"] == "plan_default"
    assert body["scope"] == "api_key"
    assert body["algorithm"] == "token_bucket"
    assert body["quota"] == {"capacity": 10, "refill_rate_per_second": 2}


async def test_list_plans_returns_503_when_database_unavailable(
    api_client, key_repository, admin_headers
) -> None:
    key_repository.unavailable = True
    response = await api_client.get("/admin/v1/plans", headers=admin_headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
