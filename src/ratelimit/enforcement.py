"""Request-path policy resolution and rate-limit enforcement."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

import redis.asyncio as redis

from fastapi.responses import JSONResponse

from .errors import ApiError
from .limiter import LimiterUnavailableError, RateLimitDecision, check_rate_limit
from .metrics import ServiceMetrics
from .policies import EffectivePolicy, resolve_effective_policy, validate_route_id
from .repositories import KeyRepository, RepositoryUnavailableError


@dataclass(frozen=True)
class EnforcementResult:
    decision: RateLimitDecision
    policy: EffectivePolicy


def rate_limited_response(decision: RateLimitDecision) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if decision.retry_after_seconds is not None:
        headers["Retry-After"] = str(max(0, int(decision.retry_after_seconds)))
    body = {
        "error": {
            "code": "RATE_LIMITED",
            "message": "Request quota exceeded",
            "details": decision.denial_details(),
        }
    }
    return JSONResponse(status_code=429, content=body, headers=headers)


async def enforce_rate_limit(
    *,
    repository: KeyRepository,
    redis_client: redis.Redis,
    tenant_id: uuid.UUID,
    api_key_id: uuid.UUID,
    route_id: str,
    cost: int = 1,
    metrics: ServiceMetrics | None = None,
) -> EnforcementResult:
    route_id = validate_route_id(route_id)
    if cost < 1:
        raise ApiError(422, "VALIDATION_ERROR", "Request validation failed")

    started = time.perf_counter()
    try:
        inputs = await repository.get_effective_policy_inputs(
            tenant_id=tenant_id,
            route_id=route_id,
            api_key_id=api_key_id,
        )
    except RepositoryUnavailableError:
        if metrics is not None:
            metrics.record_policy_resolution_error("database_unavailable")
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database unavailable") from None

    if inputs is None:
        raise ApiError(404, "NOT_FOUND", "Tenant not found")

    try:
        policy = resolve_effective_policy(
            plan=inputs.plan,
            tenant_override=inputs.tenant_override,
            tenant_route_override=inputs.tenant_route_override,
            api_key_override=inputs.api_key_override,
            api_key_route_override=inputs.api_key_route_override,
        )
    except ApiError:
        if metrics is not None:
            metrics.record_policy_resolution_error("missing_policy")
        raise

    # Route-specific contract checks before touching Redis.
    if route_id == "demo.weighted":
        if policy.algorithm != "token_bucket":
            raise ApiError(409, "POLICY_UNSUPPORTED", "Weighted route requires a token bucket policy")
        if policy.capacity is None:
            raise ApiError(503, "SERVICE_UNAVAILABLE", "Policy configuration unavailable")
        if cost > policy.capacity:
            raise ApiError(422, "VALIDATION_ERROR", "cost exceeds bucket capacity")

    try:
        decision = await check_rate_limit(
            redis_client,
            policy=policy,
            tenant_id=tenant_id,
            api_key_id=api_key_id,
            route_id=route_id,
            cost=cost,
        )
    except LimiterUnavailableError:
        if metrics is not None:
            metrics.record_decision(
                algorithm=policy.algorithm,
                outcome="error",
                duration_seconds=time.perf_counter() - started,
            )
            metrics.record_redis_error("eval")
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Redis unavailable") from None

    if metrics is not None:
        metrics.record_decision(
            algorithm=policy.algorithm,
            outcome="allowed" if decision.allowed else "denied",
            duration_seconds=time.perf_counter() - started,
        )

    return EnforcementResult(decision=decision, policy=policy)
