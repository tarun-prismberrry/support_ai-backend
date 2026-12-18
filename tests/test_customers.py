"""
Customer Profile API Integration Tests.
Tests customer self-service (/customers/me), staff CRM search and management,
demographic attributes, multi-tenant isolation, and permission boundaries.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from tests.conftest import CHARLIE_CUSTOMER_ID

EVE_CUSTOMER_ID = uuid.UUID("eeeeeee2-2222-2222-2222-222222222222")


@pytest.mark.asyncio
async def test_customer_views_own_profile(
    client: AsyncClient, charlie_headers: dict[str, str]
) -> None:
    """Charlie can retrieve his own customer profile via /customers/me."""
    response = await client.get("/api/v1/customers/me", headers=charlie_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == str(CHARLIE_CUSTOMER_ID)
    assert data["email"] == "charlie@customer.com"
    assert data["full_name"] == "Charlie Customer"


@pytest.mark.asyncio
async def test_staff_without_customer_profile_gets_404(
    client: AsyncClient, alice_headers: dict[str, str]
) -> None:
    """Staff user Alice (without a linked customer profile) receives 404 NOT FOUND on /me."""
    response = await client.get("/api/v1/customers/me", headers=alice_headers)
    assert response.status_code == 404
    data = response.json()
    assert "No customer profile linked" in data["error"]["message"]


@pytest.mark.asyncio
async def test_customer_updates_own_profile(
    client: AsyncClient, charlie_headers: dict[str, str]
) -> None:
    """Charlie can update his own contact phone and metadata via PATCH /customers/me."""
    new_phone = f"+1-555-{uuid.uuid4().hex[:4]}"
    payload = {
        "phone": new_phone,
        "metadata": {"preferred_language": "en-US", "vip": True},
    }
    response = await client.patch("/api/v1/customers/me", json=payload, headers=charlie_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["phone"] == new_phone
    assert data["metadata"]["preferred_language"] == "en-US"
    assert data["metadata"]["vip"] is True


@pytest.mark.asyncio
async def test_staff_lists_and_searches_customers(
    client: AsyncClient, bob_headers: dict[str, str]
) -> None:
    """Bob (Support Agent) can search customer records within Org A."""
    response = await client.get("/api/v1/customers?query=Charlie", headers=bob_headers)
    assert response.status_code == 200
    payload = response.json()
    customers = payload["items"]
    assert payload["total_count"] >= 1
    assert len(customers) >= 1
    charlie_entry = next(c for c in customers if c["id"] == str(CHARLIE_CUSTOMER_ID))
    assert charlie_entry["email"] == "charlie@customer.com"


@pytest.mark.asyncio
async def test_customer_cannot_list_other_customers(
    client: AsyncClient, charlie_headers: dict[str, str]
) -> None:
    """Charlie (End_Customer without ticket.read:org) is blocked from listing customers."""
    response = await client.get("/api/v1/customers", headers=charlie_headers)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.asyncio
async def test_customer_cannot_view_another_customer_by_id(
    client: AsyncClient, charlie_headers: dict[str, str]
) -> None:
    """Charlie is blocked from accessing another customer's profile by ID."""
    response = await client.get(f"/api/v1/customers/{EVE_CUSTOMER_ID}", headers=charlie_headers)
    assert response.status_code == 403
    assert "only access their own" in response.json()["error"]["message"]


@pytest.mark.asyncio
async def test_staff_creates_new_customer(
    client: AsyncClient, bob_headers: dict[str, str]
) -> None:
    """Bob can create a new customer profile via POST /customers."""
    test_email = f"lead_{uuid.uuid4().hex[:6]}@example.com"
    payload = {
        "full_name": "Inbound Lead",
        "email": test_email,
        "phone": "+1-800-555-0100",
        "age": 34,
        "gender": "Female",
        "metadata": {"source": "phone_inquiry"},
    }
    response = await client.post("/api/v1/customers", json=payload, headers=bob_headers)
    assert response.status_code == 201
    data = response.json()
    assert data["full_name"] == "Inbound Lead"
    assert data["email"] == test_email
    assert data["age"] == 34
    assert data["metadata"]["source"] == "phone_inquiry"


@pytest.mark.asyncio
async def test_staff_updates_customer_by_id(
    client: AsyncClient, bob_headers: dict[str, str]
) -> None:
    """Bob can update an existing customer's age and metadata."""
    payload = {
        "age": 42,
        "metadata": {"sla_tier": "gold"},
    }
    response = await client.patch(
        f"/api/v1/customers/{CHARLIE_CUSTOMER_ID}",
        json=payload,
        headers=bob_headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["age"] == 42
    assert data["metadata"]["sla_tier"] == "gold"
