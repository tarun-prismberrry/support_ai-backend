"""
RBAC Permission Matrix, HITL Token Security, and OpenAPI/Swagger Publishing Tests.
Covers remaining CONTRACTS.md §8 negative cases, dynamic role boundaries,
and canonical /api/v1 OpenAPI schema publication.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete

from app.core.database import async_session_factory, set_db_tenant_context
from app.models.audit import AuditLog
from app.models.billing import Invoice
from app.models.ticket import Ticket
from app.models.user import Customer, User
from tests.conftest import CHARLIE_CUSTOMER_ID, ORG_A_ID

CHARLIE_TICKET_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "ticket-charlie-refund-issue")
CHARLIE_INVOICE_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "invoice-charlie-refund-target")
DAVE_TICKET_ID = uuid.UUID("ddddddd3-3333-3333-3333-333333333333")
EVE_CUSTOMER_ID = uuid.UUID("eeeeeee2-2222-2222-2222-222222222222")


@pytest.mark.asyncio
async def test_swagger_and_openapi_published_without_duplicates(client: AsyncClient) -> None:
    """Swagger UI, ReDoc, and /openapi.json publish canonical /api/v1 routes synced with docs/openapi.json."""
    docs_resp = await client.get("/docs")
    assert docs_resp.status_code == 200
    assert "SwaggerUIBundle" in docs_resp.text

    redoc_resp = await client.get("/redoc")
    assert redoc_resp.status_code == 200

    schema_resp = await client.get("/openapi.json")
    assert schema_resp.status_code == 200
    live_schema = schema_resp.json()

    assert live_schema["info"]["version"] == "4.1.0"
    paths = list(live_schema["paths"].keys())
    assert len(paths) > 0
    assert all(path.startswith("/api/v1/") for path in paths)

    exported_path = Path(__file__).resolve().parent.parent / "docs" / "openapi.json"
    assert exported_path.exists(), "docs/openapi.json must be exported and committed"
    assert live_schema == json.loads(exported_path.read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_customer_cannot_approve_or_issue_refund(
    client: AsyncClient,
    charlie_headers: dict[str, str],
) -> None:
    """End_Customer lacking 'refund.issue' is rejected with 403 FORBIDDEN on refund endpoints."""
    approve_resp = await client.post(
        f"/invoices/{CHARLIE_INVOICE_ID}/approve-refund",
        json={"amount": "50.00"},
        headers=charlie_headers,
    )
    assert approve_resp.status_code == 403
    assert approve_resp.json()["error"]["code"] == "FORBIDDEN"

    refund_resp = await client.post(
        f"/invoices/{CHARLIE_INVOICE_ID}/refund",
        json={
            "amount": "50.00",
            "reason": "Unauthorized customer refund attempt",
            "idempotency_key": f"cust-deny-{uuid.uuid4()}",
        },
        headers=charlie_headers,
    )
    assert refund_resp.status_code == 403
    assert refund_resp.json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.asyncio
async def test_ticket_status_matrix_and_customer_id_spoofing(
    client: AsyncClient,
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """
    Verifies CONTRACTS.md §6.3 & §8:
    - Customer customer_id spoofing is ignored on POST /tickets.
    - Staff missing customer_id gets 422; cross-tenant customer_id gets 404.
    - Customer cannot reopen/transition open/closed tickets (403) or close others' tickets (403/404).
    - Customer CAN close own resolved ticket (resolved -> closed).
    """
    created_ticket_ids: list[uuid.UUID] = []
    other_customer_id: uuid.UUID | None = None

    try:
        # 1. Customer attempting to spoof another customer_id still binds own CHARLIE_CUSTOMER_ID
        spoof_resp = await client.post(
            "/tickets",
            json={
                "title": "Customer spoof guard check",
                "description": "Verifying customer_id override is ignored for customer callers.",
                "category": "Billing",
                "customer_id": str(EVE_CUSTOMER_ID),
            },
            headers=charlie_headers,
        )
        assert spoof_resp.status_code == 201
        charlie_ticket_id = uuid.UUID(spoof_resp.json()["id"])
        created_ticket_ids.append(charlie_ticket_id)
        assert spoof_resp.json()["customer_id"] == str(CHARLIE_CUSTOMER_ID)

        # 2. Staff omitting customer_id fails 422; cross-tenant customer_id returns 404
        assert (
            await client.post(
                "/tickets",
                json={
                    "title": "Staff missing customer",
                    "description": "Should fail validation without customer_id.",
                    "category": "Technical",
                },
                headers=bob_headers,
            )
        ).status_code == 422

        assert (
            await client.post(
                "/tickets",
                json={
                    "title": "Staff cross-tenant customer",
                    "description": "Should fail 404 for Org B customer_id.",
                    "category": "Technical",
                    "customer_id": str(EVE_CUSTOMER_ID),
                },
                headers=bob_headers,
            )
        ).status_code == 404

        # 3. Create another Org A customer + ticket so Charlie's same-tenant ownership block is tested
        other_cust_resp = await client.post(
            "/customers",
            json={
                "full_name": "Other Org A Customer",
                "email": f"other-{uuid.uuid4().hex[:8]}@orga.com",
            },
            headers=bob_headers,
        )
        assert other_cust_resp.status_code == 201
        other_customer_id = uuid.UUID(other_cust_resp.json()["id"])

        other_ticket_resp = await client.post(
            "/tickets",
            json={
                "title": "Other customer ticket",
                "description": "Ticket belonging to a different Org A customer.",
                "category": "Technical",
                "customer_id": str(other_customer_id),
            },
            headers=bob_headers,
        )
        assert other_ticket_resp.status_code == 201
        other_ticket_id = uuid.UUID(other_ticket_resp.json()["id"])
        created_ticket_ids.append(other_ticket_id)

        assert (
            await client.patch(
                f"/tickets/{other_ticket_id}/status",
                json={"status": "resolved"},
                headers=bob_headers,
            )
        ).status_code == 200

        # Charlie cannot close another Org A customer's resolved ticket (404) or Org B ticket (404)
        assert (
            await client.patch(
                f"/tickets/{other_ticket_id}/status",
                json={"status": "closed"},
                headers=charlie_headers,
            )
        ).status_code == 404

        assert (
            await client.patch(
                f"/tickets/{DAVE_TICKET_ID}/status",
                json={"status": "closed"},
                headers=charlie_headers,
            )
        ).status_code == 404

        # 4. Charlie cannot transition own open ticket to in_progress (403)
        assert (
            await client.patch(
                f"/tickets/{charlie_ticket_id}/status",
                json={"status": "in_progress"},
                headers=charlie_headers,
            )
        ).status_code == 403

        # 5. Staff resolves Charlie's ticket -> Charlie closes it -> Charlie cannot reopen it (403)
        assert (
            await client.patch(
                f"/tickets/{charlie_ticket_id}/status",
                json={"status": "resolved"},
                headers=bob_headers,
            )
        ).status_code == 200

        close_resp = await client.patch(
            f"/tickets/{charlie_ticket_id}/status",
            json={"status": "closed"},
            headers=charlie_headers,
        )
        assert close_resp.status_code == 200
        assert close_resp.json()["status"] == "closed"

        assert (
            await client.patch(
                f"/tickets/{charlie_ticket_id}/status",
                json={"status": "in_progress"},
                headers=charlie_headers,
            )
        ).status_code == 403
    finally:
        async with async_session_factory() as db:
            await set_db_tenant_context(db, ORG_A_ID)
            if created_ticket_ids:
                await db.execute(
                    delete(Ticket).where(Ticket.id.in_(created_ticket_ids), Ticket.org_id == ORG_A_ID)
                )
            if other_customer_id is not None:
                await db.execute(
                    delete(Customer).where(Customer.id == other_customer_id, Customer.org_id == ORG_A_ID)
                )
            await db.commit()


@pytest.mark.asyncio
async def test_hitl_approval_token_tamper_cross_invoice_and_replay_blocked(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
) -> None:
    """Tampered, malformed, cross-invoice, and already-consumed HITL approval tokens all return 403."""
    inv_a_id = uuid.uuid4()
    inv_b_id = uuid.uuid4()

    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        db.add_all(
            [
                Invoice(
                    id=inv_a_id,
                    org_id=ORG_A_ID,
                    customer_id=CHARLIE_CUSTOMER_ID,
                    product_name="HITL Security Invoice A",
                    amount=Decimal("300.00"),
                    currency="USD",
                    status="paid",
                    refunded_amount=Decimal("0.00"),
                ),
                Invoice(
                    id=inv_b_id,
                    org_id=ORG_A_ID,
                    customer_id=CHARLIE_CUSTOMER_ID,
                    product_name="HITL Security Invoice B",
                    amount=Decimal("300.00"),
                    currency="USD",
                    status="paid",
                    refunded_amount=Decimal("0.00"),
                ),
            ]
        )
        await db.commit()

    try:
        approve_resp = await client.post(
            f"/invoices/{inv_a_id}/approve-refund",
            json={"amount": "150.00"},
            headers=alice_headers,
        )
        assert approve_resp.status_code == 200
        valid_token = approve_resp.json()["approval_token"]

        # 1. Malformed token -> 403
        assert (
            await client.post(
                f"/invoices/{inv_a_id}/refund",
                json={
                    "amount": "150.00",
                    "reason": "Malformed token test",
                    "idempotency_key": f"malformed-{uuid.uuid4()}",
                    "approval_token": "not-a-valid-token",
                },
                headers=bob_headers,
            )
        ).status_code == 403

        # 2. Tampered HMAC signature -> 403
        tampered_char = "0" if valid_token[-1] != "0" else "1"
        tampered_token = f"{valid_token[:-1]}{tampered_char}"
        assert (
            await client.post(
                f"/invoices/{inv_a_id}/refund",
                json={
                    "amount": "150.00",
                    "reason": "Tampered signature test",
                    "idempotency_key": f"tamper-{uuid.uuid4()}",
                    "approval_token": tampered_token,
                },
                headers=bob_headers,
            )
        ).status_code == 403

        # 3. Cross-invoice token reuse -> 403
        assert (
            await client.post(
                f"/invoices/{inv_b_id}/refund",
                json={
                    "amount": "150.00",
                    "reason": "Cross-invoice token test",
                    "idempotency_key": f"cross-inv-{uuid.uuid4()}",
                    "approval_token": valid_token,
                },
                headers=bob_headers,
            )
        ).status_code == 403

        # 4. First valid execution succeeds; replaying same approval_token with a NEW idempotency_key -> 403
        exec_resp = await client.post(
            f"/invoices/{inv_a_id}/refund",
            json={
                "amount": "150.00",
                "reason": "Legitimate partial HITL refund",
                "idempotency_key": f"valid-hitl-{uuid.uuid4()}",
                "approval_token": valid_token,
            },
            headers=bob_headers,
        )
        assert exec_resp.status_code == 200
        assert Decimal(str(exec_resp.json()["remaining_balance"])) == Decimal("150.00")

        replay_resp = await client.post(
            f"/invoices/{inv_a_id}/refund",
            json={
                "amount": "150.00",
                "reason": "Replay consumed token",
                "idempotency_key": f"replay-token-{uuid.uuid4()}",
                "approval_token": valid_token,
            },
            headers=bob_headers,
        )
        assert replay_resp.status_code == 403
    finally:
        async with async_session_factory() as db:
            await set_db_tenant_context(db, ORG_A_ID)
            await db.execute(
                delete(AuditLog).where(
                    AuditLog.org_id == ORG_A_ID,
                    AuditLog.resource_id.in_([inv_a_id, inv_b_id]),
                )
            )
            await db.execute(
                delete(Invoice).where(Invoice.id.in_([inv_a_id, inv_b_id]), Invoice.org_id == ORG_A_ID)
            )
            await db.commit()


@pytest.mark.asyncio
async def test_custom_dynamic_role_enforces_exact_permission_matrix(
    client: AsyncClient,
    alice_headers: dict[str, str],
) -> None:
    """
    User assigned a custom dynamic role with ['ticket.read:org', 'kb.read:internal_staff']
    can read org tickets and internal_staff KB, and receives 403 on all ungranted permissions.
    """
    role_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None

    try:
        role_resp = await client.post(
            "/roles",
            json={
                "name": f"ScopedAnalyst-{uuid.uuid4().hex[:6]}",
                "description": "Read-only org tickets and internal KB",
                "permission_slugs": ["ticket.read:org", "kb.read:internal_staff"],
            },
            headers=alice_headers,
        )
        assert role_resp.status_code == 201
        role_id = uuid.UUID(role_resp.json()["id"])

        email = f"analyst-{uuid.uuid4().hex[:8]}@orga.com"
        user_resp = await client.post(
            "/users",
            json={
                "email": email,
                "full_name": "Scoped Analyst",
                "password": "Password123!",
                "role_id": str(role_id),
            },
            headers=alice_headers,
        )
        assert user_resp.status_code == 201
        user_id = uuid.UUID(user_resp.json()["id"])

        login_resp = await client.post(
            "/auth/login",
            json={"email": email, "password": "Password123!"},
        )
        assert login_resp.status_code == 200
        analyst_headers = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}

        # Granted permissions succeed
        assert (await client.get("/tickets", headers=analyst_headers)).status_code == 200
        kb_ok = await client.post(
            "/kb/search",
            json={"query": "HMAC", "access_level": "internal_staff"},
            headers=analyst_headers,
        )
        assert kb_ok.status_code == 200

        # Ungranted permissions are strictly 403 FORBIDDEN
        assert (
            await client.post(
                "/kb/search",
                json={"query": "Disaster", "access_level": "admin_only"},
                headers=analyst_headers,
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/tickets/{CHARLIE_TICKET_ID}/notes",
                json={"note": "Unauthorized note"},
                headers=analyst_headers,
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/invoices/{CHARLIE_INVOICE_ID}/refund",
                json={
                    "amount": "25.00",
                    "reason": "Unauthorized refund",
                    "idempotency_key": f"analyst-deny-{uuid.uuid4()}",
                },
                headers=analyst_headers,
            )
        ).status_code == 403
        assert (await client.get("/roles", headers=analyst_headers)).status_code == 403
        assert (await client.get("/users", headers=analyst_headers)).status_code == 403
        assert (await client.get("/audit-logs", headers=analyst_headers)).status_code == 403
    finally:
        if user_id is not None:
            async with async_session_factory() as db:
                await set_db_tenant_context(db, ORG_A_ID)
                await db.execute(
                    delete(AuditLog).where(
                        AuditLog.org_id == ORG_A_ID,
                        AuditLog.resource_id.in_([x for x in (user_id, role_id) if x is not None]),
                    )
                )
                await db.execute(delete(User).where(User.id == user_id, User.org_id == ORG_A_ID))
                await db.commit()
        if role_id is not None:
            await client.delete(f"/roles/{role_id}", headers=alice_headers)
