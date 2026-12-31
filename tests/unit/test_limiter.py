from __future__ import annotations

import uuid
from decimal import Decimal

from ratelimit.limiter import build_rate_limit_key
from ratelimit.policies import EffectivePolicy


def _policy(**kwargs):
    defaults = dict(
        policy_id=uuid.UUID('00000000-0000-0000-0000-000000000010'),
        source='plan_default',
        algorithm='fixed_window',
        scope='tenant',
        version=3,
        limit_value=10,
        window_seconds=60,
        capacity=None,
        refill_rate_per_second=None,
    )
    defaults.update(kwargs)
    return EffectivePolicy(**defaults)


def test_tenant_scoped_fixed_window_key_omits_api_key() -> None:
    tenant_id = uuid.UUID('00000000-0000-0000-0000-000000000001')
    key = build_rate_limit_key(tenant_id=tenant_id, api_key_id=uuid.uuid4(), route_id='demo.resource', policy=_policy())
    assert key == 'rl:{t:00000000-0000-0000-0000-000000000001}:scope:t:route:demo.resource:policy:00000000-0000-0000-0000-000000000010:v:3:fw'


def test_key_scoped_token_bucket_key_includes_api_key_after_hash_tag() -> None:
    tenant_id = uuid.UUID('00000000-0000-0000-0000-000000000001')
    api_key_id = uuid.UUID('00000000-0000-0000-0000-000000000002')
    policy = _policy(algorithm='token_bucket', scope='api_key', limit_value=None, window_seconds=None, capacity=10, refill_rate_per_second=Decimal('1'))
    key = build_rate_limit_key(tenant_id=tenant_id, api_key_id=api_key_id, route_id='demo.weighted', policy=policy)
    assert key == 'rl:{t:00000000-0000-0000-0000-000000000001}:scope:k:00000000-0000-0000-0000-000000000002:route:demo.weighted:policy:00000000-0000-0000-0000-000000000010:v:3:tb'


def test_policy_update_version_produces_new_redis_key() -> None:
    tenant_id = uuid.UUID('00000000-0000-0000-0000-000000000001')
    old_key = build_rate_limit_key(
        tenant_id=tenant_id,
        api_key_id=None,
        route_id='demo.resource',
        policy=_policy(version=1),
    )
    new_key = build_rate_limit_key(
        tenant_id=tenant_id,
        api_key_id=None,
        route_id='demo.resource',
        policy=_policy(version=2),
    )
    assert old_key != new_key
    assert ':v:1:' in old_key and ':v:2:' in new_key


def test_all_algorithm_and_scope_keys_share_tenant_hash_tag() -> None:
    tenant_id = uuid.UUID('00000000-0000-0000-0000-000000000001')
    api_key_id = uuid.UUID('00000000-0000-0000-0000-000000000002')
    hash_tag = f'{{t:{tenant_id}}}'
    keys = []
    for algorithm, suffix in (
        ('fixed_window', 'fw'),
        ('sliding_window_log', 'swl'),
        ('token_bucket', 'tb'),
    ):
        for route_id in ('demo.resource', 'demo.weighted', 'usage.read'):
            for scope in ('tenant', 'api_key'):
                policy = _policy(algorithm=algorithm, scope=scope)
                key = build_rate_limit_key(
                    tenant_id=tenant_id,
                    api_key_id=api_key_id,
                    route_id=route_id,
                    policy=policy,
                )
                assert hash_tag in key
                assert key.endswith(':' + suffix)
                keys.append(key)
    assert len(keys) == len(set(keys))


def test_key_builder_rejects_unknown_route_or_missing_key_id() -> None:
    import pytest

    tenant_id = uuid.UUID('00000000-0000-0000-0000-000000000001')
    with pytest.raises(ValueError):
        build_rate_limit_key(
            tenant_id=tenant_id,
            api_key_id=None,
            route_id='user.controlled',
            policy=_policy(),
        )
    with pytest.raises(ValueError):
        build_rate_limit_key(
            tenant_id=tenant_id,
            api_key_id=None,
            route_id='demo.resource',
            policy=_policy(scope='api_key'),
        )
