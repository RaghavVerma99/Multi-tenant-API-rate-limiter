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
