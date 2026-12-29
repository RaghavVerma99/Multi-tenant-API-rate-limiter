"""Static schema/model contract checks for the identity slice."""

from __future__ import annotations

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from ratelimit.models import ApiKey, Base, Plan, Tenant


def test_identity_tables_cover_only_plans_tenants_and_api_keys() -> None:
    assert set(Base.metadata.tables) == {"plans", "tenants", "api_keys"}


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
    unique_names = {
        constraint.name
        for constraint in ApiKey.__table__.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }
    assert unique_names == {"api_keys_prefix_unique", "api_keys_digest_unique"}


def test_identity_models_compile_for_postgresql() -> None:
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
