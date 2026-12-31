from __future__ import annotations

import httpx
import pytest

from tests.conftest import FakeRedis


@pytest.fixture
def admin_headers(settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.admin_api_key}"}


@pytest.fixture
async def app_client(app_factory, fake_factory, key_repository):
    deps = fake_factory(redis_client=FakeRedis(fail=True))
    app = app_factory(deps, key_repository=key_repository)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as client:
        yield client, key_repository


async def _make_key(client, repository, admin_headers, *, plan_kwargs=None, tenant_override=None):
    plan_id = repository.seed_plan(**(plan_kwargs or {}))
    tenant_id = repository.seed_tenant(plan_id=plan_id)
    if tenant_override:
        await client.put(f'/admin/v1/tenants/{tenant_id}/policy', headers=admin_headers, json=tenant_override)
    issued = await client.post(f'/admin/v1/tenants/{tenant_id}/keys', headers=admin_headers, json={'name':'k'})
    assert issued.status_code == 201
    return issued.json()['secret'], tenant_id


async def test_protected_route_fails_closed_when_redis_unavailable(app_client, admin_headers) -> None:
    client, repository = app_client
    secret, _ = await _make_key(client, repository, admin_headers)
    response = await client.get('/v1/demo/resource', headers={'X-API-Key': secret})
    assert response.status_code == 503
    assert response.json() == {'error': {'code': 'SERVICE_UNAVAILABLE', 'message': 'Redis unavailable'}}


async def test_weighted_route_rejects_non_token_bucket_before_redis(app_client, admin_headers) -> None:
    client, repository = app_client
    # plan is fixed window by default
    secret, _ = await _make_key(client, repository, admin_headers)
    response = await client.post('/v1/demo/weighted', headers={'X-API-Key': secret}, json={'estimated_tokens': 1})
    assert response.status_code == 409
    assert response.json()['error']['code'] == 'POLICY_UNSUPPORTED'


async def test_weighted_route_rejects_cost_over_capacity_before_redis(app_client, admin_headers) -> None:
    client, repository = app_client
    secret, _ = await _make_key(client, repository, admin_headers, tenant_override={'route_id':'demo.weighted','algorithm':'token_bucket','capacity':5,'refill_rate_per_second':1})
    response = await client.post('/v1/demo/weighted', headers={'X-API-Key': secret}, json={'estimated_tokens': 6})
    assert response.status_code == 422
    assert response.json()['error']['code'] == 'VALIDATION_ERROR'


async def test_usage_fails_closed_when_redis_unavailable(app_client, admin_headers) -> None:
    client, repository = app_client
    secret, _ = await _make_key(client, repository, admin_headers)
    response = await client.get('/v1/usage', headers={'X-API-Key': secret})
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'SERVICE_UNAVAILABLE'


async def test_weighted_route_fails_closed_when_redis_unavailable(app_client, admin_headers) -> None:
    client, repository = app_client
    secret, _ = await _make_key(
        client,
        repository,
        admin_headers,
        tenant_override={
            'algorithm': 'token_bucket',
            'capacity': 10,
            'refill_rate_per_second': 1,
        },
    )
    response = await client.post(
        '/v1/demo/weighted',
        headers={'X-API-Key': secret},
        json={'estimated_tokens': 2},
    )
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'SERVICE_UNAVAILABLE'


async def test_weighted_cost_above_default_max_is_rejected_before_redis(
    app_client, admin_headers
) -> None:
    client, repository = app_client
    secret, _ = await _make_key(
        client,
        repository,
        admin_headers,
        plan_kwargs={
            'algorithm': 'token_bucket',
            'limit_value': None,
            'window_seconds': None,
            'capacity': 20_000,
            'refill_rate_per_second': 1,
        },
    )
    response = await client.post(
        '/v1/demo/weighted',
        headers={'X-API-Key': secret},
        json={'estimated_tokens': 10_001},
    )
    assert response.status_code == 422
    assert response.json()['error']['code'] == 'VALIDATION_ERROR'


async def test_weighted_cost_above_configured_max_is_rejected_before_redis(
    app_factory, fake_factory, key_repository, admin_headers
) -> None:
    from ratelimit.config import Settings
    from ratelimit.main import create_app

    settings = Settings.from_env(
        {
            'APP_ENV': 'test',
            'DATABASE_URL': 'postgresql+psycopg://localhost/ratelimit_test',
            'REDIS_URL': 'redis://localhost:6379/15',
            'ADMIN_API_KEY': 'unit-test-admin-credential',
            'MAX_WEIGHTED_COST': '5',
        }
    )
    deps = fake_factory(redis_client=FakeRedis(fail=True))
    app = create_app(settings, dependencies=deps, key_repository=key_repository)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as client:
        plan_id = key_repository.seed_plan(
            algorithm='token_bucket',
            limit_value=None,
            window_seconds=None,
            capacity=10,
            refill_rate_per_second=1,
        )
        tenant_id = key_repository.seed_tenant(plan_id=plan_id)
        issued = await client.post(
            f'/admin/v1/tenants/{tenant_id}/keys',
            headers=admin_headers,
            json={'name': 'k'},
        )
        headers = {'X-API-Key': issued.json()['secret']}
        too_large = await client.post(
            '/v1/demo/weighted', headers=headers, json={'estimated_tokens': 6}
        )
        within_bound = await client.post(
            '/v1/demo/weighted', headers=headers, json={'estimated_tokens': 5}
        )
    assert too_large.status_code == 422
    assert within_bound.status_code == 503


async def test_missing_active_plan_fails_closed_with_503(
    app_factory, fake_factory, key_repository, admin_headers
) -> None:
    deps = fake_factory(redis_client=FakeRedis(fail=True))
    app = app_factory(deps, key_repository=key_repository)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as client:
        plan_id = key_repository.seed_plan(is_active=False)
        tenant_id = key_repository.seed_tenant(plan_id=plan_id)
        _, generated = key_repository.seed_key(tenant_id)
        response = await client.get(
            '/v1/demo/resource', headers={'X-API-Key': generated.full_key}
        )
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'SERVICE_UNAVAILABLE'
