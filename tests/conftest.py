"""Shared test fixtures for M1 and API-key identity tests."""

from __future__ import annotations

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


class FakeDependencies:
    """Stand-in for live PostgreSQL and Redis probes in unit tests."""

    def __init__(
        self,
        *,
        postgres: bool = True,
        redis: bool = True,
        raise_postgres: bool = False,
        raise_redis: bool = False,
    ) -> None:
        self.postgres = postgres
        self.redis = redis
        self.raise_postgres = raise_postgres
        self.raise_redis = raise_redis
        self.calls = {"postgres": 0, "redis": 0}
        self.closed = False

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


class InMemoryKeyRepository:
    """In-memory stand-in with the same contract as the SQL repository.

    Stores only a prefix and digest, never the plaintext key.
    """

    def __init__(self) -> None:
        self.tenants: dict[UUID, StoredTenant] = {}
        self.keys: dict[UUID, StoredKey] = {}
        self._prefix_index: dict[str, UUID] = {}
        self.tenant_lookups = 0
        self.auth_lookups = 0
        self.create_commits = 0
        self.revoke_commits = 0
        self.unavailable = False

    def seed_tenant(self, name: str = "Test tenant", *, status: str = "active") -> UUID:
        tenant_id = uuid.uuid4()
        self.tenants[tenant_id] = StoredTenant(
            id=tenant_id,
            name=name,
            status=status,
            plan_id=uuid.uuid4(),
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
