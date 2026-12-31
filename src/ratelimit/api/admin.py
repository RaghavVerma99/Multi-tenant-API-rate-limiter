"""Admin API-key issuance and revocation endpoints."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..auth import issue_api_key, require_admin
from ..errors import ApiError, ErrorEnvelope
from ..policies import normalize_policy_input, resolve_effective_policy, validate_route_id
from ..repositories import KeyConflictError, KeyRepository, RepositoryUnavailableError

router = APIRouter(prefix="/admin/v1")

_DATABASE_UNAVAILABLE_MESSAGE = "Database unavailable"


class IssueKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="default", min_length=1, max_length=100)
    expires_at: datetime | None = None

    @field_validator("expires_at", mode="before")
    @classmethod
    def _require_rfc3339_string(cls, value: object) -> object:
        if value is not None and not isinstance(value, str):
            raise ValueError("expires_at must be an RFC 3339 timestamp string")
        return value


class IssuedKeyResponse(BaseModel):
    id: UUID
    prefix: str
    secret: str = Field(repr=False)
    status: str


def _repository(request: Request) -> KeyRepository:
    repository: KeyRepository | None = getattr(request.app.state, "key_repository", None)
    if repository is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", _DATABASE_UNAVAILABLE_MESSAGE)
    return repository


def get_key_repository(request: Request) -> KeyRepository:
    repository = getattr(request.app.state, "key_repository", None)
    if repository is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database unavailable")
    return repository


def _validate_expiry(expires_at: datetime | None) -> datetime | None:
    if expires_at is None:
        return None
    if expires_at.tzinfo is None:
        raise ApiError(422, "VALIDATION_ERROR", "expires_at must include a timezone")
    normalized = expires_at.astimezone(timezone.utc)
    if normalized <= datetime.now(timezone.utc):
        raise ApiError(422, "VALIDATION_ERROR", "expires_at must be in the future")
    return normalized


@router.post(
    "/tenants/{tenant_id}/keys",
    status_code=201,
    response_model=IssuedKeyResponse,
    dependencies=[Depends(require_admin)],
    responses={
        401: {
            "description": "Missing or invalid admin credential",
            "model": ErrorEnvelope,
        },
        404: {"description": "Tenant not found", "model": ErrorEnvelope},
        413: {"description": "Request body too large", "model": ErrorEnvelope},
        422: {"description": "Invalid request", "model": ErrorEnvelope},
        503: {"description": "Database unavailable", "model": ErrorEnvelope},
    },
)
async def create_tenant_key(
    tenant_id: UUID,
    request: Request,
    response: Response,
    body: IssueKeyRequest | None = None,
) -> IssuedKeyResponse:
    """Issue an API key and return its full secret exactly once."""
    payload = body or IssueKeyRequest()
    name = payload.name.strip()
    if not name:
        raise ApiError(422, "VALIDATION_ERROR", "name must not be blank")
    expires_at = _validate_expiry(payload.expires_at)

    repository = _repository(request)
    try:
        tenant_exists = await repository.tenant_exists(tenant_id)
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", _DATABASE_UNAVAILABLE_MESSAGE) from None
    if not tenant_exists:
        raise ApiError(404, "NOT_FOUND", "Tenant not found")

    record, generated = await issue_api_key(
        repository,
        tenant_id=tenant_id,
        name=name,
        expires_at=expires_at,
    )
    response.headers["Cache-Control"] = "no-store"
    return IssuedKeyResponse(
        id=record.id,
        prefix=generated.prefix,
        secret=generated.full_key,
        status=record.status,
    )


@router.delete(
    "/keys/{key_id}",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(require_admin)],
    responses={
        204: {"description": "Key revoked after commit"},
        401: {
            "description": "Missing or invalid admin credential",
            "model": ErrorEnvelope,
        },
        404: {"description": "Key not found", "model": ErrorEnvelope},
        413: {"description": "Request body too large", "model": ErrorEnvelope},
        422: {"description": "Invalid key ID", "model": ErrorEnvelope},
        503: {"description": "Database unavailable", "model": ErrorEnvelope},
    },
)
async def revoke_key(key_id: UUID, request: Request) -> Response:
    """Revoke an API key and return only after the status update is committed."""
    repository = _repository(request)
    try:
        revoked = await repository.revoke_api_key(key_id)
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", _DATABASE_UNAVAILABLE_MESSAGE) from None
    if not revoked:
        raise ApiError(404, "NOT_FOUND", "Key not found")
    return Response(status_code=204)


class TenantCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    plan_id: UUID


class TenantUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    plan_id: UUID | None = None
    status: str | None = Field(default=None, pattern="^(active|suspended)$")


class TenantResponse(BaseModel):
    id: UUID
    name: str
    plan_id: UUID
    status: str


class PolicyUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    route_id: str | None = None
    algorithm: str
    limit: int | None = None
    window_seconds: int | None = None
    capacity: int | None = None
    refill_rate_per_second: float | int | str | None = None


class PolicyResponse(BaseModel):
    id: UUID
    owner_id: UUID
    route_id: str | None
    algorithm: str
    version: int
    quota: dict[str, object]


class PlanResponse(BaseModel):
    id: UUID
    name: str
    is_active: bool
    scope: str
    algorithm: str
    version: int
    quota: dict[str, object]


def _quota_payload(record) -> dict[str, object]:
    if record.algorithm in {"fixed_window", "sliding_window_log"}:
        return {"limit": record.limit_value, "window_seconds": record.window_seconds}
    refill = record.refill_rate_per_second
    if refill is not None:
        from decimal import Decimal

        normalized = Decimal(str(refill)).normalize()
        refill = int(normalized) if normalized == normalized.to_integral() else float(normalized)
    return {"capacity": record.capacity, "refill_rate_per_second": refill}


def _policy_response(record) -> dict[str, object]:
    return {
        "id": record.id,
        "owner_id": record.owner_id,
        "route_id": record.route_id,
        "algorithm": record.algorithm,
        "version": record.policy_version,
        "quota": _quota_payload(record),
    }


def _plan_response(record) -> dict[str, object]:
    return {
        "id": record.id,
        "name": record.name,
        "is_active": record.is_active,
        "scope": record.scope,
        "algorithm": record.algorithm,
        "version": record.policy_version,
        "quota": _quota_payload(record),
    }


def _tenant_response(record) -> dict[str, object]:
    return {"id": record.id, "name": record.name, "plan_id": record.plan_id, "status": record.status}


@router.get(
    "/plans",
    response_model=list[PlanResponse],
    dependencies=[Depends(require_admin)],
    responses={
        401: {"description": "Missing or invalid admin credential", "model": ErrorEnvelope},
        503: {"description": "Database unavailable", "model": ErrorEnvelope},
    },
)
async def list_plans(request: Request) -> list[dict[str, object]]:
    """List seeded plans read-only for operator and benchmark workflows."""
    repository = get_key_repository(request)
    try:
        plans = await repository.list_plans()
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database unavailable") from None
    return [_plan_response(plan) for plan in plans]


@router.post(
    "/tenants",
    status_code=201,
    response_model=TenantResponse,
    dependencies=[Depends(require_admin)],
    responses={
        401: {"description": "Missing or invalid admin credential", "model": ErrorEnvelope},
        404: {"description": "Plan not found", "model": ErrorEnvelope},
        422: {"description": "Invalid request", "model": ErrorEnvelope},
        503: {"description": "Database unavailable", "model": ErrorEnvelope},
    },
)
async def create_tenant(payload: TenantCreateRequest, request: Request) -> dict[str, object]:
    repository = get_key_repository(request)
    name = payload.name.strip()
    if not name:
        raise ApiError(422, "VALIDATION_ERROR", "Request validation failed")
    try:
        created = await repository.create_tenant(name=name, plan_id=payload.plan_id)
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database unavailable") from None
    except KeyConflictError:
        raise ApiError(404, "NOT_FOUND", "Plan not found") from None
    return _tenant_response(created)


@router.patch(
    "/tenants/{tenant_id}",
    response_model=TenantResponse,
    dependencies=[Depends(require_admin)],
    responses={
        401: {"description": "Missing or invalid admin credential", "model": ErrorEnvelope},
        404: {"description": "Tenant or plan not found", "model": ErrorEnvelope},
        422: {"description": "Invalid request", "model": ErrorEnvelope},
        503: {"description": "Database unavailable", "model": ErrorEnvelope},
    },
)
async def update_tenant(tenant_id: UUID, payload: TenantUpdateRequest, request: Request) -> dict[str, object]:
    repository = get_key_repository(request)
    if payload.name is None and payload.plan_id is None and payload.status is None:
        raise ApiError(422, "VALIDATION_ERROR", "Request validation failed")
    try:
        name = payload.name.strip() if payload.name is not None else None
        if name is not None and not name:
            raise ApiError(422, "VALIDATION_ERROR", "Request validation failed")
        updated = await repository.update_tenant(
            tenant_id,
            name=name,
            plan_id=payload.plan_id,
            status=payload.status,
        )
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database unavailable") from None
    except KeyConflictError:
        raise ApiError(404, "NOT_FOUND", "Plan not found") from None
    if updated is None:
        raise ApiError(404, "NOT_FOUND", "Tenant not found")
    return _tenant_response(updated)


def _validate_route_id_optional(route_id: str | None) -> str | None:
    if route_id is None:
        return None
    return validate_route_id(route_id)


@router.put(
    "/tenants/{tenant_id}/policy",
    response_model=PolicyResponse,
    dependencies=[Depends(require_admin)],
    responses={
        401: {"description": "Missing or invalid admin credential", "model": ErrorEnvelope},
        404: {"description": "Tenant not found", "model": ErrorEnvelope},
        422: {"description": "Invalid request", "model": ErrorEnvelope},
        503: {"description": "Database unavailable", "model": ErrorEnvelope},
    },
)
async def upsert_tenant_policy(tenant_id: UUID, payload: PolicyUpsertRequest, request: Request) -> dict[str, object]:
    repository = get_key_repository(request)
    route_id = _validate_route_id_optional(payload.route_id)
    body = payload.model_dump(exclude={"route_id"}, exclude_none=True)
    policy = normalize_policy_input(body, scope="tenant")
    try:
        record = await repository.upsert_tenant_policy_override(tenant_id=tenant_id, route_id=route_id, policy=policy)
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database unavailable") from None
    if record is None:
        raise ApiError(404, "NOT_FOUND", "Tenant not found")
    return _policy_response(record)


@router.delete(
    "/tenants/{tenant_id}/policy",
    status_code=204,
    dependencies=[Depends(require_admin)],
    responses={
        204: {"description": "Policy override deleted"},
        401: {"description": "Missing or invalid admin credential", "model": ErrorEnvelope},
        404: {"description": "Tenant or policy override not found", "model": ErrorEnvelope},
        422: {"description": "Invalid request", "model": ErrorEnvelope},
        503: {"description": "Database unavailable", "model": ErrorEnvelope},
    },
)
async def delete_tenant_policy(tenant_id: UUID, request: Request, route_id: str | None = None) -> Response:
    repository = get_key_repository(request)
    route_id = _validate_route_id_optional(route_id)
    try:
        tenant = await repository.get_tenant(tenant_id)
        if tenant is None:
            raise ApiError(404, "NOT_FOUND", "Tenant not found")
        deleted = await repository.delete_tenant_policy_override(tenant_id=tenant_id, route_id=route_id)
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database unavailable") from None
    if not deleted:
        raise ApiError(404, "NOT_FOUND", "Policy override not found")
    return Response(status_code=204)


@router.put(
    "/keys/{key_id}/policy",
    response_model=PolicyResponse,
    dependencies=[Depends(require_admin)],
    responses={
        401: {"description": "Missing or invalid admin credential", "model": ErrorEnvelope},
        404: {"description": "Key not found", "model": ErrorEnvelope},
        422: {"description": "Invalid request", "model": ErrorEnvelope},
        503: {"description": "Database unavailable", "model": ErrorEnvelope},
    },
)
async def upsert_key_policy(key_id: UUID, payload: PolicyUpsertRequest, request: Request) -> dict[str, object]:
    repository = get_key_repository(request)
    route_id = _validate_route_id_optional(payload.route_id)
    body = payload.model_dump(exclude={"route_id"}, exclude_none=True)
    policy = normalize_policy_input(body, scope="api_key")
    try:
        record = await repository.upsert_api_key_policy_override(key_id=key_id, route_id=route_id, policy=policy)
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database unavailable") from None
    if record is None:
        raise ApiError(404, "NOT_FOUND", "Key not found")
    return _policy_response(record)


@router.delete(
    "/keys/{key_id}/policy",
    status_code=204,
    dependencies=[Depends(require_admin)],
    responses={
        204: {"description": "Policy override deleted"},
        401: {"description": "Missing or invalid admin credential", "model": ErrorEnvelope},
        404: {"description": "Key or policy override not found", "model": ErrorEnvelope},
        422: {"description": "Invalid request", "model": ErrorEnvelope},
        503: {"description": "Database unavailable", "model": ErrorEnvelope},
    },
)
async def delete_key_policy(key_id: UUID, request: Request, route_id: str | None = None) -> Response:
    repository = get_key_repository(request)
    route_id = _validate_route_id_optional(route_id)
    try:
        owner = await repository.get_api_key_owner(key_id)
        if owner is None:
            raise ApiError(404, "NOT_FOUND", "Key not found")
        deleted = await repository.delete_api_key_policy_override(key_id=key_id, route_id=route_id)
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database unavailable") from None
    if not deleted:
        raise ApiError(404, "NOT_FOUND", "Policy override not found")
    return Response(status_code=204)


@router.get(
    "/tenants/{tenant_id}/effective-policy",
    dependencies=[Depends(require_admin)],
    responses={
        401: {"description": "Missing or invalid admin credential", "model": ErrorEnvelope},
        404: {"description": "Tenant or key not found", "model": ErrorEnvelope},
        422: {"description": "Invalid request", "model": ErrorEnvelope},
        503: {"description": "Database or policy unavailable", "model": ErrorEnvelope},
    },
)
async def get_effective_policy(
    tenant_id: UUID,
    request: Request,
    route_id: str,
    api_key_id: UUID | None = None,
) -> dict[str, object]:
    repository = get_key_repository(request)
    route_id = validate_route_id(route_id)
    try:
        if api_key_id is not None:
            owner = await repository.get_api_key_owner(api_key_id)
            if owner is None or owner[1] != tenant_id:
                raise ApiError(404, "NOT_FOUND", "Key not found")
        inputs = await repository.get_effective_policy_inputs(
            tenant_id=tenant_id, route_id=route_id, api_key_id=api_key_id
        )
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database unavailable") from None
    if inputs is None:
        raise ApiError(404, "NOT_FOUND", "Tenant not found")

    effective = resolve_effective_policy(
        plan=inputs.plan,
        tenant_override=inputs.tenant_override,
        tenant_route_override=inputs.tenant_route_override,
        api_key_override=inputs.api_key_override,
        api_key_route_override=inputs.api_key_route_override,
    )
    return effective.as_response(tenant_id=tenant_id, route_id=route_id, api_key_id=api_key_id)
