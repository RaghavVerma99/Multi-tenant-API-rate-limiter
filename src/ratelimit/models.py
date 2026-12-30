"""PostgreSQL models for the identity slice of the control plane."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Declarative base for all service tables."""


ALGORITHMS = ("fixed_window", "sliding_window_log", "token_bucket")
SCOPES = ("tenant", "api_key")
ROUTE_IDS = ("demo.resource", "demo.weighted", "usage.read")


class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    algorithm: Mapped[str] = mapped_column(String(32), nullable=False)
    limit_value: Mapped[int | None] = mapped_column(Integer, nullable=True)
    window_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    refill_rate_per_second: Mapped[float | None] = mapped_column(Numeric(12, 6), nullable=True)
    policy_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "char_length(btrim(name)) BETWEEN 1 AND 100",
            name="plans_name_bounded",
        ),
        CheckConstraint("scope IN ('tenant', 'api_key')", name="plans_scope_valid"),
        CheckConstraint(
            "algorithm IN ('fixed_window', 'sliding_window_log', 'token_bucket')",
            name="plans_algorithm_valid",
        ),
        CheckConstraint(
            "policy_version >= 1",
            name="plans_policy_version_positive",
        ),
        CheckConstraint(
            "("
            "algorithm IN ('fixed_window', 'sliding_window_log') "
            "AND limit_value BETWEEN 1 AND 100000 "
            "AND window_seconds BETWEEN 1 AND 86400 "
            "AND capacity IS NULL "
            "AND refill_rate_per_second IS NULL"
            ") OR ("
            "algorithm = 'token_bucket' "
            "AND limit_value IS NULL "
            "AND window_seconds IS NULL "
            "AND capacity BETWEEN 1 AND 100000 "
            "AND refill_rate_per_second > 0 "
            "AND refill_rate_per_second <= 100000"
            ")",
            name="plans_policy_shape_valid",
        ),
    )


Index("plans_name_lower_uidx", func.lower(Plan.name), unique=True)


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plans.id", ondelete="RESTRICT", name="tenants_plan_id_fkey"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "char_length(btrim(name)) BETWEEN 1 AND 100",
            name="tenants_name_bounded",
        ),
        CheckConstraint(
            "status IN ('active', 'suspended')",
            name="tenants_status_valid",
        ),
        Index("tenants_plan_id_idx", "plan_id"),
    )


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT", name="api_keys_tenant_id_fkey"),
        nullable=False,
    )
    key_prefix: Mapped[str] = mapped_column(Text, nullable=False)
    key_digest: Mapped[bytes] = mapped_column(LargeBinary(32), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "char_length(key_prefix) BETWEEN 8 AND 64 AND key_prefix = btrim(key_prefix)",
            name="api_keys_prefix_bounded",
        ),
        CheckConstraint(
            "octet_length(key_digest) = 32",
            name="api_keys_digest_is_32_bytes",
        ),
        CheckConstraint(
            "char_length(btrim(name)) BETWEEN 1 AND 100",
            name="api_keys_name_bounded",
        ),
        CheckConstraint(
            "status IN ('active', 'revoked')",
            name="api_keys_status_valid",
        ),
        CheckConstraint(
            "expires_at IS NULL OR expires_at > created_at",
            name="api_keys_expiry_after_creation",
        ),
        CheckConstraint(
            "last_used_at IS NULL OR last_used_at >= created_at",
            name="api_keys_last_used_after_creation",
        ),
        UniqueConstraint("key_prefix", name="api_keys_prefix_unique"),
        UniqueConstraint("key_digest", name="api_keys_digest_unique"),
        Index("api_keys_tenant_id_idx", "tenant_id"),
    )


class TenantPolicyOverride(Base):
    __tablename__ = "tenant_policy_overrides"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE", name="tenant_policy_overrides_tenant_id_fkey"),
        nullable=False,
    )
    route_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    algorithm: Mapped[str] = mapped_column(String(32), nullable=False)
    limit_value: Mapped[int | None] = mapped_column(Integer, nullable=True)
    window_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    refill_rate_per_second: Mapped[float | None] = mapped_column(Numeric(12, 6), nullable=True)
    policy_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "route_id IS NULL OR route_id IN ('demo.resource', 'demo.weighted', 'usage.read')",
            name="tenant_policy_overrides_route_valid",
        ),
        CheckConstraint(
            "algorithm IN ('fixed_window', 'sliding_window_log', 'token_bucket')",
            name="tenant_policy_overrides_algorithm_valid",
        ),
        CheckConstraint("policy_version >= 1", name="tenant_policy_overrides_version_positive"),
        CheckConstraint(
            "("
            "algorithm IN ('fixed_window', 'sliding_window_log') "
            "AND limit_value BETWEEN 1 AND 100000 "
            "AND window_seconds BETWEEN 1 AND 86400 "
            "AND capacity IS NULL "
            "AND refill_rate_per_second IS NULL"
            ") OR ("
            "algorithm = 'token_bucket' "
            "AND limit_value IS NULL "
            "AND window_seconds IS NULL "
            "AND capacity BETWEEN 1 AND 100000 "
            "AND refill_rate_per_second > 0 "
            "AND refill_rate_per_second <= 100000"
            ")",
            name="tenant_policy_overrides_shape_valid",
        ),
        Index("tenant_policy_overrides_tenant_id_idx", "tenant_id"),
        Index(
            "tenant_policy_overrides_tenant_route_uidx",
            "tenant_id",
            "route_id",
            unique=True,
            postgresql_where=text("route_id IS NOT NULL"),
        ),
        Index(
            "tenant_policy_overrides_tenant_default_uidx",
            "tenant_id",
            unique=True,
            postgresql_where=text("route_id IS NULL"),
        ),
    )


class ApiKeyPolicyOverride(Base):
    __tablename__ = "api_key_policy_overrides"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    api_key_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("api_keys.id", ondelete="CASCADE", name="api_key_policy_overrides_api_key_id_fkey"),
        nullable=False,
    )
    route_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    algorithm: Mapped[str] = mapped_column(String(32), nullable=False)
    limit_value: Mapped[int | None] = mapped_column(Integer, nullable=True)
    window_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    refill_rate_per_second: Mapped[float | None] = mapped_column(Numeric(12, 6), nullable=True)
    policy_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "route_id IS NULL OR route_id IN ('demo.resource', 'demo.weighted', 'usage.read')",
            name="api_key_policy_overrides_route_valid",
        ),
        CheckConstraint(
            "algorithm IN ('fixed_window', 'sliding_window_log', 'token_bucket')",
            name="api_key_policy_overrides_algorithm_valid",
        ),
        CheckConstraint("policy_version >= 1", name="api_key_policy_overrides_version_positive"),
        CheckConstraint(
            "("
            "algorithm IN ('fixed_window', 'sliding_window_log') "
            "AND limit_value BETWEEN 1 AND 100000 "
            "AND window_seconds BETWEEN 1 AND 86400 "
            "AND capacity IS NULL "
            "AND refill_rate_per_second IS NULL"
            ") OR ("
            "algorithm = 'token_bucket' "
            "AND limit_value IS NULL "
            "AND window_seconds IS NULL "
            "AND capacity BETWEEN 1 AND 100000 "
            "AND refill_rate_per_second > 0 "
            "AND refill_rate_per_second <= 100000"
            ")",
            name="api_key_policy_overrides_shape_valid",
        ),
        Index("api_key_policy_overrides_api_key_id_idx", "api_key_id"),
        Index(
            "api_key_policy_overrides_key_route_uidx",
            "api_key_id",
            "route_id",
            unique=True,
            postgresql_where=text("route_id IS NOT NULL"),
        ),
        Index(
            "api_key_policy_overrides_key_default_uidx",
            "api_key_id",
            unique=True,
            postgresql_where=text("route_id IS NULL"),
        ),
    )
