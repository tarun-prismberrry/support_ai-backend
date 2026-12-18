"""
Ticket Lifecycle, RBAC, Dialogue, and Multi-Tenant Isolation Tests (CONTRACTS.md §6.3-6.4 & §8).
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete

from app.core.database import async_session_factory, set_db_tenant_context
from app.models.audit import AuditLog
from app.models.ticket import Ticket
from tests.conftest import ALICE_USER_ID, BOB_USER_ID, CHARLIE_USER_ID, DAVE_USER_ID, ORG_A_ID

# Charlie's flagship ticket ID from seed.py
CHARLIE_TICKET_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "ticket-charlie-refund-issue")


@pytest.mark.asyncio
async def test_customer_lists_only_own_tickets(client: AsyncClient, charlie_headers: dict[str, str]) -> None:
    """Customers must only see their own tickets, not tickets of other customers."""
    response = await client.get("/tickets", headers=charlie_headers)
    assert response.status_code == 200
    payload = response.json()
    tickets = payload["items"]
    assert len(tickets) > 0
    assert payload["total_count"] >= len(tickets)
    # Every ticket returned must belong to Charlie, and staff PII is omitted
    for t in tickets:
        assert t["customer_id"] == "ccccccc2-2222-2222-2222-222222222222"
        assert t.get("customer_name") is None
        assert t.get("customer_email") is None


@pytest.mark.asyncio
async def test_support_agent_lists_all_org_tickets(client: AsyncClient, bob_headers: dict[str, str]) -> None:
    """Support agents must be able to view tickets across the entire organization."""
    response = await client.get("/tickets", params={"limit": 50}, headers=bob_headers)
    assert response.status_code == 200
    tickets = response.json()["items"]
    assert len(tickets) > 1
    # Check that tickets from multiple customers in Org A appear
    customer_ids = {t["customer_id"] for t in tickets}
    assert len(customer_ids) > 1


@pytest.mark.asyncio
async def test_support_agent_filters_tickets_by_category(client: AsyncClient, bob_headers: dict[str, str]) -> None:
    """Support agents can filter tickets by category (matching MCP search_tickets tool)."""
    response = await client.get("/tickets", params={"category": "billing"}, headers=bob_headers)
    assert response.status_code == 200
    tickets = response.json()["items"]
    assert len(tickets) > 0
    for t in tickets:
        assert t["category"].lower() == "billing"


@pytest.mark.asyncio
async def test_cross_tenant_isolation_ticket_access(client: AsyncClient, dave_headers: dict[str, str]) -> None:
    """Negative Test: Org B Admin (Dave) cannot view Org A tickets (must return 404 Not Found)."""
    response = await client.get(f"/tickets/{CHARLIE_TICKET_ID}", headers=dave_headers)
    assert response.status_code == 404
    data = response.json()
    assert data["error"]["code"] == "NOT_FOUND"


@pytest.mark.asyncio
async def test_customer_creates_ticket(client: AsyncClient, charlie_headers: dict[str, str]) -> None:
    """Customer creates a ticket with category, priority, and description."""
    payload = {
        "title": "Automated Test Ticket - Login glitch",
        "description": "Encountering intermittent SSO timeouts on the mobile dashboard.",
        "category": "Technical",
        "priority": "medium",
        "channel": "web",
        "product_name": "AI Assistant Copilot",
    }
    created_id: uuid.UUID | None = None
    try:
        response = await client.post("/tickets", json=payload, headers=charlie_headers)
        assert response.status_code == 201
        ticket = response.json()
        created_id = uuid.UUID(ticket["id"])
        assert ticket["title"] == payload["title"]
        assert ticket["status"] == "open"
        assert ticket["customer_id"] == "ccccccc2-2222-2222-2222-222222222222"
    finally:
        if created_id is not None:
            async with async_session_factory() as db:
                await set_db_tenant_context(db, ORG_A_ID)
                await db.execute(delete(Ticket).where(Ticket.id == created_id, Ticket.org_id == ORG_A_ID))
                await db.commit()


@pytest.mark.asyncio
async def test_agent_updates_ticket_status_state_machine(
    client: AsyncClient,
    charlie_headers: dict[str, str],
    bob_headers: dict[str, str],
) -> None:
    """Support agent transitions ticket status: open -> in_progress."""
    created_id: uuid.UUID | None = None
    try:
        # Create an isolated ticket in open status to prevent shared-state race conditions
        create_resp = await client.post(
            "/tickets",
            json={
                "title": "State machine transition test",
                "description": "Verifying ticket status transition lifecycle",
                "category": "Technical",
                "priority": "low",
            },
            headers=charlie_headers,
        )
        assert create_resp.status_code == 201
        ticket_id = create_resp.json()["id"]
        created_id = uuid.UUID(ticket_id)

        response = await client.patch(
            f"/tickets/{ticket_id}/status",
            json={"status": "in_progress", "resolution": None},
            headers=bob_headers,
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "in_progress"
    finally:
        if created_id is not None:
            async with async_session_factory() as db:
                await set_db_tenant_context(db, ORG_A_ID)
                await db.execute(delete(Ticket).where(Ticket.id == created_id, Ticket.org_id == ORG_A_ID))
                await db.commit()


@pytest.mark.asyncio
async def test_ticket_dialogue_message_history(client: AsyncClient, charlie_headers: dict[str, str]) -> None:
    """Customer views dialogue history and appends a public message."""
    # 1. Fetch message history
    history_resp = await client.get(f"/tickets/{CHARLIE_TICKET_ID}/messages", headers=charlie_headers)
    assert history_resp.status_code == 200
    payload = history_resp.json()
    messages = payload["items"]
    assert payload["returned_count"] == len(messages)
    assert len(messages) >= 2  # Seeded with multi-turn dialogue

    # 2. Append new customer message
    new_msg_resp = await client.post(
        f"/tickets/{CHARLIE_TICKET_ID}/messages",
        json={"body": "Checking in to see if the refund has been processed yet."},
        headers=charlie_headers,
    )
    assert new_msg_resp.status_code == 201
    msg = new_msg_resp.json()
    assert msg["sender_type"] == "customer"
    assert "refund has been processed" in msg["body"]


@pytest.mark.asyncio
async def test_ticket_message_blocks_sender_type_spoofing_and_protects_first_response(
    client: AsyncClient,
    charlie_headers: dict[str, str],
    bob_headers: dict[str, str],
) -> None:
    """Customers cannot spoof support_agent/ai_agent/system; only verified staff sets first_response_at."""
    create_resp = await client.post(
        "/api/v1/tickets",
        json={
            "title": "Spoof protection ticket",
            "description": "Testing server-derived sender_type enforcement",
            "category": "Technical",
            "priority": "medium",
        },
        headers=charlie_headers,
    )
    assert create_resp.status_code == 201
    ticket_id = create_resp.json()["id"]
    assert create_resp.json()["first_response_at"] is None

    try:
        for spoofed in ("support_agent", "ai_agent", "system"):
            spoof_resp = await client.post(
                f"/api/v1/tickets/{ticket_id}/messages",
                json={"body": "Fake staff reply", "sender_type": spoofed},
                headers=charlie_headers,
            )
            assert spoof_resp.status_code == 403

        # Legitimate customer message keeps first_response_at as None
        cust_msg = await client.post(
            f"/api/v1/tickets/{ticket_id}/messages",
            json={"body": "Genuine customer follow-up"},
            headers=charlie_headers,
        )
        assert cust_msg.status_code == 201
        assert cust_msg.json()["sender_type"] == "customer"
        ticket_after_cust = (await client.get(f"/api/v1/tickets/{ticket_id}", headers=charlie_headers)).json()
        assert ticket_after_cust["first_response_at"] is None

        # Legitimate staff message derives support_agent and stamps first_response_at
        staff_msg = await client.post(
            f"/api/v1/tickets/{ticket_id}/messages",
            json={"body": "Verified agent response"},
            headers=bob_headers,
        )
        assert staff_msg.status_code == 201
        assert staff_msg.json()["sender_type"] == "support_agent"
        ticket_after_staff = (await client.get(f"/api/v1/tickets/{ticket_id}", headers=bob_headers)).json()
        assert ticket_after_staff["first_response_at"] is not None
    finally:
        async with async_session_factory() as db:
            await set_db_tenant_context(db, ORG_A_ID)
            await db.execute(delete(Ticket).where(Ticket.id == uuid.UUID(ticket_id), Ticket.org_id == ORG_A_ID))
            await db.commit()


@pytest.mark.asyncio
async def test_ticket_manual_assign_claim_filters_and_rbac(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """Verify PATCH /assign, POST /claim, GET /tickets assignment filters, and audit logging."""
    created_ids: list[uuid.UUID] = []
    try:
        # Disable passive auto-assign first so we get an unassigned ticket cleanly
        orig_cfg = (await client.get("/api/v1/orgs/routing-settings", headers=alice_headers)).json()
        put_off = await client.put(
            "/api/v1/orgs/routing-settings",
            json={"auto_assign_enabled": False},
            headers=alice_headers,
        )
        assert put_off.status_code == 200
        assert put_off.json()["auto_assign_enabled"] is False

        create_resp = await client.post(
            "/api/v1/tickets",
            json={
                "title": "Unassigned queue claim test",
                "description": "Testing unassigned queue filter and atomic self-claim",
                "category": "Technical",
                "priority": "medium",
            },
            headers=charlie_headers,
        )
        assert create_resp.status_code == 201
        tid = uuid.UUID(create_resp.json()["id"])
        created_ids.append(tid)
        assert create_resp.json()["assigned_agent_id"] is None

        # Customer cannot assign or claim
        assert (
            await client.patch(
                f"/api/v1/tickets/{tid}/assign",
                json={"assigned_agent_id": str(BOB_USER_ID)},
                headers=charlie_headers,
            )
        ).status_code == 403
        assert (await client.post(f"/api/v1/tickets/{tid}/claim", headers=charlie_headers)).status_code == 403

        # Unassigned filter returns the ticket
        unassigned_list = (
            await client.get("/api/v1/tickets", params={"unassigned": True, "limit": 50}, headers=bob_headers)
        ).json()["items"]
        assert any(t["id"] == str(tid) for t in unassigned_list)

        # Bob claims the unassigned ticket -> transitions open -> in_progress
        claim_resp = await client.post(f"/api/v1/tickets/{tid}/claim", headers=bob_headers)
        assert claim_resp.status_code == 200
        assert claim_resp.json()["assigned_agent_id"] == str(BOB_USER_ID)
        assert claim_resp.json()["status"] == "in_progress"

        # Second claim (by Alice) fails with 409 CONFLICT
        second_claim = await client.post(f"/api/v1/tickets/{tid}/claim", headers=alice_headers)
        assert second_claim.status_code == 409

        # Filter by Bob's assigned_agent_id finds it
        bobs_tickets = (
            await client.get(
                "/api/v1/tickets",
                params={"assigned_agent_id": str(BOB_USER_ID), "limit": 50},
                headers=bob_headers,
            )
        ).json()["items"]
        assert any(t["id"] == str(tid) for t in bobs_tickets)

        # Validation: cannot assign a customer or cross-org user
        assert (
            await client.patch(
                f"/api/v1/tickets/{tid}/assign",
                json={"assigned_agent_id": str(CHARLIE_USER_ID)},
                headers=alice_headers,
            )
        ).status_code == 422
        assert (
            await client.patch(
                f"/api/v1/tickets/{tid}/assign",
                json={"assigned_agent_id": str(DAVE_USER_ID)},
                headers=alice_headers,
            )
        ).status_code == 404

        # Manual unassign -> null, then reassign -> Alice
        unassign_resp = await client.patch(
            f"/api/v1/tickets/{tid}/assign",
            json={"assigned_agent_id": None},
            headers=alice_headers,
        )
        assert unassign_resp.status_code == 200
        assert unassign_resp.json()["assigned_agent_id"] is None

        assign_resp = await client.patch(
            f"/api/v1/tickets/{tid}/assign",
            json={"assigned_agent_id": str(ALICE_USER_ID)},
            headers=bob_headers,
        )
        assert assign_resp.status_code == 200
        assert assign_resp.json()["assigned_agent_id"] == str(ALICE_USER_ID)
    finally:
        await client.put(
            "/api/v1/orgs/routing-settings",
            json={
                "auto_assign_enabled": orig_cfg["auto_assign_enabled"],
                "strategy": orig_cfg["strategy"],
                "assign_on_escalation_only": orig_cfg["assign_on_escalation_only"],
            },
            headers=alice_headers,
        )
        if created_ids:
            async with async_session_factory() as db:
                await set_db_tenant_context(db, ORG_A_ID)
                await db.execute(
                    delete(AuditLog).where(
                        AuditLog.org_id == ORG_A_ID,
                        AuditLog.resource_id.in_(created_ids),
                    )
                )
                await db.execute(delete(Ticket).where(Ticket.id.in_(created_ids), Ticket.org_id == ORG_A_ID))
                await db.commit()


@pytest.mark.asyncio
async def test_round_robin_auto_assign_agents_and_availability(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """Verify GET /users/agents, availability toggling, and round-robin / least-loaded auto-assign."""
    created_ids: list[uuid.UUID] = []
    try:
        # Customer cannot access agents list, routing settings, or staff availability
        assert (await client.get("/api/v1/users/agents", headers=charlie_headers)).status_code == 403
        assert (await client.get("/api/v1/orgs/routing-settings", headers=charlie_headers)).status_code == 403
        assert (
            await client.patch(
                "/api/v1/users/me/availability",
                json={"is_available": False},
                headers=charlie_headers,
            )
        ).status_code == 403
        assert (
            await client.put(
                "/api/v1/orgs/routing-settings",
                json={"strategy": "least_loaded"},
                headers=bob_headers,
            )
        ).status_code == 403

        agents = (await client.get("/api/v1/users/agents", headers=bob_headers)).json()
        agent_ids = {a["id"] for a in agents}
        assert str(ALICE_USER_ID) in agent_ids
        assert str(BOB_USER_ID) in agent_ids
        assert str(CHARLIE_USER_ID) not in agent_ids

        # Enable round-robin auto-assign
        await client.put(
            "/api/v1/orgs/routing-settings",
            json={
                "auto_assign_enabled": True,
                "strategy": "round_robin",
                "assign_on_escalation_only": False,
            },
            headers=alice_headers,
        )

        # Create 2 tickets; round-robin assigns them to different agents
        r1 = await client.post(
            "/api/v1/tickets",
            json={
                "title": "Auto-route RR ticket 1",
                "description": "Verifying round-robin cursor rotation #1",
                "category": "Billing",
            },
            headers=charlie_headers,
        )
        r2 = await client.post(
            "/api/v1/tickets",
            json={
                "title": "Auto-route RR ticket 2",
                "description": "Verifying round-robin cursor rotation #2",
                "category": "Billing",
            },
            headers=charlie_headers,
        )
        assert r1.status_code == 201 and r2.status_code == 201
        t1, t2 = r1.json(), r2.json()
        created_ids.extend([uuid.UUID(t1["id"]), uuid.UUID(t2["id"])])
        assert t1["assigned_agent_id"] in {str(ALICE_USER_ID), str(BOB_USER_ID)}
        assert t2["assigned_agent_id"] in {str(ALICE_USER_ID), str(BOB_USER_ID)}
        assert t1["assigned_agent_id"] != t2["assigned_agent_id"]

        # Re-running auto-assign without force fails 409 CONFLICT
        conflict_resp = await client.post(f"/api/v1/tickets/{t1['id']}/auto-assign", headers=bob_headers)
        assert conflict_resp.status_code == 409

        # Mark Alice unavailable; forced auto-assign must route to Bob
        avail_resp = await client.patch(
            "/api/v1/users/me/availability",
            json={"is_available": False},
            headers=alice_headers,
        )
        assert avail_resp.status_code == 200
        assert avail_resp.json()["is_available"] is False

        force_resp = await client.post(
            f"/api/v1/tickets/{t1['id']}/auto-assign",
            json={"strategy": "least_loaded", "force": True},
            headers=bob_headers,
        )
        assert force_resp.status_code == 200
        assert force_resp.json()["assigned_agent_id"] == str(BOB_USER_ID)
    finally:
        await client.patch(
            "/api/v1/users/me/availability",
            json={"is_available": True},
            headers=alice_headers,
        )
        await client.put(
            "/api/v1/orgs/routing-settings",
            json={
                "auto_assign_enabled": True,
                "strategy": "round_robin",
                "assign_on_escalation_only": False,
            },
            headers=alice_headers,
        )
        if created_ids:
            async with async_session_factory() as db:
                await set_db_tenant_context(db, ORG_A_ID)
                await db.execute(
                    delete(AuditLog).where(
                        AuditLog.org_id == ORG_A_ID,
                        AuditLog.resource_id.in_(created_ids),
                    )
                )
                await db.execute(delete(Ticket).where(Ticket.id.in_(created_ids), Ticket.org_id == ORG_A_ID))
                await db.commit()
