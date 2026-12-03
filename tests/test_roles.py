"""
Dynamic RBAC Role and Permission API Tests (CONTRACTS.md Section 4).
Tests canonical permissions catalog, custom role lifecycle,
system role immutability, permission validation, and access control.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from tests.conftest import ORG_A_ID


@pytest.mark.asyncio
async def test_list_permissions_as_admin(client: AsyncClient, alice_headers: dict[str, str]) -> None:
    """Alice (Org_Admin with *) can inspect all canonical system permissions."""
    response = await client.get("/api/v1/permissions", headers=alice_headers)
    assert response.status_code == 200
    perms = response.json()
    assert isinstance(perms, list)
    assert len(perms) >= 13

    slugs = {p["slug"] for p in perms}
    assert "*" in slugs
    assert "ticket.read:org" in slugs
    assert "refund.issue" in slugs
    assert "role.manage" in slugs
    assert "kb.read:public" in slugs


@pytest.mark.asyncio
async def test_list_permissions_forbidden_for_customer(
    client: AsyncClient, charlie_headers: dict[str, str]
) -> None:
    """Charlie (End_Customer without role.manage) is blocked with 403 FORBIDDEN."""
    response = await client.get("/api/v1/permissions", headers=charlie_headers)
    assert response.status_code == 403
    data = response.json()
    assert data["error"]["code"] == "FORBIDDEN"


@pytest.mark.asyncio
async def test_list_roles_as_admin(client: AsyncClient, alice_headers: dict[str, str]) -> None:
    """Alice can list all tenant-scoped roles with their permission slugs."""
    response = await client.get("/api/v1/roles", headers=alice_headers)
    assert response.status_code == 200
    roles = response.json()
    assert len(roles) >= 3

    role_names = {r["name"] for r in roles}
    assert "Org_Admin" in role_names
    assert "Support_Agent" in role_names
    assert "End_Customer" in role_names

    for r in roles:
        assert r["org_id"] == str(ORG_A_ID)
        assert isinstance(r["permissions"], list)


@pytest.mark.asyncio
async def test_create_custom_role_success(client: AsyncClient, alice_headers: dict[str, str]) -> None:
    """Alice can create a custom dynamic role with valid permission slugs."""
    role_name = f"Junior_Triage_{uuid.uuid4().hex[:6]}"
    payload = {
        "name": role_name,
        "description": "Junior tier support for ticket triage",
        "permission_slugs": ["ticket.read:org", "ticket.status:update"],
    }
    response = await client.post("/api/v1/roles", json=payload, headers=alice_headers)
    assert response.status_code == 201
    data = response.json()
    assert data["name"] == role_name
    assert data["is_system"] is False
    assert set(data["permissions"]) == {"ticket.read:org", "ticket.status:update"}


@pytest.mark.asyncio
async def test_create_custom_role_invalid_permission_slug(
    client: AsyncClient, alice_headers: dict[str, str]
) -> None:
    """Attempting to assign an uncataloged permission slug returns 422 UNPROCESSABLE_ENTITY."""
    payload = {
        "name": f"Hacked_Role_{uuid.uuid4().hex[:6]}",
        "permission_slugs": ["ticket.read:org", "invalid.nonexistent.slug"],
    }
    response = await client.post("/api/v1/roles", json=payload, headers=alice_headers)
    assert response.status_code == 422
    data = response.json()
    assert "Invalid permission slug" in data["error"]["message"]


@pytest.mark.asyncio
async def test_create_duplicate_role_name_fails(
    client: AsyncClient, alice_headers: dict[str, str]
) -> None:
    """Creating a duplicate role name in the same tenant returns 409 CONFLICT."""
    payload = {
        "name": "Support_Agent",  # Already exists in Org A
        "permission_slugs": ["ticket.read:org"],
    }
    response = await client.post("/api/v1/roles", json=payload, headers=alice_headers)
    assert response.status_code == 409
    data = response.json()
    assert "already exists" in data["error"]["message"]


@pytest.mark.asyncio
async def test_system_role_cannot_be_modified_or_deleted(
    client: AsyncClient, alice_headers: dict[str, str]
) -> None:
    """Default system roles (is_system=True) are protected against mutation and deletion."""
    roles_res = await client.get("/api/v1/roles", headers=alice_headers)
    roles = roles_res.json()
    support_agent_role = next(r for r in roles if r["name"] == "Support_Agent")
    role_id = support_agent_role["id"]

    # Attempt to modify Support_Agent
    patch_res = await client.patch(
        f"/api/v1/roles/{role_id}",
        json={"name": "Modified_Agent"},
        headers=alice_headers,
    )
    assert patch_res.status_code == 403
    assert "System roles are immutable" in patch_res.json()["error"]["message"]

    # Attempt to delete Support_Agent
    delete_res = await client.delete(f"/api/v1/roles/{role_id}", headers=alice_headers)
    assert delete_res.status_code == 403
    assert "System roles are protected" in delete_res.json()["error"]["message"]


@pytest.mark.asyncio
async def test_custom_role_lifecycle_and_deletion(
    client: AsyncClient, alice_headers: dict[str, str]
) -> None:
    """Full lifecycle: Create custom role -> Get -> Update -> Delete."""
    role_name = f"Lifecycle_Role_{uuid.uuid4().hex[:6]}"

    # 1. Create
    create_res = await client.post(
        "/api/v1/roles",
        json={"name": role_name, "permission_slugs": ["ticket.read:org"]},
        headers=alice_headers,
    )
    assert create_res.status_code == 201
    role_id = create_res.json()["id"]

    # 2. Get
    get_res = await client.get(f"/api/v1/roles/{role_id}", headers=alice_headers)
    assert get_res.status_code == 200
    assert get_res.json()["name"] == role_name

    # 3. Update
    updated_name = f"{role_name}_Updated"
    patch_res = await client.patch(
        f"/api/v1/roles/{role_id}",
        json={
            "name": updated_name,
            "permission_slugs": ["ticket.read:org", "ticket.write:org"],
        },
        headers=alice_headers,
    )
    assert patch_res.status_code == 200
    data = patch_res.json()
    assert data["name"] == updated_name
    assert set(data["permissions"]) == {"ticket.read:org", "ticket.write:org"}

    # 4. Delete
    del_res = await client.delete(f"/api/v1/roles/{role_id}", headers=alice_headers)
    assert del_res.status_code == 200
    assert del_res.json()["status"] == "deleted"

    # 5. Verify 404
    post_del_res = await client.get(f"/api/v1/roles/{role_id}", headers=alice_headers)
    assert post_del_res.status_code == 404
