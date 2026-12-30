"""Policy validation and precedence tests."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import pytest

from ratelimit.errors import ApiError
from ratelimit.policies import (
    EffectivePolicy,
    PolicyRecord,
    normalize_policy_input,
    resolve_effective_policy,
)


def _record(source: str, *, scope: str = "tenant", algorithm: str = "fixed_window") -> PolicyRecord:
    return PolicyRecord(
        policy_id=UUID("00000000-0000-0000-0000-000000000001"),
        source=source,
        scope=scope,
        algorithm=algorithm,
        limit_value=10,
        window_seconds=60,
        capacity=None,
        refill_rate_per_second=None,
        version=1,
    )


def test_precedence_prefers_route_key_override() -> None:
    resolved = resolve_effective_policy(
        plan=_record("plan_default"),
        tenant_override=_record("tenant_override"),
        tenant_route_override=_record("tenant_route_override"),
        api_key_override=_record("api_key_override", scope="api_key"),
        api_key_route_override=_record("api_key_route_override", scope="api_key"),
    )

    assert resolved.source == "api_key_route_override"
    assert resolved.scope == "api_key"


def test_precedence_falls_back_in_order() -> None:
    plan = _record("plan_default")
    assert resolve_effective_policy(plan=plan, tenant_override=None, tenant_route_override=None, api_key_override=None, api_key_route_override=None).source == "plan_default"
    assert resolve_effective_policy(plan=plan, tenant_override=_record("tenant_override"), tenant_route_override=None, api_key_override=None, api_key_route_override=None).source == "tenant_override"
    assert resolve_effective_policy(plan=plan, tenant_override=_record("tenant_override"), tenant_route_override=_record("tenant_route_override"), api_key_override=None, api_key_route_override=None).source == "tenant_route_override"
    assert resolve_effective_policy(plan=plan, tenant_override=_record("tenant_override"), tenant_route_override=_record("tenant_route_override"), api_key_override=_record("api_key_override", scope="api_key"), api_key_route_override=None).source == "api_key_override"


def test_missing_policy_fails_closed() -> None:
    with pytest.raises(ApiError) as exc:
        resolve_effective_policy(
            plan=None,
            tenant_override=None,
            tenant_route_override=None,
            api_key_override=None,
            api_key_route_override=None,
        )
    assert exc.value.status_code == 503
    assert exc.value.code == "SERVICE_UNAVAILABLE"


@pytest.mark.parametrize(
    "payload",
    [
        {"algorithm": "fixed_window", "limit": 10, "window_seconds": 60},
        {"algorithm": "sliding_window_log", "limit": 1, "window_seconds": 1},
        {"algorithm": "token_bucket", "capacity": 5, "refill_rate_per_second": 1},
        {"algorithm": "token_bucket", "capacity": 5, "refill_rate_per_second": "0.5"},
    ],
)
def test_normalize_policy_input_accepts_valid_shapes(payload) -> None:
    normalized = normalize_policy_input(payload, scope="tenant")
    assert normalized["algorithm"] == payload["algorithm"]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"algorithm": "nope", "limit": 1, "window_seconds": 1},
        {"algorithm": "fixed_window", "limit": 0, "window_seconds": 60},
        {"algorithm": "fixed_window", "limit": 1, "window_seconds": 0},
        {"algorithm": "fixed_window", "limit": 1, "window_seconds": 60, "capacity": 1},
        {"algorithm": "fixed_window", "limit": True, "window_seconds": 60},
        {"algorithm": "sliding_window_log", "limit": 1},
        {"algorithm": "token_bucket", "capacity": 0, "refill_rate_per_second": 1},
        {"algorithm": "token_bucket", "capacity": 1, "refill_rate_per_second": 0},
        {"algorithm": "token_bucket", "capacity": 1, "refill_rate_per_second": -1},
        {"algorithm": "token_bucket", "capacity": 1, "refill_rate_per_second": 1, "window_seconds": 1},
        {"algorithm": "fixed_window", "limit": 100001, "window_seconds": 60},
        {"algorithm": "fixed_window", "limit": 1, "window_seconds": 86401},
        {"algorithm": "token_bucket", "capacity": 100001, "refill_rate_per_second": 1},
        {"algorithm": "token_bucket", "capacity": 1, "refill_rate_per_second": 100001},
    ],
)
def test_normalize_policy_input_rejects_invalid_values(payload) -> None:
    with pytest.raises(ApiError) as exc:
        normalize_policy_input(payload, scope="tenant")
    assert exc.value.status_code == 422
    assert exc.value.code == "VALIDATION_ERROR"


def test_effective_policy_quota_shapes() -> None:
    fixed = EffectivePolicy(
        policy_id=UUID("00000000-0000-0000-0000-000000000001"),
        source="plan_default",
        algorithm="fixed_window",
        scope="tenant",
        version=1,
        limit_value=10,
        window_seconds=60,
        capacity=None,
        refill_rate_per_second=None,
    )
    token = EffectivePolicy(
        policy_id=UUID("00000000-0000-0000-0000-000000000002"),
        source="plan_default",
        algorithm="token_bucket",
        scope="api_key",
        version=2,
        limit_value=None,
        window_seconds=None,
        capacity=10,
        refill_rate_per_second=Decimal("1.500000"),
    )

    assert fixed.quota_values() == {"limit": 10, "window_seconds": 60}
    assert token.quota_values() == {"capacity": 10, "refill_rate_per_second": 1.5}
