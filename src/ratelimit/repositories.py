"""Repository boundary for API-key persistence and authentication lookups."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models import ApiKey, Tenant


class KeyConflictError(Exception):
    """Raised when key prefix/digest uniqueness collides."""


class RepositoryUnavailableError(Exception):
    """Raised when PostgreSQL cannot complete a repository operation."""


@dataclass(frozen=True)
class IssuedKey:
    id: UUID
    prefix: str
    status: str


@dataclass(frozen=True)
class KeyAuthRecord:
    key_id: UUID
    tenant_id: UUID
    key_prefix: str
    key_digest: bytes = field(repr=False)
    key_status: str = "active"
    expires_at: datetime | None = None
    tenant_status: str = "active"


class KeyRepository(Protocol):
    async def tenant_exists(self, tenant_id: UUID) -> bool: ...

    async def create_api_key(
        self,
        *,
        tenant_id: UUID,
        key_prefix: str,
        key_digest: bytes,
        name: str,
        expires_at: datetime | None,
    ) -> IssuedKey: ...

    async def revoke_api_key(self, key_id: UUID) -> bool: ...

    async def find_key_for_auth(self, key_prefix: str) -> KeyAuthRecord | None: ...


class SqlAlchemyKeyRepository:
    """PostgreSQL-backed repository; every auth check reads the current row."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def tenant_exists(self, tenant_id: UUID) -> bool:
        try:
            async with self._session_factory() as session:
                result = await session.scalar(
                    select(Tenant.id).where(Tenant.id == tenant_id)
                )
                return result is not None
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def create_api_key(
        self,
        *,
        tenant_id: UUID,
        key_prefix: str,
        key_digest: bytes,
        name: str,
        expires_at: datetime | None,
    ) -> IssuedKey:
        key_id = uuid.uuid4()
        try:
            async with self._session_factory() as session:
                session.add(
                    ApiKey(
                        id=key_id,
                        tenant_id=tenant_id,
                        key_prefix=key_prefix,
                        key_digest=key_digest,
                        name=name,
                        status="active",
                        expires_at=expires_at,
                    )
                )
                await session.commit()
                return IssuedKey(id=key_id, prefix=key_prefix, status="active")
        except IntegrityError:
            raise KeyConflictError from None
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def revoke_api_key(self, key_id: UUID) -> bool:
        try:
            async with self._session_factory() as session:
                result = await session.execute(
                    update(ApiKey)
                    .where(ApiKey.id == key_id)
                    .values(status="revoked")
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def find_key_for_auth(self, key_prefix: str) -> KeyAuthRecord | None:
        try:
            async with self._session_factory() as session:
                result = await session.execute(
                    select(
                        ApiKey.id,
                        ApiKey.tenant_id,
                        ApiKey.key_prefix,
                        ApiKey.key_digest,
                        ApiKey.status,
                        ApiKey.expires_at,
                        Tenant.status,
                    )
                    .join(Tenant, Tenant.id == ApiKey.tenant_id)
                    .where(ApiKey.key_prefix == key_prefix)
                )
                row = result.first()
                if row is None:
                    return None
                return KeyAuthRecord(
                    key_id=row[0],
                    tenant_id=row[1],
                    key_prefix=row[2],
                    key_digest=bytes(row[3]),
                    key_status=row[4],
                    expires_at=row[5],
                    tenant_status=row[6],
                )
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None
