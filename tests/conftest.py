"""Shared test fixtures for M1 and API-key identity tests."""

from __future__ import annotations

import asyncio
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from ratelimit.api_keys import GeneratedApiKey, generate_api_key
from ratelimit.config import Settings
from ratelimit.main import create_app
from ratelimit.repositories import (
    IssuedKey,
    KeyAuthRecord,
    KeyConflictError,
    RepositoryUnavailableError,
)

if sys.platform == "win32":

    def pytest_asyncio_loop_factories(config, item):
        """Use a selector loop on Windows so psycopg async integration tests run."""
        return {"selector": asyncio.SelectorEventLoop}


class FakeRedis:
    def __init__(self, *, fail: bool = False):
        self.fail = fail

    async def eval(self, *args, **kwargs):
        if self.fail:
            raise RuntimeError('redis down')
        raise NotImplementedError('set fail or use real redis')


class FakeDependencies:
    """Stand-in for live PostgreSQL and Redis probes in unit tests."""

    def __init__(
        self,
        *,
        postgres: bool = True,
        redis: bool = True,
        raise_postgres: bool = False,
        raise_redis: bool = False,
        redis_client=None,
    ) -> None:
        self.postgres = postgres
        self.redis = redis
        self.raise_postgres = raise_postgres
        self.raise_redis = raise_redis
        self.calls = {"postgres": 0, "redis": 0}
        self.closed = False
        self.redis_client = redis_client or FakeRedis(fail=False)

    async def check_postgres(self) -> bool:
        self.calls["postgres"] += 1
        if self.raise_postgres:
            raise RuntimeError("probe failed for postgresql://user:leaked@hidden/db")
        return self.postgres

    async def check_redis(self) -> bool:
        self.calls["redis"] += 1
        if self.raise_redis:
            raise RuntimeError("probe failed for redis://:leaked@hidden:6379/0")
        return self.redis

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class StoredTenant:
    id: UUID
    name: str
    status: str
    plan_id: UUID


@dataclass
class StoredKey:
    id: UUID
    tenant_id: UUID
    key_prefix: str
    key_digest: bytes
    name: str
    status: str
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None = None


@dataclass
class StoredPlan:
    id: UUID
    name: str
    is_active: bool
    scope: str
    algorithm: str
    limit_value: int | None
    window_seconds: int | None
    capacity: int | None
    refill_rate_per_second: object | None
    policy_version: int = 1


@dataclass
class StoredOverride:
    id: UUID
    owner_id: UUID
    route_id: str | None
    algorithm: str
    limit_value: int | None
    window_seconds: int | None
    capacity: int | None
    refill_rate_per_second: object | None
    policy_version: int = 1


class InMemoryKeyRepository:
    """In-memory stand-in with the same contract as the SQL repository.

    Stores only a prefix and digest, never the plaintext key.
    """

    def __init__(self) -> None:
        self.plans: dict[UUID, StoredPlan] = {}
        self.tenants: dict[UUID, StoredTenant] = {}
        self.keys: dict[UUID, StoredKey] = {}
        self.tenant_overrides: dict[tuple[UUID, str | None], StoredOverride] = {}
        self.key_overrides: dict[tuple[UUID, str | None], StoredOverride] = {}
        self._prefix_index: dict[str, UUID] = {}
        self.tenant_lookups = 0
        self.auth_lookups = 0
        self.create_commits = 0
        self.revoke_commits = 0
        self.unavailable = False

    def seed_plan(self, name: str = "Test plan", **kwargs) -> UUID:
        plan_id = uuid.uuid4()
        defaults = dict(
            id=plan_id,
            name=name,
            is_active=True,
            scope="tenant",
            algorithm="fixed_window",
            limit_value=60,
            window_seconds=60,
            capacity=None,
            refill_rate_per_second=None,
            policy_version=1,
        )
        defaults.update(kwargs)
        self.plans[plan_id] = StoredPlan(**defaults)
        return plan_id

    def seed_tenant(self, name: str = "Test tenant", *, status: str = "active", plan_id: UUID | None = None) -> UUID:
        if plan_id is None:
            plan_id = self.seed_plan()
        tenant_id = uuid.uuid4()
        self.tenants[tenant_id] = StoredTenant(
            id=tenant_id,
            name=name,
            status=status,
            plan_id=plan_id,
        )
        return tenant_id

    def seed_key(
        self,
        tenant_id: UUID,
        *,
        generated: GeneratedApiKey | None = None,
        name: str = "seed key",
        status: str = "active",
        expires_at: datetime | None = None,
    ) -> tuple[StoredKey, GeneratedApiKey]:
        generated = generated or generate_api_key()
        key = StoredKey(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            key_prefix=generated.prefix,
            key_digest=generated.digest,
            name=name,
            status=status,
            created_at=datetime.now(timezone.utc),
            expires_at=expires_at,
        )
        self.keys[key.id] = key
        self._prefix_index[key.key_prefix] = key.id
        return key, generated

    def set_tenant_status(self, tenant_id: UUID, status: str) -> None:
        self.tenants[tenant_id].status = status

    def set_key_status(self, key_id: UUID, status: str) -> None:
        self.keys[key_id].status = status

    def set_key_expiry(self, key_id: UUID, expires_at: datetime | None) -> None:
        self.keys[key_id].expires_at = expires_at

    def _check_available(self) -> None:
        if self.unavailable:
            raise RepositoryUnavailableError

    async def tenant_exists(self, tenant_id: UUID) -> bool:
        self._check_available()
        self.tenant_lookups += 1
        return tenant_id in self.tenants

    async def get_tenant(self, tenant_id: UUID):
        self._check_available()
        from ratelimit.repositories import TenantRecord
        row = self.tenants.get(tenant_id)
        return TenantRecord(id=row.id, name=row.name, status=row.status, plan_id=row.plan_id) if row else None

    async def get_plan(self, plan_id: UUID):
        self._check_available()
        from ratelimit.repositories import PlanRecord
        row = self.plans.get(plan_id)
        if row is None:
            return None
        from decimal import Decimal
        return PlanRecord(id=row.id, name=row.name, is_active=row.is_active, scope=row.scope, algorithm=row.algorithm, limit_value=row.limit_value, window_seconds=row.window_seconds, capacity=row.capacity, refill_rate_per_second=Decimal(str(row.refill_rate_per_second)) if row.refill_rate_per_second is not None else None, policy_version=row.policy_version)

    async def list_plans(self):
        self._check_available()
        from decimal import Decimal
        from ratelimit.repositories import PlanRecord
        records = []
        for row in sorted(self.plans.values(), key=lambda item: item.name):
            records.append(
                PlanRecord(
                    id=row.id,
                    name=row.name,
                    is_active=row.is_active,
                    scope=row.scope,
                    algorithm=row.algorithm,
                    limit_value=row.limit_value,
                    window_seconds=row.window_seconds,
                    capacity=row.capacity,
                    refill_rate_per_second=(
                        Decimal(str(row.refill_rate_per_second))
                        if row.refill_rate_per_second is not None
                        else None
                    ),
                    policy_version=row.policy_version,
                )
            )
        return records

    async def create_tenant(self, *, name: str, plan_id: UUID):
        self._check_available()
        from ratelimit.repositories import KeyConflictError, TenantRecord
        plan = self.plans.get(plan_id)
        if plan is None or not plan.is_active:
            raise KeyConflictError
        tenant_id = uuid.uuid4()
        self.tenants[tenant_id] = StoredTenant(id=tenant_id, name=name, status="active", plan_id=plan_id)
        return TenantRecord(id=tenant_id, name=name, status="active", plan_id=plan_id)

    async def update_tenant(self, tenant_id: UUID, *, name: str | None = None, plan_id: UUID | None = None, status: str | None = None):
        self._check_available()
        from ratelimit.repositories import KeyConflictError, TenantRecord
        row = self.tenants.get(tenant_id)
        if row is None:
            return None
        if plan_id is not None:
            plan = self.plans.get(plan_id)
            if plan is None or not plan.is_active:
                raise KeyConflictError
            row.plan_id = plan_id
        if name is not None:
            row.name = name
        if status is not None:
            row.status = status
        return TenantRecord(id=row.id, name=row.name, status=row.status, plan_id=row.plan_id)

    async def get_api_key_owner(self, key_id: UUID):
        self._check_available()
        row = self.keys.get(key_id)
        return (row.id, row.tenant_id) if row else None

    def _override_record(self, row: StoredOverride):
        from ratelimit.repositories import OverrideRecord
        from decimal import Decimal
        return OverrideRecord(id=row.id, owner_id=row.owner_id, route_id=row.route_id, algorithm=row.algorithm, limit_value=row.limit_value, window_seconds=row.window_seconds, capacity=row.capacity, refill_rate_per_second=Decimal(str(row.refill_rate_per_second)) if row.refill_rate_per_second is not None else None, policy_version=row.policy_version)

    async def upsert_tenant_policy_override(self, *, tenant_id: UUID, route_id: str | None, policy: dict):
        self._check_available()
        if tenant_id not in self.tenants:
            return None
        key = (tenant_id, route_id)
        existing = self.tenant_overrides.get(key)
        if existing is None:
            row = StoredOverride(id=uuid.uuid4(), owner_id=tenant_id, route_id=route_id, policy_version=1, **policy)
            self.tenant_overrides[key] = row
        else:
            for k, v in policy.items():
                setattr(existing, k, v)
            existing.policy_version += 1
            row = existing
        return self._override_record(row)

    async def delete_tenant_policy_override(self, *, tenant_id: UUID, route_id: str | None) -> bool:
        self._check_available()
        return self.tenant_overrides.pop((tenant_id, route_id), None) is not None

    async def upsert_api_key_policy_override(self, *, key_id: UUID, route_id: str | None, policy: dict):
        self._check_available()
        if key_id not in self.keys:
            return None
        key = (key_id, route_id)
        existing = self.key_overrides.get(key)
        if existing is None:
            row = StoredOverride(id=uuid.uuid4(), owner_id=key_id, route_id=route_id, policy_version=1, **policy)
            self.key_overrides[key] = row
        else:
            for k, v in policy.items():
                setattr(existing, k, v)
            existing.policy_version += 1
            row = existing
        return self._override_record(row)

    async def delete_api_key_policy_override(self, *, key_id: UUID, route_id: str | None) -> bool:
        self._check_available()
        return self.key_overrides.pop((key_id, route_id), None) is not None

    async def get_effective_policy_inputs(self, *, tenant_id: UUID, route_id: str, api_key_id: UUID | None = None):
        self._check_available()
        from ratelimit.repositories import EffectivePolicyInputs, TenantRecord
        from ratelimit.policies import policy_record_from_row
        tenant = self.tenants.get(tenant_id)
        if tenant is None:
            return None
        plan = self.plans.get(tenant.plan_id)
        plan_record = policy_record_from_row(policy_id=plan.id, source="plan_default", scope=plan.scope, row=plan) if plan and plan.is_active else None
        tenant_default = self.tenant_overrides.get((tenant_id, None))
        tenant_route = self.tenant_overrides.get((tenant_id, route_id))
        key_default = self.key_overrides.get((api_key_id, None)) if api_key_id else None
        key_route = self.key_overrides.get((api_key_id, route_id)) if api_key_id else None
        return EffectivePolicyInputs(
            tenant=TenantRecord(id=tenant.id, name=tenant.name, status=tenant.status, plan_id=tenant.plan_id),
            plan=plan_record,
            tenant_override=policy_record_from_row(policy_id=tenant_default.id, source="tenant_override", scope="tenant", row=tenant_default) if tenant_default else None,
            tenant_route_override=policy_record_from_row(policy_id=tenant_route.id, source="tenant_route_override", scope="tenant", row=tenant_route) if tenant_route else None,
            api_key_override=policy_record_from_row(policy_id=key_default.id, source="api_key_override", scope="api_key", row=key_default) if key_default else None,
            api_key_route_override=policy_record_from_row(policy_id=key_route.id, source="api_key_route_override", scope="api_key", row=key_route) if key_route else None,
        )

    async def create_api_key(
        self,
        *,
        tenant_id: UUID,
        key_prefix: str,
        key_digest: bytes,
        name: str,
        expires_at: datetime | None,
    ) -> IssuedKey:
        self._check_available()
        if key_prefix in self._prefix_index:
            raise KeyConflictError
        if any(key.key_digest == key_digest for key in self.keys.values()):
            raise KeyConflictError
        if tenant_id not in self.tenants:
            raise KeyConflictError
        key_id = uuid.uuid4()
        key = StoredKey(
            id=key_id,
            tenant_id=tenant_id,
            key_prefix=key_prefix,
            key_digest=key_digest,
            name=name,
            status="active",
            created_at=datetime.now(timezone.utc),
            expires_at=expires_at,
        )
        self.keys[key_id] = key
        self._prefix_index[key_prefix] = key_id
        self.create_commits += 1
        return IssuedKey(id=key_id, prefix=key_prefix, status="active")

    async def revoke_api_key(self, key_id: UUID) -> bool:
        self._check_available()
        key = self.keys.get(key_id)
        if key is None:
            return False
        key.status = "revoked"
        self.revoke_commits += 1
        return True

    async def find_key_for_auth(self, key_prefix: str) -> KeyAuthRecord | None:
        self._check_available()
        self.auth_lookups += 1
        key_id = self._prefix_index.get(key_prefix)
        if key_id is None:
            return None
        key = self.keys[key_id]
        tenant = self.tenants[key.tenant_id]
        return KeyAuthRecord(
            key_id=key.id,
            tenant_id=key.tenant_id,
            key_prefix=key.key_prefix,
            key_digest=key.key_digest,
            key_status=key.status,
            expires_at=key.expires_at,
            tenant_status=tenant.status,
        )


@pytest.fixture
def settings() -> Settings:
    return Settings.from_env(
        {
            "APP_ENV": "test",
            "DATABASE_URL": "postgresql+psycopg://localhost/ratelimit_test",
            "REDIS_URL": "redis://localhost:6379/15",
            "ADMIN_API_KEY": "unit-test-admin-credential",
        }
    )


@pytest.fixture
def fake_factory() -> type[FakeDependencies]:
    return FakeDependencies


@pytest.fixture
def key_repository() -> InMemoryKeyRepository:
    return InMemoryKeyRepository()


@pytest.fixture
def app_factory(
    settings: Settings,
) -> Callable[..., FastAPI]:
    def _make(
        dependencies: FakeDependencies,
        key_repository: InMemoryKeyRepository | None = None,
    ) -> FastAPI:
        return create_app(
            settings,
            dependencies=dependencies,
            key_repository=key_repository or InMemoryKeyRepository(),
        )

    return _make


@pytest_asyncio.fixture
async def client(
    app_factory: Callable[..., FastAPI],
    fake_factory: type[FakeDependencies],
):
    dependencies = fake_factory()
    app = app_factory(dependencies)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client, dependencies
