"""Tenant-facing protected demo and usage routes."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from ..auth import AuthenticatedKey, get_authenticated_key
from ..config import MAX_WEIGHTED_COST_LIMIT
from ..enforcement import enforce_rate_limit, rate_limited_response
from ..errors import ApiError

router = APIRouter(prefix="/v1")


class WeightedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    estimated_tokens: int = Field(ge=1, le=MAX_WEIGHTED_COST_LIMIT)


def _request_context(request: Request):
    repository = getattr(request.app.state, "key_repository", None)
    dependencies = getattr(request.app.state, "dependencies", None)
    if repository is None or dependencies is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Required dependency unavailable")
    redis_client = getattr(dependencies, "redis_client", None)
    if redis_client is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Redis unavailable")
    service_metrics = getattr(request.app.state, "metrics", None)
    return repository, redis_client, service_metrics, request.app.state.settings


@router.get("/demo/resource")
async def demo_resource(
    request: Request,
    identity: AuthenticatedKey = Depends(get_authenticated_key),
):
    repository, redis_client, service_metrics, _settings = _request_context(request)
    result = await enforce_rate_limit(
        repository=repository,
        redis_client=redis_client,
        tenant_id=identity.tenant_id,
        api_key_id=identity.key_id,
        route_id="demo.resource",
        cost=1,
        metrics=service_metrics,
    )
    if not result.decision.allowed:
        return rate_limited_response(result.decision)
    return {"ok": True, "route_id": "demo.resource"}


@router.post("/demo/weighted")
async def demo_weighted(
    payload: WeightedRequest,
    request: Request,
    identity: AuthenticatedKey = Depends(get_authenticated_key),
):
    repository, redis_client, service_metrics, settings = _request_context(request)
    if payload.estimated_tokens > settings.max_weighted_cost:
        raise ApiError(422, "VALIDATION_ERROR", "Request validation failed")
    result = await enforce_rate_limit(
        repository=repository,
        redis_client=redis_client,
        tenant_id=identity.tenant_id,
        api_key_id=identity.key_id,
        route_id="demo.weighted",
        cost=payload.estimated_tokens,
        metrics=service_metrics,
    )
    if not result.decision.allowed:
        return rate_limited_response(result.decision)
    return {"ok": True, "route_id": "demo.weighted", "estimated_tokens": payload.estimated_tokens}


@router.get("/usage")
async def usage(
    request: Request,
    identity: AuthenticatedKey = Depends(get_authenticated_key),
):
    repository, redis_client, service_metrics, _settings = _request_context(request)
    result = await enforce_rate_limit(
        repository=repository,
        redis_client=redis_client,
        tenant_id=identity.tenant_id,
        api_key_id=identity.key_id,
        route_id="usage.read",
        cost=1,
        metrics=service_metrics,
    )
    if not result.decision.allowed:
        return rate_limited_response(result.decision)

    body = {
        "tenant_id": str(identity.tenant_id),
        "route_id": "usage.read",
        "algorithm": result.policy.algorithm,
        "scope": result.policy.scope,
        "policy_source": result.policy.source,
        "policy_version": result.policy.version,
        "observed_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }
    body.update(result.decision.usage_state())
    return body
