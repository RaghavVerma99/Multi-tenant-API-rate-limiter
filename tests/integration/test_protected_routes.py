"""Integration tests for protected routes against real PostgreSQL and Redis."""

from __future__ import annotations

import os
import uuid

import httpx
import pytest
import redis.asyncio as redis
from sqlalchemy import delete, select

from ratelimit.config import Settings
from ratelimit.db import Database
from ratelimit.main import create_app
from ratelimit.models import ApiKey, Plan, Tenant
from ratelimit.seed import seed_plans

pytestmark = pytest.mark.integration


def _require() -> Settings:
    if os.environ.get("RUN_INTEGRATION") != "1":
        pytest.skip("set RUN_INTEGRATION=1 with local PostgreSQL and Redis running to run")
    return Settings.from_env()


@pytest.mark.asyncio
async def test_demo_resource_returns_429_and_usage_reports_state() -> None:
    settings = _require()
    await seed_plans(settings)
    database = Database(settings.database_url)
    tenant_id = uuid.uuid4()
    app = create_app(settings)
    redis_client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        async with database.session_factory() as session:
            plan = (await session.execute(select(Plan).where(Plan.name == 'starter'))).scalar_one()
            session.add(Tenant(id=tenant_id, name='T1', status='active', plan_id=plan.id))
            await session.commit()

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as client:
                admin = {'Authorization': f'Bearer {settings.admin_api_key}'}
                # create a very small fixed-window tenant override
                r = await client.put(f'/admin/v1/tenants/{tenant_id}/policy', headers=admin, json={'algorithm':'fixed_window','limit':2,'window_seconds':60})
                assert r.status_code == 200
                issued = await client.post(f'/admin/v1/tenants/{tenant_id}/keys', headers=admin, json={'name':'k'})
                assert issued.status_code == 201
                key = issued.json()['secret']
                headers = {'X-API-Key': key}

                r1 = await client.get('/v1/demo/resource', headers=headers)
                r2 = await client.get('/v1/demo/resource', headers=headers)
                r3 = await client.get('/v1/demo/resource', headers=headers)
                assert r1.status_code == 200
                assert r2.status_code == 200
                assert r3.status_code == 429
                assert r3.headers['cache-control'] == 'no-store'
                assert 'retry-after' in r3.headers
                body = r3.json()
                assert body['error']['code'] == 'RATE_LIMITED'
                assert body['error']['details']['algorithm'] == 'fixed_window'
                assert body['error']['details']['retry_after_seconds'] >= 1
                assert 'tenant_id' not in str(body)

                # usage on a different tenant/key? no, same tenant - usage is also limited by same policy? usage route is usage.read so route override doesn't apply.
                # use a separate tenant for usage test to avoid interference
    finally:
        # cleanup tenant and keys
        async with database.session_factory() as session:
            await session.execute(delete(ApiKey).where(ApiKey.tenant_id == tenant_id))
            await session.execute(delete(Tenant).where(Tenant.id == tenant_id))
            await session.commit()
        await database.dispose()
        await redis_client.aclose()


@pytest.mark.asyncio
async def test_weighted_route_requires_token_bucket_and_rejects_over_capacity() -> None:
    settings = _require()
    await seed_plans(settings)
    database = Database(settings.database_url)
    tenant_id = uuid.uuid4()
    app = create_app(settings)
    try:
        async with database.session_factory() as session:
            plan = (await session.execute(select(Plan).where(Plan.name == 'starter'))).scalar_one()  # fixed_window
            session.add(Tenant(id=tenant_id, name='T2', status='active', plan_id=plan.id))
            await session.commit()
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as client:
                admin = {'Authorization': f'Bearer {settings.admin_api_key}'}
                issued = await client.post(f'/admin/v1/tenants/{tenant_id}/keys', headers=admin, json={'name':'k'})
                headers = {'X-API-Key': issued.json()['secret']}

                # starter plan is fixed_window => weighted should return 409
                r = await client.post('/v1/demo/weighted', headers=headers, json={'estimated_tokens': 1})
                assert r.status_code == 409
                assert r.json()['error']['code'] == 'POLICY_UNSUPPORTED'

                # set token bucket with small capacity
                await client.put(f'/admin/v1/tenants/{tenant_id}/policy', headers=admin, json={'route_id':'demo.weighted','algorithm':'token_bucket','capacity':5,'refill_rate_per_second':1})
                over = await client.post('/v1/demo/weighted', headers=headers, json={'estimated_tokens': 6})
                assert over.status_code == 422
                ok = await client.post('/v1/demo/weighted', headers=headers, json={'estimated_tokens': 2})
                assert ok.status_code == 200
                denied = await client.post('/v1/demo/weighted', headers=headers, json={'estimated_tokens': 4})
                assert denied.status_code == 429
    finally:
        async with database.session_factory() as session:
            await session.execute(delete(ApiKey).where(ApiKey.tenant_id == tenant_id))
            await session.execute(delete(Tenant).where(Tenant.id == tenant_id))
            await session.commit()
        await database.dispose()


@pytest.mark.asyncio
async def test_usage_endpoint_returns_post_decision_state() -> None:
    settings = _require()
    await seed_plans(settings)
    database = Database(settings.database_url)
    tenant_id = uuid.uuid4()
    app = create_app(settings)
    try:
        async with database.session_factory() as session:
            plan = (await session.execute(select(Plan).where(Plan.name == 'starter'))).scalar_one()
            session.add(Tenant(id=tenant_id, name='T3', status='active', plan_id=plan.id))
            await session.commit()
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as client:
                admin = {'Authorization': f'Bearer {settings.admin_api_key}'}
                await client.put(f'/admin/v1/tenants/{tenant_id}/policy', headers=admin, json={'route_id':'usage.read','algorithm':'fixed_window','limit':10,'window_seconds':60})
                issued = await client.post(f'/admin/v1/tenants/{tenant_id}/keys', headers=admin, json={'name':'k'})
                headers = {'X-API-Key': issued.json()['secret']}

                r = await client.get('/v1/usage', headers=headers)
                assert r.status_code == 200
                body = r.json()
                assert body['tenant_id'] == str(tenant_id)
                assert body['route_id'] == 'usage.read'
                assert body['algorithm'] == 'fixed_window'
                assert body['scope'] == 'tenant'
                assert body['policy_source'] == 'tenant_route_override'
                assert body['limit'] == 10
                assert body['used'] == 1
                assert body['remaining'] == 9
                assert 'observed_at' in body
    finally:
        async with database.session_factory() as session:
            await session.execute(delete(ApiKey).where(ApiKey.tenant_id == tenant_id))
            await session.execute(delete(Tenant).where(Tenant.id == tenant_id))
            await session.commit()
        await database.dispose()
