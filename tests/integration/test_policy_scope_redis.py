"""Real PostgreSQL/Redis integration tests for M7-M9 behavior."""

from __future__ import annotations

import os
import uuid

import httpx
import pytest
import redis.asyncio as redis
from sqlalchemy import delete

from ratelimit.config import Settings
from ratelimit.db import Database
from ratelimit.dependencies import RuntimeDependencies
from ratelimit.main import create_app
from ratelimit.models import ApiKey, Tenant
from ratelimit.seed import seed_plans

pytestmark = pytest.mark.integration


def _require() -> Settings:
    if os.environ.get("RUN_INTEGRATION") != "1":
        pytest.skip("set RUN_INTEGRATION=1 with local PostgreSQL and Redis running to run")
    return Settings.from_env()


async def _cleanup(database: Database, redis_client: redis.Redis, tenant_ids: list[uuid.UUID]) -> None:
    try:
        async with database.session_factory() as session:
            if tenant_ids:
                await session.execute(delete(ApiKey).where(ApiKey.tenant_id.in_(tenant_ids)))
                await session.execute(delete(Tenant).where(Tenant.id.in_(tenant_ids)))
                await session.commit()
        for tenant_id in tenant_ids:
            pattern = f"rl:{{t:{tenant_id}}}:*"
            keys = [key async for key in redis_client.scan_iter(match=pattern)]
            if keys:
                await redis_client.delete(*keys)
    finally:
        await database.dispose()
        await redis_client.aclose()


async def _plans_by_name(client: httpx.AsyncClient, admin: dict[str, str]) -> dict[str, dict]:
    response = await client.get("/admin/v1/plans", headers=admin)
    assert response.status_code == 200
    return {plan["name"]: plan for plan in response.json()}


async def _create_tenant(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    plan_id: str,
    name: str,
) -> tuple[str, str]:
    created = await client.post(
        "/admin/v1/tenants", headers=admin, json={"name": name, "plan_id": plan_id}
    )
    assert created.status_code == 201
    tenant_id = created.json()["id"]
    issued = await client.post(
        f"/admin/v1/tenants/{tenant_id}/keys", headers=admin, json={"name": "k"}
    )
    assert issued.status_code == 201
    return tenant_id, issued.json()["secret"]


async def _issue_key(client: httpx.AsyncClient, admin: dict[str, str], tenant_id: str) -> dict:
    issued = await client.post(
        f"/admin/v1/tenants/{tenant_id}/keys", headers=admin, json={"name": "k2"}
    )
    assert issued.status_code == 201
    return issued.json()


async def test_tenant_scoped_quota_is_shared_across_keys_and_isolated_between_tenants() -> None:
    settings = _require()
    await seed_plans(settings)
    database = Database(settings.database_url)
    redis_client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    app = create_app(settings)
    tenant_ids: list[uuid.UUID] = []
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                admin = {"Authorization": f"Bearer {settings.admin_api_key}"}
                plans = await _plans_by_name(client, admin)
                assert {"starter", "growth"} <= set(plans)
                starter = plans["starter"]

                tenant_a, key_a1 = await _create_tenant(client, admin, starter["id"], "Tenant A")
                tenant_b, key_b = await _create_tenant(client, admin, starter["id"], "Tenant B")
                tenant_ids.extend([uuid.UUID(tenant_a), uuid.UUID(tenant_b)])
                issued_a2 = await _issue_key(client, admin, tenant_a)
                key_a2 = issued_a2["secret"]

                for tenant_id in (tenant_a, tenant_b):
                    override = await client.put(
                        f"/admin/v1/tenants/{tenant_id}/policy",
                        headers=admin,
                        json={"algorithm": "fixed_window", "limit": 3, "window_seconds": 60},
                    )
                    assert override.status_code == 200

                headers_a1 = {"X-API-Key": key_a1}
                headers_a2 = {"X-API-Key": key_a2}
                headers_b = {"X-API-Key": key_b}

                assert (await client.get("/v1/demo/resource", headers=headers_a1)).status_code == 200
                assert (await client.get("/v1/demo/resource", headers=headers_a2)).status_code == 200
                assert (await client.get("/v1/demo/resource", headers=headers_b)).status_code == 200
                assert (await client.get("/v1/demo/resource", headers=headers_a1)).status_code == 200

                # Tenant A's shared quota is exhausted across both keys.
                assert (await client.get("/v1/demo/resource", headers=headers_a2)).status_code == 429
                assert (await client.get("/v1/demo/resource", headers=headers_a1)).status_code == 429

                # Tenant B has independent state and two remaining units.
                assert (await client.get("/v1/demo/resource", headers=headers_b)).status_code == 200
                assert (await client.get("/v1/demo/resource", headers=headers_b)).status_code == 200
                assert (await client.get("/v1/demo/resource", headers=headers_b)).status_code == 429

                # Usage always reports the authenticated tenant's own identity.
                usage = await client.get("/v1/usage", headers=headers_a1)
                assert usage.status_code == 200
                assert usage.json()["tenant_id"] == tenant_a
                assert usage.json()["tenant_id"] != tenant_b
    finally:
        await _cleanup(database, redis_client, tenant_ids)


async def test_api_key_override_isolates_one_key_while_siblings_share_tenant_quota() -> None:
    settings = _require()
    await seed_plans(settings)
    database = Database(settings.database_url)
    redis_client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    app = create_app(settings)
    tenant_ids: list[uuid.UUID] = []
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                admin = {"Authorization": f"Bearer {settings.admin_api_key}"}
                plans = await _plans_by_name(client, admin)
                tenant_id, key_1 = await _create_tenant(
                    client, admin, plans["starter"]["id"], "Scoped tenant"
                )
                tenant_ids.append(uuid.UUID(tenant_id))
                key_2_issued = await _issue_key(client, admin, tenant_id)
                key_2 = key_2_issued["secret"]
                key_3_issued = await _issue_key(client, admin, tenant_id)
                key_3 = key_3_issued["secret"]

                tenant_policy = await client.put(
                    f"/admin/v1/tenants/{tenant_id}/policy",
                    headers=admin,
                    json={"algorithm": "fixed_window", "limit": 2, "window_seconds": 60},
                )
                assert tenant_policy.status_code == 200
                key_policy = await client.put(
                    f"/admin/v1/keys/{key_2_issued['id']}/policy",
                    headers=admin,
                    json={"algorithm": "fixed_window", "limit": 1, "window_seconds": 60},
                )
                assert key_policy.status_code == 200
                assert key_policy.json()["version"] == 1

                effective_key = await client.get(
                    f"/admin/v1/tenants/{tenant_id}/effective-policy",
                    headers=admin,
                    params={"route_id": "demo.resource", "api_key_id": key_2_issued["id"]},
                )
                assert effective_key.json()["source"] == "api_key_override"
                assert effective_key.json()["scope"] == "api_key"
                effective_other = await client.get(
                    f"/admin/v1/tenants/{tenant_id}/effective-policy",
                    headers=admin,
                    params={"route_id": "demo.resource", "api_key_id": key_3_issued["id"]},
                )
                assert effective_other.json()["source"] == "tenant_override"
                assert effective_other.json()["scope"] == "tenant"

                # Key-scoped override only affects key_2.
                assert (
                    await client.get("/v1/demo/resource", headers={"X-API-Key": key_2})
                ).status_code == 200
                assert (
                    await client.get("/v1/demo/resource", headers={"X-API-Key": key_2})
                ).status_code == 429

                # Tenant-scoped quota is still shared by key_1 and key_3.
                assert (
                    await client.get("/v1/demo/resource", headers={"X-API-Key": key_1})
                ).status_code == 200
                assert (
                    await client.get("/v1/demo/resource", headers={"X-API-Key": key_3})
                ).status_code == 200
                assert (
                    await client.get("/v1/demo/resource", headers={"X-API-Key": key_1})
                ).status_code == 429
                assert (
                    await client.get("/v1/demo/resource", headers={"X-API-Key": key_3})
                ).status_code == 429
    finally:
        await _cleanup(database, redis_client, tenant_ids)


async def test_policy_update_increments_version_and_resets_limiter_state() -> None:
    settings = _require()
    await seed_plans(settings)
    database = Database(settings.database_url)
    redis_client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    app = create_app(settings)
    tenant_ids: list[uuid.UUID] = []
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                admin = {"Authorization": f"Bearer {settings.admin_api_key}"}
                plans = await _plans_by_name(client, admin)
                tenant_id, secret = await _create_tenant(
                    client, admin, plans["starter"]["id"], "Versioned tenant"
                )
                tenant_ids.append(uuid.UUID(tenant_id))
                headers = {"X-API-Key": secret}

                first = await client.put(
                    f"/admin/v1/tenants/{tenant_id}/policy",
                    headers=admin,
                    json={"algorithm": "fixed_window", "limit": 2, "window_seconds": 60},
                )
                assert first.json()["version"] == 1
                assert (await client.get("/v1/demo/resource", headers=headers)).status_code == 200
                assert (await client.get("/v1/demo/resource", headers=headers)).status_code == 200
                assert (await client.get("/v1/demo/resource", headers=headers)).status_code == 429

                updated = await client.put(
                    f"/admin/v1/tenants/{tenant_id}/policy",
                    headers=admin,
                    json={"algorithm": "fixed_window", "limit": 3, "window_seconds": 60},
                )
                assert updated.json()["version"] == 2

                effective = await client.get(
                    f"/admin/v1/tenants/{tenant_id}/effective-policy",
                    headers=admin,
                    params={"route_id": "demo.resource"},
                )
                assert effective.json()["version"] == 2
                assert effective.json()["quota"] == {"limit": 3, "window_seconds": 60}

                # New policy version uses a distinct Redis key and fresh quota.
                assert (await client.get("/v1/demo/resource", headers=headers)).status_code == 200

                usage = await client.get("/v1/usage", headers=headers)
                assert usage.status_code == 200
                body = usage.json()
                assert body["policy_version"] == 2
                assert body["policy_source"] == "tenant_override"
                assert body["algorithm"] == "fixed_window"
                assert body["scope"] == "tenant"
                assert body["limit"] == 3
                assert body["used"] == 1
                assert body["remaining"] == 2

                keys = [key async for key in redis_client.scan_iter(match=f"rl:{{t:{tenant_id}}}:*")]
                assert any(":v:1:" in key for key in keys)
                assert any(":v:2:" in key for key in keys)
    finally:
        await _cleanup(database, redis_client, tenant_ids)


async def test_route_specific_override_does_not_affect_other_routes() -> None:
    settings = _require()
    await seed_plans(settings)
    database = Database(settings.database_url)
    redis_client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    app = create_app(settings)
    tenant_ids: list[uuid.UUID] = []
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                admin = {"Authorization": f"Bearer {settings.admin_api_key}"}
                plans = await _plans_by_name(client, admin)
                tenant_id, secret = await _create_tenant(
                    client, admin, plans["starter"]["id"], "Route tenant"
                )
                tenant_ids.append(uuid.UUID(tenant_id))
                headers = {"X-API-Key": secret}
                route_override = await client.put(
                    f"/admin/v1/tenants/{tenant_id}/policy",
                    headers=admin,
                    json={
                        "route_id": "demo.resource",
                        "algorithm": "fixed_window",
                        "limit": 1,
                        "window_seconds": 60,
                    },
                )
                assert route_override.status_code == 200

                resource_effective = await client.get(
                    f"/admin/v1/tenants/{tenant_id}/effective-policy",
                    headers=admin,
                    params={"route_id": "demo.resource"},
                )
                usage_effective = await client.get(
                    f"/admin/v1/tenants/{tenant_id}/effective-policy",
                    headers=admin,
                    params={"route_id": "usage.read"},
                )
                assert resource_effective.json()["source"] == "tenant_route_override"
                assert usage_effective.json()["source"] == "plan_default"

                assert (await client.get("/v1/demo/resource", headers=headers)).status_code == 200
                assert (await client.get("/v1/demo/resource", headers=headers)).status_code == 429

                # usage.read still uses the starter plan default limit of 60.
                usage = await client.get("/v1/usage", headers=headers)
                assert usage.status_code == 200
                body = usage.json()
                assert body["policy_source"] == "plan_default"
                assert body["limit"] == 60
                assert body["used"] == 1
    finally:
        await _cleanup(database, redis_client, tenant_ids)


async def test_seeded_growth_plan_token_bucket_and_key_scoped_usage_state() -> None:
    settings = _require()
    await seed_plans(settings)
    database = Database(settings.database_url)
    redis_client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    app = create_app(settings)
    tenant_ids: list[uuid.UUID] = []
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                admin = {"Authorization": f"Bearer {settings.admin_api_key}"}
                plans = await _plans_by_name(client, admin)
                growth = plans["growth"]
                assert growth["algorithm"] == "token_bucket"
                assert growth["scope"] == "tenant"
                assert growth["quota"] == {"capacity": 40, "refill_rate_per_second": 10}

                tenant_id, secret = await _create_tenant(
                    client, admin, plans["growth"]["id"], "Growth tenant"
                )
                tenant_ids.append(uuid.UUID(tenant_id))
                headers = {"X-API-Key": secret}

                effective = await client.get(
                    f"/admin/v1/tenants/{tenant_id}/effective-policy",
                    headers=admin,
                    params={"route_id": "demo.weighted"},
                )
                assert effective.json()["source"] == "plan_default"
                assert effective.json()["algorithm"] == "token_bucket"

                weighted = await client.post(
                    "/v1/demo/weighted", headers=headers, json={"estimated_tokens": 2}
                )
                assert weighted.status_code == 200

                usage = await client.get("/v1/usage", headers=headers)
                assert usage.status_code == 200
                body = usage.json()
                assert body["algorithm"] == "token_bucket"
                assert body["scope"] == "tenant"
                assert body["capacity"] == 40
                assert body["available_tokens"] == 39
                assert body["refill_rate_per_second"] == 10

                # A key-scoped token-bucket override on usage.read isolates that key.
                issued = await _issue_key(client, admin, tenant_id)
                key_override = await client.put(
                    f"/admin/v1/keys/{issued['id']}/policy",
                    headers=admin,
                    json={
                        "route_id": "usage.read",
                        "algorithm": "token_bucket",
                        "capacity": 5,
                        "refill_rate_per_second": "0.5",
                    },
                )
                assert key_override.status_code == 200
                key_usage = await client.get(
                    "/v1/usage", headers={"X-API-Key": issued["secret"]}
                )
                assert key_usage.status_code == 200
                key_body = key_usage.json()
                assert key_body["scope"] == "api_key"
                assert key_body["policy_source"] == "api_key_route_override"
                assert key_body["capacity"] == 5
                assert key_body["available_tokens"] == 4
                assert key_body["refill_rate_per_second"] == 0.5
    finally:
        await _cleanup(database, redis_client, tenant_ids)


class _ToggleRedis:
    """Delegate to real Redis unless a fault is injected."""

    def __init__(self, client: redis.Redis) -> None:
        self._client = client
        self.fail = False
        self.exc_type: type[BaseException] = ConnectionError

    async def eval(self, *args, **kwargs):
        if self.fail:
            raise self.exc_type("injected redis failure")
        return await self._client.eval(*args, **kwargs)

    async def aclose(self) -> None:
        await self._client.aclose()


class _ToggleDependencies:
    def __init__(self, settings: Settings, redis_client: redis.Redis) -> None:
        self._runtime = RuntimeDependencies(settings)
        self._toggle = _ToggleRedis(redis_client)

    @property
    def redis_client(self) -> _ToggleRedis:
        return self._toggle

    async def check_postgres(self) -> bool:
        return await self._runtime.check_postgres()

    async def check_redis(self) -> bool:
        return await self._runtime.check_redis()

    async def aclose(self) -> None:
        try:
            await self._runtime.aclose()
        finally:
            await self._toggle.aclose()


async def test_redis_failure_returns_503_emits_metrics_and_recovers() -> None:
    settings = _require()
    await seed_plans(settings)
    database = Database(settings.database_url)
    real_redis = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    dependencies = _ToggleDependencies(settings, real_redis)
    app = create_app(settings, dependencies=dependencies, key_repository=None)
    tenant_ids: list[uuid.UUID] = []
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                admin = {"Authorization": f"Bearer {settings.admin_api_key}"}
                plans = await _plans_by_name(client, admin)
                tenant_id, secret = await _create_tenant(
                    client, admin, plans["starter"]["id"], "Failure tenant"
                )
                tenant_ids.append(uuid.UUID(tenant_id))
                headers = {"X-API-Key": secret}
                override = await client.put(
                    f"/admin/v1/tenants/{tenant_id}/policy",
                    headers=admin,
                    json={"algorithm": "fixed_window", "limit": 2, "window_seconds": 60},
                )
                assert override.status_code == 200

                dependencies.redis_client.fail = True
                dependencies.redis_client.exc_type = TimeoutError
                failed = await client.get("/v1/demo/resource", headers=headers)
                assert failed.status_code == 503
                assert failed.json()["error"]["message"] == "Redis unavailable"

                dependencies.redis_client.fail = False
                allowed_1 = await client.get("/v1/demo/resource", headers=headers)
                allowed_2 = await client.get("/v1/demo/resource", headers=headers)
                denied = await client.get("/v1/demo/resource", headers=headers)
                assert allowed_1.status_code == 200
                assert allowed_2.status_code == 200
                assert denied.status_code == 429

                metrics = await client.get("/metrics", headers=admin)
                assert metrics.status_code == 200
                assert 'rate_limit_redis_errors_total{operation="eval"} 1.0' in metrics.text
                assert (
                    'rate_limit_decisions_total{algorithm="fixed_window",outcome="error"} 1.0'
                    in metrics.text
                )
                assert (
                    'rate_limit_decisions_total{algorithm="fixed_window",outcome="allowed"} 2.0'
                    in metrics.text
                )
                assert (
                    'rate_limit_decisions_total{algorithm="fixed_window",outcome="denied"} 1.0'
                    in metrics.text
                )
                assert secret not in metrics.text
                assert tenant_id not in metrics.text
    finally:
        await _cleanup(database, real_redis, tenant_ids)


async def test_unreachable_redis_fails_closed_on_all_protected_routes() -> None:
    base_settings = _require()
    await seed_plans(base_settings)
    broken_settings = Settings.from_env(
        {
            "APP_ENV": "test",
            "DATABASE_URL": base_settings.database_url,
            "REDIS_URL": "redis://127.0.0.1:1/0",
            "ADMIN_API_KEY": base_settings.admin_api_key,
        }
    )
    database = Database(base_settings.database_url)
    redis_client = redis.Redis.from_url(base_settings.redis_url, decode_responses=True)
    app = create_app(broken_settings)
    tenant_ids: list[uuid.UUID] = []
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                admin = {"Authorization": f"Bearer {base_settings.admin_api_key}"}
                plans = await _plans_by_name(client, admin)
                tenant_id, secret = await _create_tenant(
                    client, admin, plans["starter"]["id"], "Broken redis tenant"
                )
                tenant_ids.append(uuid.UUID(tenant_id))
                headers = {"X-API-Key": secret}
                override = await client.put(
                    f"/admin/v1/tenants/{tenant_id}/policy",
                    headers=admin,
                    json={"algorithm": "token_bucket", "capacity": 5, "refill_rate_per_second": 1},
                )
                assert override.status_code == 200

                resource = await client.get("/v1/demo/resource", headers=headers)
                usage = await client.get("/v1/usage", headers=headers)
                weighted = await client.post(
                    "/v1/demo/weighted", headers=headers, json={"estimated_tokens": 1}
                )
                for response in (resource, usage, weighted):
                    assert response.status_code == 503
                    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"

                ready = await client.get("/readyz")
                assert ready.status_code == 503
                assert ready.json()["dependencies"] == {
                    "postgres": "ready",
                    "redis": "unavailable",
                }
    finally:
        await _cleanup(database, redis_client, tenant_ids)
