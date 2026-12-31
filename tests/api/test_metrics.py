"""Prometheus metrics endpoint and bounded-label tests."""

from __future__ import annotations

import httpx
import pytest
from ratelimit.repositories import RepositoryUnavailableError


class ScriptedRedis:
    """Return scripted Lua results to exercise metrics without a live Redis."""

    def __init__(self, results: list[list[int]]) -> None:
        self._results = list(results)
        self.eval_calls = 0

    async def eval(self, *args, **kwargs):
        self.eval_calls += 1
        if not self._results:
            raise RuntimeError("no scripted result")
        return self._results.pop(0)


class FailingRedis:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    async def eval(self, *args, **kwargs):
        raise self.exc


@pytest.fixture
def admin_headers(settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.admin_api_key}"}


def _client(app_factory, fake_factory, repository, redis_client):
    deps = fake_factory(redis_client=redis_client)
    app = app_factory(deps, key_repository=repository)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


async def _make_key(client, repository, admin_headers, *, plan_kwargs=None):
    plan_id = repository.seed_plan(**(plan_kwargs or {}))
    tenant_id = repository.seed_tenant(plan_id=plan_id)
    issued = await client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=admin_headers,
        json={"name": "metrics key"},
    )
    assert issued.status_code == 201
    body = issued.json()
    return body["secret"], body["id"], tenant_id


async def test_metrics_requires_admin_credential(app_factory, fake_factory, key_repository):
    async with _client(app_factory, fake_factory, key_repository, ScriptedRedis([])) as client:
        missing = await client.get("/metrics")
        wrong = await client.get(
            "/metrics", headers={"Authorization": "Bearer wrong-admin-credential"}
        )

    for response in (missing, wrong):
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "UNAUTHORIZED"
        assert "rate_limit_decisions_total" not in response.text


async def test_metrics_records_allow_deny_duration_and_bounded_labels(
    app_factory, fake_factory, key_repository, admin_headers
) -> None:
    scripted = ScriptedRedis(
        [
            [1, 59, 60, 60, 1],
            [0, 0, 30, 60, 60],
        ]
    )
    async with _client(app_factory, fake_factory, key_repository, scripted) as client:
        secret, key_id, tenant_id = await _make_key(client, key_repository, admin_headers)
        headers = {"X-API-Key": secret}
        first = await client.get("/v1/demo/resource", headers=headers)
        second = await client.get("/v1/demo/resource", headers=headers)
        assert first.status_code == 200
        assert second.status_code == 429

        metrics = await client.get("/metrics", headers=admin_headers)

    assert metrics.status_code == 200
    assert metrics.headers["content-type"].startswith("text/plain")
    text = metrics.text
    assert "# HELP rate_limit_decisions_total" in text
    assert "# TYPE rate_limit_decisions_total counter" in text
    assert 'rate_limit_decisions_total{algorithm="fixed_window",outcome="allowed"} 1.0' in text
    assert 'rate_limit_decisions_total{algorithm="fixed_window",outcome="denied"} 1.0' in text
    assert "# TYPE rate_limit_decision_duration_seconds histogram" in text
    assert (
        'rate_limit_decision_duration_seconds_count{algorithm="fixed_window"} 2.0'
        in text
    )
    assert 'rate_limit_decision_duration_seconds_bucket{algorithm="fixed_window",le="+Inf"} 2.0' in text
    assert secret not in text
    assert key_id not in text
    assert str(tenant_id) not in text


async def test_metrics_records_redis_errors_for_failures(
    app_factory, fake_factory, key_repository, admin_headers
) -> None:
    async with _client(
        app_factory, fake_factory, key_repository, FailingRedis(TimeoutError("slow"))
    ) as client:
        secret, _, _ = await _make_key(client, key_repository, admin_headers)
        response = await client.get("/v1/demo/resource", headers={"X-API-Key": secret})
        assert response.status_code == 503

        metrics = await client.get("/metrics", headers=admin_headers)

    assert metrics.status_code == 200
    assert 'rate_limit_redis_errors_total{operation="eval"} 1.0' in metrics.text
    assert 'rate_limit_decisions_total{algorithm="fixed_window",outcome="error"} 1.0' in metrics.text


async def test_metrics_records_policy_resolution_errors(
    app_factory, fake_factory, key_repository, admin_headers
) -> None:
    inactive_plan = key_repository.seed_plan(is_active=False)
    tenant_id = key_repository.seed_tenant(plan_id=inactive_plan)
    _, generated = key_repository.seed_key(tenant_id)

    async with _client(
        app_factory, fake_factory, key_repository, ScriptedRedis([])
    ) as client:
        missing_policy = await client.get(
            "/v1/demo/resource", headers={"X-API-Key": generated.full_key}
        )
        assert missing_policy.status_code == 503

        # Force a repository failure after authentication succeeds.
        original = key_repository.get_effective_policy_inputs

        async def unavailable(**kwargs):
            raise RepositoryUnavailableError

        key_repository.get_effective_policy_inputs = unavailable
        db_failure = await client.get(
            "/v1/demo/resource", headers={"X-API-Key": generated.full_key}
        )
        key_repository.get_effective_policy_inputs = original
        assert db_failure.status_code == 503

        metrics = await client.get("/metrics", headers=admin_headers)

    assert metrics.status_code == 200
    assert (
        'rate_limit_policy_resolution_errors_total{reason="missing_policy"} 1.0'
        in metrics.text
    )
    assert (
        'rate_limit_policy_resolution_errors_total{reason="database_unavailable"} 1.0'
        in metrics.text
    )


async def test_metrics_exposes_families_before_any_request(
    app_factory, fake_factory, key_repository, admin_headers
) -> None:
    async with _client(
        app_factory, fake_factory, key_repository, ScriptedRedis([])
    ) as client:
        metrics = await client.get("/metrics", headers=admin_headers)
    assert metrics.status_code == 200
    assert "rate_limit_decisions_total" in metrics.text
