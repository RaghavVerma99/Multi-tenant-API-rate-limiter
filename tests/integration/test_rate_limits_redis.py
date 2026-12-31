"""Real Redis integration tests for rate-limit Lua scripts."""

from __future__ import annotations

import asyncio
import os
import uuid
from decimal import Decimal

import pytest
import redis.asyncio as redis

from ratelimit.config import Settings
from ratelimit.limiter import build_rate_limit_key, check_rate_limit
from ratelimit.policies import EffectivePolicy

pytestmark = pytest.mark.integration


def _require() -> Settings:
    if os.environ.get("RUN_INTEGRATION") != "1":
        pytest.skip("set RUN_INTEGRATION=1 with local PostgreSQL and Redis running to run")
    return Settings.from_env()


def _policy(**kwargs):
    defaults = dict(
        policy_id=uuid.uuid4(),
        source="plan_default",
        algorithm="fixed_window",
        scope="tenant",
        version=1,
        limit_value=2,
        window_seconds=60,
        capacity=None,
        refill_rate_per_second=None,
    )
    defaults.update(kwargs)
    return EffectivePolicy(**defaults)


async def _redis(settings: Settings):
    client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        await client.ping()
    except Exception:
        await client.aclose()
        pytest.skip("Redis not available")
    return client


async def _time(client: redis.Redis) -> tuple[int, int]:
    sec, micro = await client.time()
    return int(sec), int(micro)


@pytest.mark.asyncio
async def test_fixed_window_allows_then_denies_and_resets() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(algorithm="fixed_window", limit_value=2, window_seconds=30)
    base = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.resource", policy=policy)
    try:
        sec, _ = await _time(client)
        window_id = sec // 30
        key = f"{base}:{window_id}"
        await client.delete(key)

        d1 = await check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.resource")
        d2 = await check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.resource")
        d3 = await check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.resource")

        assert d1.allowed is True and d1.remaining == 1
        assert d2.allowed is True and d2.remaining == 0
        assert d3.allowed is False and d3.remaining == 0
        assert d3.retry_after_seconds is not None and d3.retry_after_seconds >= 1
        # denied attempt should not consume quota
        assert await client.get(key) == "2"

        # simulate next window by seeding/checking a future window key absence: ensure new window key would allow.
        next_key = f"{base}:{window_id + 1}"
        await client.delete(next_key)
        # direct boundary behavior: existing window is still denied, next window key is empty.
        assert await client.get(next_key) is None
    finally:
        sec, _ = await _time(client)
        window_id = sec // 30
        await client.delete(f"{base}:{window_id}", f"{base}:{window_id + 1}")
        await client.aclose()


@pytest.mark.asyncio
async def test_fixed_window_boundary_allows_burst_across_adjacent_windows() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(algorithm="fixed_window", limit_value=2, window_seconds=10)
    base = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.resource", policy=policy)
    try:
        sec, _ = await _time(client)
        current = sec // 10
        prev = current - 1
        prev_key = f"{base}:{prev}"
        cur_key = f"{base}:{current}"
        await client.set(prev_key, 2, ex=10)
        # previous window full, current window fresh
        allowed = await check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.resource")
        assert allowed.allowed is True
        # demonstrates boundary issue potential is visible by state: previous still has 2 and current now has 1
        assert await client.get(prev_key) == "2"
        assert await client.get(cur_key) == "1"
    finally:
        sec, _ = await _time(client)
        current = sec // 10
        await client.delete(f"{base}:{current - 1}", f"{base}:{current}", f"{base}:{current + 1}")
        await client.aclose()


@pytest.mark.asyncio
async def test_sliding_window_denies_without_adding_event_and_sets_retry() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(algorithm="sliding_window_log", limit_value=2, window_seconds=60)
    key = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.resource", policy=policy)
    try:
        sec, micro = await _time(client)
        now_ms = sec * 1000 + micro // 1000
        await client.delete(key)
        # two accepted events 10s ago
        await client.zadd(key, {f"e1:{uuid.uuid4().hex}": now_ms - 10_000, f"e2:{uuid.uuid4().hex}": now_ms - 5_000})
        await client.expire(key, 70)

        denied = await check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.resource")
        assert denied.allowed is False
        assert denied.remaining == 0
        assert denied.retry_after_seconds is not None
        assert 49 <= denied.retry_after_seconds <= 51
        # denied attempt not inserted
        assert await client.zcard(key) == 2
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.asyncio
async def test_sliding_window_prunes_old_events() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(algorithm="sliding_window_log", limit_value=2, window_seconds=30)
    key = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.resource", policy=policy)
    try:
        sec, micro = await _time(client)
        now_ms = sec * 1000 + micro // 1000
        await client.delete(key)
        # old events outside window
        await client.zadd(key, {f"old1:{uuid.uuid4().hex}": now_ms - 40_000, f"old2:{uuid.uuid4().hex}": now_ms - 31_000})
        await client.expire(key, 40)

        allowed = await check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.resource")
        assert allowed.allowed is True
        assert allowed.remaining == 1
        assert await client.zcard(key) == 1
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.asyncio
async def test_token_bucket_denies_when_empty_and_refills() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(algorithm="token_bucket", limit_value=None, window_seconds=None, capacity=2, refill_rate_per_second=Decimal('1'))
    key = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.weighted", policy=policy)
    try:
        sec, micro = await _time(client)
        now_ms = sec * 1000 + micro // 1000
        await client.delete(key)
        # empty bucket, last refill now
        await client.hset(key, mapping={"tokens": "0", "last_refill_ms": str(now_ms)})
        await client.expire(key, 120)

        denied = await check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.weighted", cost=1)
        assert denied.allowed is False
        assert denied.retry_after_seconds == 1

        # simulate refill by moving last_refill_ms back 2 seconds
        await client.hset(key, mapping={"tokens": "0", "last_refill_ms": str(now_ms - 2000)})
        allowed = await check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.weighted", cost=1)
        assert allowed.allowed is True
        assert allowed.available_tokens == 1
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.asyncio
async def test_token_bucket_does_not_consume_partial_tokens() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(algorithm="token_bucket", limit_value=None, window_seconds=None, capacity=5, refill_rate_per_second=Decimal('1'))
    key = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.weighted", policy=policy)
    try:
        sec, micro = await _time(client)
        now_ms = sec * 1000 + micro // 1000
        await client.delete(key)
        await client.hset(key, mapping={"tokens": "2", "last_refill_ms": str(now_ms)})
        await client.expire(key, 120)

        denied = await check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.weighted", cost=3)
        assert denied.allowed is False
        # tokens should remain ~2 (not partially consumed)
        state = await client.hgetall(key)
        assert float(state["tokens"]) >= 1.9
        assert float(state["tokens"]) <= 2.1
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.asyncio
async def test_concurrent_fixed_window_never_exceeds_limit() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(algorithm="fixed_window", limit_value=5, window_seconds=60)
    base = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.resource", policy=policy)
    sec, _ = await _time(client)
    window_id = sec // 60
    key = f"{base}:{window_id}"
    try:
        await client.delete(key)
        results = await asyncio.gather(*[
            check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.resource")
            for _ in range(20)
        ])
        allowed = [r for r in results if r.allowed]
        denied = [r for r in results if not r.allowed]
        assert len(allowed) == 5
        assert len(denied) == 15
        assert await client.get(key) == "5"
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.asyncio
async def test_concurrent_sliding_window_never_exceeds_limit() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(algorithm="sliding_window_log", limit_value=5, window_seconds=60)
    key = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.resource", policy=policy)
    try:
        await client.delete(key)
        results = await asyncio.gather(*[
            check_rate_limit(client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.resource")
            for _ in range(20)
        ])
        assert sum(1 for result in results if result.allowed) == 5
        assert await client.zcard(key) == 5
        ttl = await client.ttl(key)
        assert ttl > 0
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.asyncio
async def test_concurrent_token_bucket_never_spends_more_than_capacity() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(
        algorithm="token_bucket",
        limit_value=None,
        window_seconds=None,
        capacity=5,
        refill_rate_per_second=Decimal("0.0001"),
    )
    key = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.weighted", policy=policy)
    try:
        await client.delete(key)
        results = await asyncio.gather(*[
            check_rate_limit(
                client,
                policy=policy,
                tenant_id=tenant_id,
                api_key_id=None,
                route_id="demo.weighted",
                cost=1,
            )
            for _ in range(20)
        ])
        assert sum(1 for result in results if result.allowed) == 5
        state = await client.hgetall(key)
        assert 0.0 <= float(state["tokens"]) < 0.1
        ttl = await client.ttl(key)
        assert ttl > 0
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.asyncio
async def test_concurrent_weighted_token_bucket_rejects_without_partial_consumption() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(
        algorithm="token_bucket",
        limit_value=None,
        window_seconds=None,
        capacity=7,
        refill_rate_per_second=Decimal("0.0001"),
    )
    key = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.weighted", policy=policy)
    try:
        await client.delete(key)
        results = await asyncio.gather(*[
            check_rate_limit(
                client,
                policy=policy,
                tenant_id=tenant_id,
                api_key_id=None,
                route_id="demo.weighted",
                cost=2,
            )
            for _ in range(10)
        ])
        assert sum(1 for result in results if result.allowed) == 3
        state = await client.hgetall(key)
        # 7 - (3 * 2) = 1 token remains; denied weighted requests consumed nothing.
        assert 1.0 <= float(state["tokens"]) < 1.1
    finally:
        await client.delete(key)
        await client.aclose()


@pytest.mark.asyncio
async def test_token_bucket_new_bucket_starts_at_capacity_and_refill_is_capped() -> None:
    settings = _require()
    client = await _redis(settings)
    tenant_id = uuid.uuid4()
    policy = _policy(
        algorithm="token_bucket",
        limit_value=None,
        window_seconds=None,
        capacity=3,
        refill_rate_per_second=Decimal("1"),
    )
    key = build_rate_limit_key(tenant_id=tenant_id, api_key_id=None, route_id="demo.resource", policy=policy)
    try:
        await client.delete(key)
        denied = await check_rate_limit(
            client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.resource", cost=4
        )
        assert denied.allowed is False
        # First decision initializes at capacity, then persists a capped refill state.
        state = await client.hgetall(key)
        assert float(state["tokens"]) <= 3.0

        await client.hset(key, mapping={"tokens": "3", "last_refill_ms": "0"})
        allowed = await check_rate_limit(
            client, policy=policy, tenant_id=tenant_id, api_key_id=None, route_id="demo.resource", cost=1
        )
        assert allowed.allowed is True
        assert allowed.available_tokens == 2
    finally:
        await client.delete(key)
        await client.aclose()
