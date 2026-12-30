"""Policy validation and deterministic effective-policy resolution."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping
from uuid import UUID

from .errors import ApiError

ALGORITHMS = {"fixed_window", "sliding_window_log", "token_bucket"}
SCOPES = {"tenant", "api_key"}
ROUTE_IDS = {"demo.resource", "demo.weighted", "usage.read"}

MAX_LIMIT = 100_000
MAX_WINDOW_SECONDS = 86_400
MAX_CAPACITY = 100_000
MAX_REFILL_RATE = Decimal("100000")


@dataclass(frozen=True)
class PolicyRecord:
    """Normalized policy/quota settings from a plan or override row."""

    policy_id: UUID
    source: str
    scope: str
    algorithm: str
    limit_value: int | None
    window_seconds: int | None
    capacity: int | None
    refill_rate_per_second: Decimal | None
    version: int


@dataclass(frozen=True)
class EffectivePolicy:
    policy_id: UUID
    source: str
    algorithm: str
    scope: str
    version: int
    limit_value: int | None
    window_seconds: int | None
    capacity: int | None
    refill_rate_per_second: Decimal | None

    def quota_values(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        if self.algorithm in {"fixed_window", "sliding_window_log"}:
            values["limit"] = self.limit_value
            values["window_seconds"] = self.window_seconds
        else:
            values["capacity"] = self.capacity
            values["refill_rate_per_second"] = _decimal_to_json_number(self.refill_rate_per_second)
        return values

    def as_response(self, *, tenant_id: UUID, route_id: str, api_key_id: UUID | None) -> dict[str, Any]:
        return {
            "tenant_id": str(tenant_id),
            "api_key_id": str(api_key_id) if api_key_id else None,
            "route_id": route_id,
            "policy_id": str(self.policy_id),
            "source": self.source,
            "algorithm": self.algorithm,
            "scope": self.scope,
            "version": self.version,
            "quota": self.quota_values(),
        }


def _decimal_to_json_number(value: Decimal | None) -> int | float | None:
    if value is None:
        return None
    normalized = value.normalize()
    if normalized == normalized.to_integral():
        return int(normalized)
    return float(normalized)


def _as_decimal(value: Any, *, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
        raise ApiError(422, "VALIDATION_ERROR", f"{field} must be a number")
    try:
        decimal = Decimal(str(value))
    except Exception:
        raise ApiError(422, "VALIDATION_ERROR", f"{field} must be a number") from None
    if not decimal.is_finite() or decimal <= 0:
        raise ApiError(422, "VALIDATION_ERROR", f"{field} must be greater than zero")
    return decimal


def _as_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(422, "VALIDATION_ERROR", f"{field} must be an integer")
    return value


def validate_route_id(route_id: str | None) -> str:
    if route_id not in ROUTE_IDS:
        raise ApiError(422, "VALIDATION_ERROR", "Invalid route_id")
    return route_id


def normalize_policy_input(payload: Mapping[str, Any], *, scope: str) -> dict[str, Any]:
    if scope not in SCOPES:
        raise ValueError("invalid scope")

    algorithm = payload.get("algorithm")
    if algorithm not in ALGORITHMS:
        raise ApiError(422, "VALIDATION_ERROR", "Invalid algorithm")

    normalized: dict[str, Any] = {
        "algorithm": algorithm,
        "limit_value": None,
        "window_seconds": None,
        "capacity": None,
        "refill_rate_per_second": None,
    }

    if algorithm in {"fixed_window", "sliding_window_log"}:
        allowed = {"algorithm", "limit", "window_seconds"}
        extra = set(payload.keys()) - allowed
        if extra:
            raise ApiError(422, "VALIDATION_ERROR", "Unknown or unsupported policy fields")
        limit_value = _as_int(payload.get("limit"), field="limit")
        window_seconds = _as_int(payload.get("window_seconds"), field="window_seconds")
        if limit_value < 1 or limit_value > MAX_LIMIT:
            raise ApiError(422, "VALIDATION_ERROR", "limit is out of bounds")
        if window_seconds < 1 or window_seconds > MAX_WINDOW_SECONDS:
            raise ApiError(422, "VALIDATION_ERROR", "window_seconds is out of bounds")
        normalized["limit_value"] = limit_value
        normalized["window_seconds"] = window_seconds
        return normalized

    allowed = {"algorithm", "capacity", "refill_rate_per_second"}
    extra = set(payload.keys()) - allowed
    if extra:
        raise ApiError(422, "VALIDATION_ERROR", "Unknown or unsupported policy fields")
    capacity = _as_int(payload.get("capacity"), field="capacity")
    refill = _as_decimal(payload.get("refill_rate_per_second"), field="refill_rate_per_second")
    if capacity < 1 or capacity > MAX_CAPACITY:
        raise ApiError(422, "VALIDATION_ERROR", "capacity is out of bounds")
    if refill > MAX_REFILL_RATE:
        raise ApiError(422, "VALIDATION_ERROR", "refill_rate_per_second is out of bounds")
    normalized["capacity"] = capacity
    normalized["refill_rate_per_second"] = refill
    return normalized


def policy_record_from_row(*, policy_id: UUID, source: str, scope: str, row: Any) -> PolicyRecord:
    return PolicyRecord(
        policy_id=policy_id,
        source=source,
        scope=scope,
        algorithm=row.algorithm,
        limit_value=row.limit_value,
        window_seconds=row.window_seconds,
        capacity=row.capacity,
        refill_rate_per_second=(
            Decimal(str(row.refill_rate_per_second))
            if row.refill_rate_per_second is not None
            else None
        ),
        version=row.policy_version,
    )


def _to_effective(record: PolicyRecord) -> EffectivePolicy:
    return EffectivePolicy(
        policy_id=record.policy_id,
        source=record.source,
        algorithm=record.algorithm,
        scope=record.scope,
        version=record.version,
        limit_value=record.limit_value,
        window_seconds=record.window_seconds,
        capacity=record.capacity,
        refill_rate_per_second=record.refill_rate_per_second,
    )


def resolve_effective_policy(
    *,
    plan: PolicyRecord | None,
    tenant_override: PolicyRecord | None,
    tenant_route_override: PolicyRecord | None,
    api_key_override: PolicyRecord | None,
    api_key_route_override: PolicyRecord | None,
) -> EffectivePolicy:
    for record in (
        api_key_route_override,
        api_key_override,
        tenant_route_override,
        tenant_override,
        plan,
    ):
        if record is not None:
            return _to_effective(record)

    raise ApiError(503, "SERVICE_UNAVAILABLE", "Policy configuration unavailable")
