"""Static schema/model contract checks for control-plane tables."""

from __future__ import annotations

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from ratelimit.models import ApiKey, ApiKeyPolicyOverride, Base, Plan, Tenant, TenantPolicyOverride


def test_control_plane_tables_are_present() -> None:
    assert set(Base.metadata.tables) == {
        "plans",
        "tenants",
        "api_keys",
        "tenant_policy_overrides",
        "api_key_policy_overrides",
    }


def test_api_keys_has_no_plaintext_secret_column() -> None:
    columns = set(ApiKey.__table__.columns.keys())

    assert columns == {
        "id",
        "tenant_id",
        "key_prefix",
        "key_digest",
        "name",
        "status",
        "created_at",
        "expires_at",
        "last_used_at",
    }
    assert "secret" not in columns
    assert "plaintext" not in columns
    assert "key" not in columns
    assert ApiKey.__table__.c.key_digest.type.length == 32


def test_identity_tables_have_expected_foreign_keys_and_uniques() -> None:
    assert {fk.target_fullname for fk in Tenant.__table__.foreign_keys} == {"plans.id"}
    assert {fk.target_fullname for fk in ApiKey.__table__.foreign_keys} == {"tenants.id"}
    assert {fk.target_fullname for fk in TenantPolicyOverride.__table__.foreign_keys} == {
        "tenants.id"
    }
    assert {fk.target_fullname for fk in ApiKeyPolicyOverride.__table__.foreign_keys} == {
        "api_keys.id"
    }
    unique_names = {
        constraint.name
        for constraint in ApiKey.__table__.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }
    assert unique_names == {"api_keys_prefix_unique", "api_keys_digest_unique"}


def test_control_plane_models_compile_for_postgresql() -> None:
    dialect = postgresql.dialect()

    for table in Base.metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=dialect))
        assert "CREATE TABLE" in ddl
        assert table.name in ddl

    plan_name_index = next(
        index for index in Plan.__table__.indexes if index.name == "plans_name_lower_uidx"
    )
    index_ddl = str(CreateIndex(plan_name_index).compile(dialect=dialect))
    assert "UNIQUE INDEX plans_name_lower_uidx" in index_ddl
    assert "lower(name)" in index_ddl


def test_plan_and_override_policy_columns_exist() -> None:
    plan_columns = set(Plan.__table__.columns.keys())
    for column in {
        "scope",
        "algorithm",
        "limit_value",
        "window_seconds",
        "capacity",
        "refill_rate_per_second",
        "policy_version",
    }:
        assert column in plan_columns

    tenant_override_columns = set(TenantPolicyOverride.__table__.columns.keys())
    key_override_columns = set(ApiKeyPolicyOverride.__table__.columns.keys())
    for columns in (tenant_override_columns, key_override_columns):
        for column in {
            "route_id",
            "algorithm",
            "limit_value",
            "window_seconds",
            "capacity",
            "refill_rate_per_second",
            "policy_version",
        }:
            assert column in columns
