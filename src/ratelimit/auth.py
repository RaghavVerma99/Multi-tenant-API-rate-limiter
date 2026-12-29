"""Admin and tenant API-key authentication dependencies."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from .api_keys import (
    GeneratedApiKey,
    generate_api_key,
    parse_api_key,
    verify_api_key_digest,
)
from .errors import ApiError
from .repositories import (
    IssuedKey,
    KeyConflictError,
    KeyRepository,
    RepositoryUnavailableError,
)

_bearer_scheme = HTTPBearer(auto_error=False, scheme_name="AdminBearer")
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

_UNAUTHORIZED_MESSAGE = "Invalid or missing credential"
_DATABASE_UNAVAILABLE_MESSAGE = "Database unavailable"


@dataclass(frozen=True)
class AuthenticatedKey:
    """Safe identity derived from a verified API key."""

    key_id: UUID
    tenant_id: UUID


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def require_admin(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> None:
    """Require the single environment-configured admin bearer credential."""
    expected = request.app.state.settings.admin_api_key
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise ApiError(401, "UNAUTHORIZED", _UNAUTHORIZED_MESSAGE)

    provided = credentials.credentials.encode("utf-8")
    if not hmac.compare_digest(provided, expected.encode("utf-8")):
        raise ApiError(401, "UNAUTHORIZED", _UNAUTHORIZED_MESSAGE)


async def authenticate_api_key(
    raw_key: str | None,
    repository: KeyRepository,
    *,
    now: datetime | None = None,
) -> AuthenticatedKey:
    """Verify a presented key against the current database row on every call."""
    parsed = parse_api_key(raw_key)
    if parsed is None:
        raise ApiError(401, "UNAUTHORIZED", _UNAUTHORIZED_MESSAGE)

    prefix, full_key = parsed
    try:
        record = await repository.find_key_for_auth(prefix)
    except RepositoryUnavailableError:
        raise ApiError(503, "SERVICE_UNAVAILABLE", _DATABASE_UNAVAILABLE_MESSAGE) from None

    if record is None:
        raise ApiError(401, "UNAUTHORIZED", _UNAUTHORIZED_MESSAGE)
    if not verify_api_key_digest(full_key, record.key_digest):
        raise ApiError(401, "UNAUTHORIZED", _UNAUTHORIZED_MESSAGE)
    if record.key_status != "active":
        raise ApiError(401, "UNAUTHORIZED", _UNAUTHORIZED_MESSAGE)

    current_time = now or datetime.now(timezone.utc)
    if record.expires_at is not None and _utc(record.expires_at) <= current_time:
        raise ApiError(401, "UNAUTHORIZED", _UNAUTHORIZED_MESSAGE)

    if record.tenant_status != "active":
        raise ApiError(403, "TENANT_SUSPENDED", "Tenant is suspended")

    return AuthenticatedKey(key_id=record.key_id, tenant_id=record.tenant_id)


async def get_authenticated_key(
    request: Request,
    raw_key: str | None = Depends(_api_key_header),
) -> AuthenticatedKey:
    """FastAPI dependency for protected tenant routes; checks PostgreSQL each call."""
    repository: KeyRepository | None = getattr(request.app.state, "key_repository", None)
    if repository is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", _DATABASE_UNAVAILABLE_MESSAGE)
    return await authenticate_api_key(raw_key, repository)


async def issue_api_key(
    repository: KeyRepository,
    *,
    tenant_id: UUID,
    name: str,
    expires_at: datetime | None,
    key_factory: Callable[[], GeneratedApiKey] = generate_api_key,
    max_attempts: int = 3,
) -> tuple[IssuedKey, GeneratedApiKey]:
    """Generate and persist a key, retrying the tiny chance of a uniqueness collision."""
    for _ in range(max_attempts):
        generated = key_factory()
        try:
            record = await repository.create_api_key(
                tenant_id=tenant_id,
                key_prefix=generated.prefix,
                key_digest=generated.digest,
                name=name,
                expires_at=expires_at,
            )
            return record, generated
        except KeyConflictError:
            continue
        except RepositoryUnavailableError:
            raise ApiError(503, "SERVICE_UNAVAILABLE", _DATABASE_UNAVAILABLE_MESSAGE) from None

    raise ApiError(500, "KEY_GENERATION_FAILED", "Unable to allocate a unique API key")
