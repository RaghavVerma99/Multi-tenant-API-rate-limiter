"""Optional live PostgreSQL test for API-key issuance, authentication, and revocation."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import delete, select, update

from ratelimit.api_keys import digest_api_key
from ratelimit.auth import AuthenticatedKey, get_authenticated_key
from ratelimit.config import Settings
from ratelimit.db import Database
from ratelimit.main import create_app
from ratelimit.models import ApiKey, Plan, Tenant
from ratelimit.repositories import SqlAlchemyKeyRepository

pytestmark = pytest.mark.integration


class _NoopDependencies:
    async def check_postgres(self) -> bool:
        return True

    async def check_redis(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


def _require_live_postgres() -> None:
    if os.environ.get("RUN_INTEGRATION") != "1":
        pytest.skip(
            "set RUN_INTEGRATION=1 with local PostgreSQL and Redis running to run"
        )


async def test_issue_authenticate_revoke_against_postgres() -> None:
    _require_live_postgres()
    settings = Settings.from_env()
    database = Database(settings.database_url)
    repository = SqlAlchemyKeyRepository(database.session_factory)

    suffix = uuid.uuid4().hex[:10]
    plan_id = uuid.uuid4()
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    suspended_tenant = uuid.uuid4()
    tenant_ids = [tenant_a, tenant_b, suspended_tenant]

    try:
        await database.create_schema()
        async with database.session_factory() as session:
            session.add(
                Plan(
                    id=plan_id,
                    name=f"it-plan-{suffix}",
                    is_active=True,
                    scope="tenant",
                    algorithm="fixed_window",
                    limit_value=60,
                    window_seconds=60,
                )
            )
            await session.flush()
            session.add_all(
                [
                    Tenant(id=tenant_a, name="Tenant A", status="active", plan_id=plan_id),
                    Tenant(id=tenant_b, name="Tenant B", status="active", plan_id=plan_id),
                    Tenant(
                        id=suspended_tenant,
                        name="Suspended tenant",
                        status="suspended",
                        plan_id=plan_id,
                    ),
                ]
            )
            await session.commit()

        app = create_app(
            settings,
            dependencies=_NoopDependencies(),
            key_repository=repository,
        )

        @app.get("/_test/whoami")
        async def whoami(
            identity: AuthenticatedKey = Depends(get_authenticated_key),
        ) -> dict[str, str]:
            return {
                "tenant_id": str(identity.tenant_id),
                "key_id": str(identity.key_id),
            }

        admin_headers = {"Authorization": f"Bearer {settings.admin_api_key}"}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as api_client:
            issue_a = await api_client.post(
                f"/admin/v1/tenants/{tenant_a}/keys",
                headers=admin_headers,
                json={"name": "Tenant A key"},
            )
            assert issue_a.status_code == 201
            body_a = issue_a.json()
            key_a_id = uuid.UUID(body_a["id"])

            async with database.session_factory() as session:
                row = (
                    await session.execute(select(ApiKey).where(ApiKey.id == key_a_id))
                ).scalar_one()
                assert row.tenant_id == tenant_a
                assert row.key_prefix == body_a["prefix"]
                assert bytes(row.key_digest) == digest_api_key(body_a["secret"])
                assert body_a["secret"] not in " ".join(
                    [row.key_prefix, row.name, row.status]
                )

            valid_a = await api_client.get(
                "/_test/whoami",
                headers={"X-API-Key": body_a["secret"]},
            )
            assert valid_a.status_code == 200
            assert valid_a.json() == {
                "tenant_id": str(tenant_a),
                "key_id": body_a["id"],
            }

            invalid = await api_client.get(
                "/_test/whoami",
                headers={"X-API-Key": f"{body_a['prefix']}.{'z' * 43}"},
            )
            assert invalid.status_code == 401

            issue_b = await api_client.post(
                f"/admin/v1/tenants/{tenant_b}/keys",
                headers=admin_headers,
                json={"name": "Tenant A key"},
            )
            assert issue_b.status_code == 201
            body_b = issue_b.json()
            valid_b = await api_client.get(
                "/_test/whoami",
                headers={"X-API-Key": body_b["secret"]},
            )
            assert valid_b.status_code == 200
            assert valid_b.json()["tenant_id"] == str(tenant_b)

            issue_suspended = await api_client.post(
                f"/admin/v1/tenants/{suspended_tenant}/keys",
                headers=admin_headers,
            )
            assert issue_suspended.status_code == 201
            suspended_response = await api_client.get(
                "/_test/whoami",
                headers={"X-API-Key": issue_suspended.json()["secret"]},
            )
            assert suspended_response.status_code == 403

            issue_expired = await api_client.post(
                f"/admin/v1/tenants/{tenant_a}/keys",
                headers=admin_headers,
                json={"name": "Expired key"},
            )
            assert issue_expired.status_code == 201
            expired_id = uuid.UUID(issue_expired.json()["id"])
            now = datetime.now(timezone.utc)
            async with database.session_factory() as session:
                await session.execute(
                    update(ApiKey)
                    .where(ApiKey.id == expired_id)
                    .values(
                        created_at=now - timedelta(hours=1),
                        expires_at=now - timedelta(seconds=1),
                    )
                )
                await session.commit()
            expired_response = await api_client.get(
                "/_test/whoami",
                headers={"X-API-Key": issue_expired.json()["secret"]},
            )
            assert expired_response.status_code == 401

            revoke_b = await api_client.delete(
                f"/admin/v1/keys/{body_b['id']}",
                headers=admin_headers,
            )
            assert revoke_b.status_code == 204
            after_revoke_b = await api_client.get(
                "/_test/whoami",
                headers={"X-API-Key": body_b["secret"]},
            )
            still_valid_a = await api_client.get(
                "/_test/whoami",
                headers={"X-API-Key": body_a["secret"]},
            )
            assert after_revoke_b.status_code == 401
            assert still_valid_a.status_code == 200
            assert still_valid_a.json()["tenant_id"] == str(tenant_a)
    finally:
        async with database.session_factory() as session:
            await session.execute(delete(ApiKey).where(ApiKey.tenant_id.in_(tenant_ids)))
            await session.execute(delete(Tenant).where(Tenant.id.in_(tenant_ids)))
            await session.execute(delete(Plan).where(Plan.id == plan_id))
            await session.commit()
        await database.dispose()
