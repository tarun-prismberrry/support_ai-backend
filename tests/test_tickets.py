"""
Ticket Lifecycle, RBAC, Dialogue, and Multi-Tenant Isolation Tests (CONTRACTS.md §6.3-6.4 & §8).
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete

from app.core.database import async_session_factory, set_db_tenant_context
from app.models.ticket import Ticket
from tests.conftest import ORG_A_ID

# Charlie's flagship ticket ID from seed.py
CHARLIE_TICKET_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "ticket-charlie-refund-issue")


@pytest.mark.asyncio
async def test_customer_lists_only_own_tickets(client: AsyncClient, charlie_headers: dict[str, str]) -> None:
    """Customers must only see their own tickets, not tickets of other customers."""
    response = await client.get("/tickets", headers=charlie_headers)
    assert response.status_code == 200
    tickets = response.json()
    assert len(tickets) > 0
    # Every ticket returned must belong to Charlie
    for t in tickets:
        assert t["customer_id"] == "ccccccc2-2222-2222-2222-222222222222"


@pytest.mark.asyncio
async def test_support_agent_lists_all_org_tickets(client: AsyncClient, bob_headers: dict[str, str]) -> None:
    """Support agents must be able to view tickets across the entire organization."""
    response = await client.get("/tickets", params={"limit": 50}, headers=bob_headers)
    assert response.status_code == 200
    tickets = response.json()
    assert len(tickets) > 1
    # Check that tickets from multiple customers in Org A appear
    customer_ids = {t["customer_id"] for t in tickets}
    assert len(customer_ids) > 1


@pytest.mark.asyncio
async def test_support_agent_filters_tickets_by_category(client: AsyncClient, bob_headers: dict[str, str]) -> None:
    """Support agents can filter tickets by category (matching MCP search_tickets tool)."""
    response = await client.get("/tickets", params={"category": "billing"}, headers=bob_headers)
    assert response.status_code == 200
    tickets = response.json()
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
    messages = history_resp.json()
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
