"""Repository boundary for control-plane persistence and auth lookups."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models import ApiKey, ApiKeyPolicyOverride, Plan, Tenant, TenantPolicyOverride
from .policies import PolicyRecord, policy_record_from_row


class KeyConflictError(Exception):
    """Raised when a uniqueness or FK constraint collides."""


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


@dataclass(frozen=True)
class PlanRecord:
    id: UUID
    name: str
    is_active: bool
    scope: str
    algorithm: str
    limit_value: int | None
    window_seconds: int | None
    capacity: int | None
    refill_rate_per_second: Decimal | None
    policy_version: int


@dataclass(frozen=True)
class TenantRecord:
    id: UUID
    name: str
    status: str
    plan_id: UUID


@dataclass(frozen=True)
class OverrideRecord:
    id: UUID
    owner_id: UUID
    route_id: str | None
    algorithm: str
    limit_value: int | None
    window_seconds: int | None
    capacity: int | None
    refill_rate_per_second: Decimal | None
    policy_version: int


@dataclass(frozen=True)
class EffectivePolicyInputs:
    tenant: TenantRecord
    plan: PolicyRecord | None
    tenant_override: PolicyRecord | None
    tenant_route_override: PolicyRecord | None
    api_key_override: PolicyRecord | None
    api_key_route_override: PolicyRecord | None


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


def _plan_record(row: Any) -> PlanRecord:
    return PlanRecord(
        id=row.id,
        name=row.name,
        is_active=row.is_active,
        scope=row.scope,
        algorithm=row.algorithm,
        limit_value=row.limit_value,
        window_seconds=row.window_seconds,
        capacity=row.capacity,
        refill_rate_per_second=(
            Decimal(str(row.refill_rate_per_second)) if row.refill_rate_per_second is not None else None
        ),
        policy_version=row.policy_version,
    )


def _tenant_record(row: Any) -> TenantRecord:
    return TenantRecord(id=row.id, name=row.name, status=row.status, plan_id=row.plan_id)


def _override_record(row: Any, owner_field: str) -> OverrideRecord:
    owner_id = getattr(row, owner_field)
    return OverrideRecord(
        id=row.id,
        owner_id=owner_id,
        route_id=row.route_id,
        algorithm=row.algorithm,
        limit_value=row.limit_value,
        window_seconds=row.window_seconds,
        capacity=row.capacity,
        refill_rate_per_second=(
            Decimal(str(row.refill_rate_per_second)) if row.refill_rate_per_second is not None else None
        ),
        policy_version=row.policy_version,
    )


class SqlAlchemyKeyRepository:
    """PostgreSQL-backed repository; every auth check reads the current row."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def tenant_exists(self, tenant_id: UUID) -> bool:
        try:
            async with self._session_factory() as session:
                result = await session.scalar(select(Tenant.id).where(Tenant.id == tenant_id))
                return result is not None
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def get_tenant(self, tenant_id: UUID) -> TenantRecord | None:
        try:
            async with self._session_factory() as session:
                row = await session.scalar(select(Tenant).where(Tenant.id == tenant_id))
                return _tenant_record(row) if row else None
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def get_plan(self, plan_id: UUID) -> PlanRecord | None:
        try:
            async with self._session_factory() as session:
                row = await session.scalar(select(Plan).where(Plan.id == plan_id))
                return _plan_record(row) if row else None
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def list_plans(self) -> list[PlanRecord]:
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(select(Plan).order_by(Plan.name))
                ).scalars().all()
                return [_plan_record(row) for row in rows]
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def create_tenant(self, *, name: str, plan_id: UUID) -> TenantRecord:
        try:
            async with self._session_factory() as session:
                plan = await session.scalar(select(Plan.id).where(Plan.id == plan_id, Plan.is_active.is_(True)))
                if plan is None:
                    raise KeyConflictError
                row = Tenant(id=uuid.uuid4(), name=name, status="active", plan_id=plan_id)
                session.add(row)
                await session.commit()
                await session.refresh(row)
                return _tenant_record(row)
        except KeyConflictError:
            raise
        except IntegrityError:
            raise KeyConflictError from None
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def update_tenant(
        self,
        tenant_id: UUID,
        *,
        name: str | None = None,
        plan_id: UUID | None = None,
        status: str | None = None,
    ) -> TenantRecord | None:
        try:
            async with self._session_factory() as session:
                row = await session.scalar(select(Tenant).where(Tenant.id == tenant_id))
                if row is None:
                    return None
                if plan_id is not None:
                    plan = await session.scalar(select(Plan.id).where(Plan.id == plan_id, Plan.is_active.is_(True)))
                    if plan is None:
                        raise KeyConflictError
                    row.plan_id = plan_id
                if name is not None:
                    row.name = name
                if status is not None:
                    row.status = status
                row.updated_at = datetime.now(timezone.utc)
                await session.commit()
                await session.refresh(row)
                return _tenant_record(row)
        except KeyConflictError:
            raise
        except IntegrityError:
            raise KeyConflictError from None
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
                    update(ApiKey).where(ApiKey.id == key_id).values(status="revoked")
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

    async def get_api_key_owner(self, key_id: UUID) -> tuple[UUID, UUID] | None:
        try:
            async with self._session_factory() as session:
                row = await session.execute(select(ApiKey.id, ApiKey.tenant_id).where(ApiKey.id == key_id))
                found = row.first()
                return (found[0], found[1]) if found else None
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def upsert_tenant_policy_override(
        self, *, tenant_id: UUID, route_id: str | None, policy: dict[str, Any]
    ) -> OverrideRecord | None:
        try:
            async with self._session_factory() as session:
                tenant = await session.scalar(select(Tenant.id).where(Tenant.id == tenant_id))
                if tenant is None:
                    return None
                stmt = select(TenantPolicyOverride).where(
                    TenantPolicyOverride.tenant_id == tenant_id,
                    TenantPolicyOverride.route_id.is_(route_id) if route_id is None else TenantPolicyOverride.route_id == route_id,
                )
                row = await session.scalar(stmt)
                if row is None:
                    row = TenantPolicyOverride(id=uuid.uuid4(), tenant_id=tenant_id, route_id=route_id, **policy)
                    session.add(row)
                else:
                    for key, value in policy.items():
                        setattr(row, key, value)
                    row.policy_version = int(row.policy_version) + 1
                    row.updated_at = datetime.now(timezone.utc)
                await session.commit()
                await session.refresh(row)
                return _override_record(row, "tenant_id")
        except IntegrityError:
            raise KeyConflictError from None
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def delete_tenant_policy_override(self, *, tenant_id: UUID, route_id: str | None) -> bool:
        try:
            async with self._session_factory() as session:
                stmt = delete(TenantPolicyOverride).where(
                    TenantPolicyOverride.tenant_id == tenant_id,
                    TenantPolicyOverride.route_id.is_(route_id) if route_id is None else TenantPolicyOverride.route_id == route_id,
                )
                result = await session.execute(stmt)
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def upsert_api_key_policy_override(
        self, *, key_id: UUID, route_id: str | None, policy: dict[str, Any]
    ) -> OverrideRecord | None:
        try:
            async with self._session_factory() as session:
                key = await session.scalar(select(ApiKey.id).where(ApiKey.id == key_id))
                if key is None:
                    return None
                stmt = select(ApiKeyPolicyOverride).where(
                    ApiKeyPolicyOverride.api_key_id == key_id,
                    ApiKeyPolicyOverride.route_id.is_(route_id) if route_id is None else ApiKeyPolicyOverride.route_id == route_id,
                )
                row = await session.scalar(stmt)
                if row is None:
                    row = ApiKeyPolicyOverride(id=uuid.uuid4(), api_key_id=key_id, route_id=route_id, **policy)
                    session.add(row)
                else:
                    for key_name, value in policy.items():
                        setattr(row, key_name, value)
                    row.policy_version = int(row.policy_version) + 1
                    row.updated_at = datetime.now(timezone.utc)
                await session.commit()
                await session.refresh(row)
                return _override_record(row, "api_key_id")
        except IntegrityError:
            raise KeyConflictError from None
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def delete_api_key_policy_override(self, *, key_id: UUID, route_id: str | None) -> bool:
        try:
            async with self._session_factory() as session:
                stmt = delete(ApiKeyPolicyOverride).where(
                    ApiKeyPolicyOverride.api_key_id == key_id,
                    ApiKeyPolicyOverride.route_id.is_(route_id) if route_id is None else ApiKeyPolicyOverride.route_id == route_id,
                )
                result = await session.execute(stmt)
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None

    async def get_effective_policy_inputs(
        self, *, tenant_id: UUID, route_id: str, api_key_id: UUID | None = None
    ) -> EffectivePolicyInputs | None:
        try:
            async with self._session_factory() as session:
                tenant = await session.scalar(select(Tenant).where(Tenant.id == tenant_id))
                if tenant is None:
                    return None

                plan = await session.scalar(select(Plan).where(Plan.id == tenant.plan_id))
                plan_record = (
                    policy_record_from_row(policy_id=plan.id, source="plan_default", scope=plan.scope, row=plan)
                    if plan is not None and plan.is_active
                    else None
                )

                tenant_overrides = (
                    await session.execute(
                        select(TenantPolicyOverride).where(
                            TenantPolicyOverride.tenant_id == tenant_id,
                            TenantPolicyOverride.route_id.in_([route_id]) | TenantPolicyOverride.route_id.is_(None),
                        )
                    )
                ).scalars().all()
                tenant_default = next((o for o in tenant_overrides if o.route_id is None), None)
                tenant_route = next((o for o in tenant_overrides if o.route_id == route_id), None)

                key_default = None
                key_route = None
                if api_key_id is not None:
                    key_overrides = (
                        await session.execute(
                            select(ApiKeyPolicyOverride).where(
                                ApiKeyPolicyOverride.api_key_id == api_key_id,
                                ApiKeyPolicyOverride.route_id.in_([route_id]) | ApiKeyPolicyOverride.route_id.is_(None),
                            )
                        )
                    ).scalars().all()
                    key_default = next((o for o in key_overrides if o.route_id is None), None)
                    key_route = next((o for o in key_overrides if o.route_id == route_id), None)

                return EffectivePolicyInputs(
                    tenant=_tenant_record(tenant),
                    plan=plan_record,
                    tenant_override=(
                        policy_record_from_row(policy_id=tenant_default.id, source="tenant_override", scope="tenant", row=tenant_default)
                        if tenant_default else None
                    ),
                    tenant_route_override=(
                        policy_record_from_row(policy_id=tenant_route.id, source="tenant_route_override", scope="tenant", row=tenant_route)
                        if tenant_route else None
                    ),
                    api_key_override=(
                        policy_record_from_row(policy_id=key_default.id, source="api_key_override", scope="api_key", row=key_default)
                        if key_default else None
                    ),
                    api_key_route_override=(
                        policy_record_from_row(policy_id=key_route.id, source="api_key_route_override", scope="api_key", row=key_route)
                        if key_route else None
                    ),
                )
        except SQLAlchemyError:
            raise RepositoryUnavailableError from None
