"""Admin API-key issuance and revocation endpoints."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..auth import issue_api_key, require_admin
from ..errors import ApiError
from ..repositories import KeyRepository, RepositoryUnavailableError

router = APIRouter(prefix="/admin/v1")

_DATABASE_UNAVAILABLE_MESSAGE = "Database unavailable"


class IssueKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="default", min_length=1, max_length=100)
    expires_at: datetime | None = None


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
        401: {"description": "Missing or invalid admin credential"},
        404: {"description": "Tenant not found"},
        503: {"description": "Database unavailable"},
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
        401: {"description": "Missing or invalid admin credential"},
        404: {"description": "Key not found"},
        503: {"description": "Database unavailable"},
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
