"""
Admin User Management (/users) and Audit Log Inspection (/audit-logs) Tests.
Verifies role.manage RBAC, cross-tenant barriers, zero-lag deactivation,
and immutable audit trail recording across user, role, and KB mutations.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete

from app.core.database import async_session_factory, set_db_tenant_context
from app.models.audit import AuditLog
from app.models.user import User
from tests.conftest import ALICE_USER_ID, ORG_A_ID, ORG_B_ID


@pytest.mark.asyncio
async def test_users_and_audit_logs_require_role_manage_permission(
    client: AsyncClient,
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """Non-admin callers without 'role.manage' must receive 403 FORBIDDEN."""
    for headers in (bob_headers, charlie_headers):
        assert (await client.get("/users", headers=headers)).status_code == 403
        assert (await client.get("/audit-logs", headers=headers)).status_code == 403
        assert (
            await client.post(
                "/users",
                json={
                    "email": "blocked@orga.com",
                    "full_name": "Blocked",
                    "password": "Password123!",
                    "role_id": str(uuid.uuid4()),
                },
                headers=headers,
            )
        ).status_code == 403


@pytest.mark.asyncio
async def test_admin_user_lifecycle_cache_invalidation_and_tenant_isolation(
    client: AsyncClient,
    alice_headers: dict[str, str],
    dave_headers: dict[str, str],
) -> None:
    """
    End-to-end user provisioning, zero-lag deactivation, self-deactivation guard,
    and cross-tenant isolation across Org A and Org B.
    """
    # Resolve seeded Support_Agent and End_Customer role IDs in Org A, and a role in Org B
    org_a_roles = (await client.get("/roles", headers=alice_headers)).json()
    agent_role = next(r for r in org_a_roles if r["name"] == "Support_Agent")
    customer_role = next(r for r in org_a_roles if r["name"] == "End_Customer")

    org_b_roles = (await client.get("/roles", headers=dave_headers)).json()
    org_b_role = org_b_roles[0]

    unique_email = f"agent-{uuid.uuid4().hex[:8]}@orga.com"
    created_user_id: uuid.UUID | None = None

    try:
        # 1. Cross-tenant role assignment is rejected (404)
        cross_role_resp = await client.post(
            "/users",
            json={
                "email": unique_email,
                "full_name": "Cross Tenant Attempt",
                "password": "Password123!",
                "role_id": org_b_role["id"],
            },
            headers=alice_headers,
        )
        assert cross_role_resp.status_code == 404

        # 2. Provision Org A user
        create_resp = await client.post(
            "/users",
            json={
                "email": unique_email,
                "full_name": "New Agent",
                "password": "Password123!",
                "role_id": agent_role["id"],
            },
            headers=alice_headers,
        )
        assert create_resp.status_code == 201
        created = create_resp.json()
        created_user_id = uuid.UUID(created["id"])
        assert created["org_id"] == str(ORG_A_ID)
        assert created["role_name"] == "Support_Agent"
        assert "hashed_password" not in created

        # 3. Duplicate email in same org fails 409 CONFLICT
        dup_resp = await client.post(
            "/users",
            json={
                "email": unique_email.upper(),
                "full_name": "Duplicate",
                "password": "Password123!",
                "role_id": agent_role["id"],
            },
            headers=alice_headers,
        )
        assert dup_resp.status_code == 409

        # 4. Newly created user can log in and prime Redis cache via /auth/me
        login_resp = await client.post(
            "/auth/login",
            json={"email": unique_email, "password": "Password123!"},
        )
        assert login_resp.status_code == 200
        user_token = login_resp.json()["access_token"]
        user_headers = {"Authorization": f"Bearer {user_token}"}

        me_resp = await client.get("/auth/me", headers=user_headers)
        assert me_resp.status_code == 200
        assert me_resp.json()["role"] == "Support_Agent"

        # 5. Cross-tenant admin (Dave) cannot view or modify Org A user (404)
        assert (await client.get(f"/users/{created_user_id}", headers=dave_headers)).status_code == 404
        assert (
            await client.patch(
                f"/users/{created_user_id}",
                json={"is_active": False},
                headers=dave_headers,
            )
        ).status_code == 404
        org_b_list = (await client.get("/users", headers=dave_headers)).json()["items"]
        assert all(u["org_id"] == str(ORG_B_ID) for u in org_b_list)

        # 6. Admin cannot deactivate self (400)
        self_disable = await client.patch(
            f"/users/{ALICE_USER_ID}",
            json={"is_active": False},
            headers=alice_headers,
        )
        assert self_disable.status_code == 400

        # 7. Deactivating user immediately invalidates Redis cache -> /auth/me returns 401
        disable_resp = await client.patch(
            f"/users/{created_user_id}",
            json={"is_active": False},
            headers=alice_headers,
        )
        assert disable_resp.status_code == 200
        assert disable_resp.json()["is_active"] is False

        revoked_me = await client.get("/auth/me", headers=user_headers)
        assert revoked_me.status_code == 401

        # 8. Re-enable and switch role -> reflected immediately
        reenable_resp = await client.patch(
            f"/users/{created_user_id}",
            json={"is_active": True, "role_id": customer_role["id"], "full_name": "Updated Agent"},
            headers=alice_headers,
        )
        assert reenable_resp.status_code == 200
        assert reenable_resp.json()["role_name"] == "End_Customer"
        assert reenable_resp.json()["full_name"] == "Updated Agent"

        updated_me = await client.get("/auth/me", headers=user_headers)
        assert updated_me.status_code == 200
        assert updated_me.json()["role"] == "End_Customer"

        # 9. Audit logs recorded user.create & user.update, isolated from Org B
        audit_resp = await client.get(
            "/audit-logs",
            params={"resource_type": "users", "resource_id": str(created_user_id)},
            headers=alice_headers,
        )
        assert audit_resp.status_code == 200
        logs = audit_resp.json()["items"]
        actions = {entry["action"] for entry in logs}
        assert {"user.create", "user.update"}.issubset(actions)

        first_audit_id = logs[0]["id"]
        assert (await client.get(f"/audit-logs/{first_audit_id}", headers=alice_headers)).status_code == 200
        assert (await client.get(f"/audit-logs/{first_audit_id}", headers=dave_headers)).status_code == 404
        assert (
            await client.get(
                "/audit-logs",
                params={"resource_id": str(created_user_id)},
                headers=dave_headers,
            )
        ).json()["items"] == []
    finally:
        if created_user_id is not None:
            async with async_session_factory() as db:
                await set_db_tenant_context(db, ORG_A_ID)
                await db.execute(
                    delete(AuditLog).where(
                        AuditLog.org_id == ORG_A_ID,
                        AuditLog.resource_id == created_user_id,
                    )
                )
                await db.execute(
                    delete(User).where(User.id == created_user_id, User.org_id == ORG_A_ID)
                )
                await db.commit()


@pytest.mark.asyncio
async def test_roles_and_kb_mutations_emit_audit_logs(
    client: AsyncClient,
    alice_headers: dict[str, str],
) -> None:
    """Role and KB admin mutations emit inspectable immutable audit log entries."""
    role_resp = await client.post(
        "/roles",
        json={
            "name": f"AuditedRole-{uuid.uuid4().hex[:6]}",
            "description": "Audit test role",
            "permission_slugs": ["ticket.read:org"],
        },
        headers=alice_headers,
    )
    assert role_resp.status_code == 201
    role_id = uuid.UUID(role_resp.json()["id"])

    patch_role = await client.patch(
        f"/roles/{role_id}",
        json={"description": "Updated audit test role"},
        headers=alice_headers,
    )
    assert patch_role.status_code == 200
    del_role = await client.delete(f"/roles/{role_id}", headers=alice_headers)
    assert del_role.status_code == 200

    role_logs_resp = await client.get(
        "/audit-logs",
        params={"resource_type": "roles", "resource_id": str(role_id)},
        headers=alice_headers,
    )
    assert role_logs_resp.status_code == 200
    assert {e["action"] for e in role_logs_resp.json()["items"]} == {"role.create", "role.update", "role.delete"}

    kb_resp = await client.post(
        "/kb",
        json={
            "title": "Audited KB Chunk",
            "content": "Immutable audit tracking verification.",
            "access_level": "public",
        },
        headers=alice_headers,
    )
    assert kb_resp.status_code == 201
    kb_id = uuid.UUID(kb_resp.json()["id"])
    assert (
        await client.patch(f"/kb/{kb_id}", json={"title": "Audited KB Chunk v2"}, headers=alice_headers)
    ).status_code == 200
    assert (await client.delete(f"/kb/{kb_id}", headers=alice_headers)).status_code == 200

    kb_logs_resp = await client.get(
        "/audit-logs",
        params={"resource_type": "knowledge_base_articles", "resource_id": str(kb_id)},
        headers=alice_headers,
    )
    assert kb_logs_resp.status_code == 200
    assert {e["action"] for e in kb_logs_resp.json()["items"]} == {"kb.create", "kb.update", "kb.delete"}

    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        await db.execute(
            delete(AuditLog).where(
                AuditLog.org_id == ORG_A_ID,
                AuditLog.resource_id.in_([role_id, kb_id]),
            )
        )
        await db.commit()
