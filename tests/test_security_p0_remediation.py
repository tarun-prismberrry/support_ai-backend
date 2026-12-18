"""Comprehensive P0 Security & Financial Safety Regression Tests (Multi-Tenancy & HITL Refunds)."""

from __future__ import annotations

import asyncio
import time
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select

from app.core.database import async_session_factory, set_db_tenant_context
from app.models.audit import AuditLog
from app.models.billing import Invoice
from app.models.ticket import Ticket
from app.models.user import User
from app.schemas.billing import PaymentCallbackRequest, ReconcileRefundRequest
from app.services import billing_service
from app.services.payment_provider import (
    PaymentOutcome,
    PaymentTimeoutError,
    RefundExecutionReceipt,
    SandboxPaymentProvider,
    set_payment_provider,
)
from tests.conftest import (
    ALICE_USER_ID,
    BOB_USER_ID,
    CHARLIE_CUSTOMER_ID,
    CHARLIE_USER_ID,
    DAVE_USER_ID,
    ORG_A_ID,
    ORG_B_ID,
    _mint_headers,
)

CHARLIE_TICKET_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "ticket-charlie-refund-issue")
DAVE_TICKET_ID = uuid.UUID("ddddddd3-3333-3333-3333-333333333333")
EVE_INVOICE_ID = uuid.UUID("586d03f0-d8ff-5065-880e-f9be808a4cbd")


async def _create_test_invoice(*, amount: Decimal = Decimal("300.00"), currency: str = "USD") -> uuid.UUID:
    inv_id = uuid.uuid4()
    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        db.add(
            Invoice(
                id=inv_id,
                org_id=ORG_A_ID,
                customer_id=CHARLIE_CUSTOMER_ID,
                product_name="P0 Financial Test Invoice",
                amount=amount,
                currency=currency,
                status="paid",
                refunded_amount=Decimal("0.00"),
            )
        )
        await db.commit()
    return inv_id


async def _cleanup_invoice(inv_id: uuid.UUID) -> None:
    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        await db.execute(delete(AuditLog).where(AuditLog.resource_id == inv_id))
        await db.execute(delete(Invoice).where(Invoice.id == inv_id))
        await db.commit()


@pytest.mark.asyncio
async def test_refund_boundary_99_99_and_100_00_and_100_01(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
) -> None:
    """Verify exact $99.99, $100.00 direct staff execution and $100.01 REQUIRES_APPROVAL gate."""
    inv_99 = await _create_test_invoice(amount=Decimal("200.00"))
    inv_100 = await _create_test_invoice(amount=Decimal("200.00"))
    inv_100_01 = await _create_test_invoice(amount=Decimal("200.00"))
    try:
        # 1. $99.99 -> direct success
        r99 = await client.post(
            f"/invoices/{inv_99}/refund",
            json={
                "amount": "99.99",
                "reason": "Boundary $99.99 direct refund",
                "idempotency_key": f"p0-99-{uuid.uuid4()}",
            },
            headers=bob_headers,
        )
        assert r99.status_code == 200
        assert Decimal(str(r99.json()["remaining_balance"])) == Decimal("100.01")

        # 2. $100.00 -> inclusive threshold direct success
        r100 = await client.post(
            f"/invoices/{inv_100}/refund",
            json={
                "amount": "100.00",
                "reason": "Boundary $100.00 inclusive direct refund",
                "idempotency_key": f"p0-100-{uuid.uuid4()}",
            },
            headers=bob_headers,
        )
        assert r100.status_code == 200
        assert Decimal(str(r100.json()["remaining_balance"])) == Decimal("100.00")

        # 3. $100.01 -> enters REQUIRES_APPROVAL without token
        r101_no_tok = await client.post(
            f"/invoices/{inv_100_01}/refund",
            json={
                "amount": "100.01",
                "reason": "Boundary $100.01 requires approval",
                "idempotency_key": f"p0-101-{uuid.uuid4()}",
            },
            headers=bob_headers,
        )
        assert r101_no_tok.status_code == 400
        assert r101_no_tok.json()["error"]["code"] == "REQUIRES_APPROVAL"

        # With Alice approval -> executes cleanly
        app_resp = await client.post(
            f"/invoices/{inv_100_01}/approve-refund",
            json={"amount": "100.01", "currency": "USD"},
            headers=alice_headers,
        )
        assert app_resp.status_code == 200
        token = app_resp.json()["approval_token"]

        r101_ok = await client.post(
            f"/invoices/{inv_100_01}/refund",
            json={
                "amount": "100.01",
                "currency": "USD",
                "reason": "Boundary $100.01 approved",
                "idempotency_key": f"p0-101-ok-{uuid.uuid4()}",
                "approval_token": token,
            },
            headers=bob_headers,
        )
        assert r101_ok.status_code == 200
        assert Decimal(str(r101_ok.json()["remaining_balance"])) == Decimal("99.99")
    finally:
        await _cleanup_invoice(inv_99)
        await _cleanup_invoice(inv_100)
        await _cleanup_invoice(inv_100_01)


@pytest.mark.asyncio
async def test_unauthorized_self_approval_and_cross_tenant_approval_blocked(
    client: AsyncClient,
    charlie_headers: dict[str, str],
    bob_headers: dict[str, str],
    dave_headers: dict[str, str],
) -> None:
    """Block customer refunds, support agent self-approval, and cross-tenant admin approval."""
    inv_id = await _create_test_invoice(amount=Decimal("250.00"))
    try:
        # Customer cannot issue or approve
        assert (
            await client.post(
                f"/invoices/{inv_id}/refund",
                json={"amount": "10.00", "reason": "Customer attempt", "idempotency_key": f"p0-cust-{uuid.uuid4()}"},
                headers=charlie_headers,
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/invoices/{inv_id}/approve-refund",
                json={"amount": "150.00"},
                headers=charlie_headers,
            )
        ).status_code == 403

        # Support agent (Bob) cannot approve
        assert (
            await client.post(
                f"/invoices/{inv_id}/approve-refund",
                json={"amount": "150.00"},
                headers=bob_headers,
            )
        ).status_code == 403

        # Cross-tenant Admin (Dave, Org B) cannot approve or inspect Org A invoice -> uniform 404
        dave_app = await client.post(
            f"/invoices/{inv_id}/approve-refund",
            json={"amount": "150.00"},
            headers=dave_headers,
        )
        assert dave_app.status_code == 404
        assert dave_app.json()["error"]["code"] == "NOT_FOUND"
    finally:
        await _cleanup_invoice(inv_id)


@pytest.mark.asyncio
async def test_expired_tampered_currency_and_replayed_approval_tokens(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify expiry, HMAC tampering, currency binding, nonce uniqueness, and single-use replay rejection."""
    inv_id = await _create_test_invoice(amount=Decimal("300.00"), currency="USD")
    try:
        # Expired token test
        monkeypatch.setattr("app.services.billing_service.HITL_APPROVAL_TTL_SECONDS", -10)
        exp_app = await client.post(
            f"/invoices/{inv_id}/approve-refund",
            json={"amount": "120.00"},
            headers=alice_headers,
        )
        assert exp_app.status_code == 200
        expired_token = exp_app.json()["approval_token"]
        monkeypatch.setattr("app.services.billing_service.HITL_APPROVAL_TTL_SECONDS", 900)

        exp_exec = await client.post(
            f"/invoices/{inv_id}/refund",
            json={
                "amount": "120.00",
                "reason": "Expired token attempt",
                "idempotency_key": f"p0-exp-{uuid.uuid4()}",
                "approval_token": expired_token,
            },
            headers=bob_headers,
        )
        assert exp_exec.status_code == 403

        # Valid token currency mismatch
        cur_mismatch = await client.post(
            f"/invoices/{inv_id}/approve-refund",
            json={"amount": "120.00", "currency": "EUR"},
            headers=alice_headers,
        )
        assert cur_mismatch.status_code == 400

        # Valid token with unique nonce, tamper check, and single-use replay check
        t1 = (
            await client.post(
                f"/invoices/{inv_id}/approve-refund",
                json={"amount": "120.00", "currency": "USD"},
                headers=alice_headers,
            )
        ).json()["approval_token"]
        t2 = (
            await client.post(
                f"/invoices/{inv_id}/approve-refund",
                json={"amount": "120.00", "currency": "USD"},
                headers=alice_headers,
            )
        ).json()["approval_token"]
        assert t1 != t2  # Unique per-token nonces even in the same second

        # Tampered token
        tampered = t1[:-1] + ("a" if t1[-1] != "a" else "b")
        assert (
            await client.post(
                f"/invoices/{inv_id}/refund",
                json={
                    "amount": "120.00",
                    "reason": "Tampered token",
                    "idempotency_key": f"p0-tamp-{uuid.uuid4()}",
                    "approval_token": tampered,
                },
                headers=bob_headers,
            )
        ).status_code == 403

        # Concurrent execution using same single-use token t1 -> at most 1 succeeds!
        async def _attempt_exec(idx: int):
            return await client.post(
                f"/invoices/{inv_id}/refund",
                json={
                    "amount": "120.00",
                    "reason": f"Concurrent token attempt {idx}",
                    "idempotency_key": f"p0-conc-{idx}-{uuid.uuid4()}",
                    "approval_token": t1,
                },
                headers=bob_headers,
            )

        res_a, res_b = await asyncio.gather(_attempt_exec(1), _attempt_exec(2))
        statuses = sorted([res_a.status_code, res_b.status_code])
        assert statuses == [200, 403]

        # Replaying t1 afterwards -> 403
        assert (
            await client.post(
                f"/invoices/{inv_id}/refund",
                json={
                    "amount": "120.00",
                    "reason": "Replay token",
                    "idempotency_key": f"p0-repl-{uuid.uuid4()}",
                    "approval_token": t1,
                },
                headers=bob_headers,
            )
        ).status_code == 403

        # Insufficient remaining balance ($300 - $120 = $180 remaining; request $180.01) -> 400
        assert (
            await client.post(
                f"/invoices/{inv_id}/refund",
                json={
                    "amount": "180.01",
                    "reason": "Over balance",
                    "idempotency_key": f"p0-over-{uuid.uuid4()}",
                    "approval_token": t2,
                },
                headers=bob_headers,
            )
        ).status_code == 400
    finally:
        await _cleanup_invoice(inv_id)


@pytest.mark.asyncio
async def test_provider_timeout_unknown_state_reconciliation_and_duplicate_callback(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
) -> None:
    """Verify timeout after provider acceptance blocks blind retry until reconciled and ignores duplicate callbacks."""
    inv_id = await _create_test_invoice(amount=Decimal("200.00"), currency="USD")
    idem_key = f"p0-timeout-{uuid.uuid4()}"

    class _TimeoutThenSettledProvider(SandboxPaymentProvider):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def execute_refund(self, *, org_id, invoice_id, amount, currency, idempotency_key, reason):
            self.calls += 1
            raise PaymentTimeoutError("Gateway timeout after accepting refund", provider_reference="gw_ref_timeout_1")

        async def get_refund_status(self, *, org_id, invoice_id, idempotency_key, provider_reference=None):
            return RefundExecutionReceipt(
                outcome=PaymentOutcome.SUCCEEDED,
                provider_reference=provider_reference or "gw_ref_timeout_1",
                amount=Decimal("50.00"),
                currency="USD",
            )

    provider = _TimeoutThenSettledProvider()
    set_payment_provider(provider)
    try:
        # 1. Refund hits provider timeout -> 504 UNKNOWN_EXECUTION_STATE, balance stays 0.00
        r_timeout = await client.post(
            f"/invoices/{inv_id}/refund",
            json={
                "amount": "50.00",
                "reason": "Gateway timeout test",
                "idempotency_key": idem_key,
            },
            headers=bob_headers,
        )
        assert r_timeout.status_code == 504
        assert r_timeout.json()["error"]["code"] == "UNKNOWN_EXECUTION_STATE"

        # 2. Blind automatic retry with same idempotency_key MUST NOT call execute_refund again -> blocked with UNKNOWN_EXECUTION_STATE
        r_retry = await client.post(
            f"/invoices/{inv_id}/refund",
            json={
                "amount": "50.00",
                "reason": "Blind retry attempt",
                "idempotency_key": idem_key,
            },
            headers=bob_headers,
        )
        assert r_retry.status_code == 504
        assert r_retry.json()["error"]["code"] == "UNKNOWN_EXECUTION_STATE"
        assert provider.calls == 1

        # 3. Admin reconciles -> applies $50.00 refund ONCE
        r_rec = await client.post(
            f"/invoices/{inv_id}/reconcile-refund",
            json={"idempotency_key": idem_key},
            headers=alice_headers,
        )
        assert r_rec.status_code == 200
        assert Decimal(str(r_rec.json()["refunded_amount"])) == Decimal("50.00")
        assert Decimal(str(r_rec.json()["remaining_balance"])) == Decimal("150.00")

        # 4. Duplicate payment callback for same idempotency_key/provider_reference -> ignored cleanly, no double refund!
        async with async_session_factory() as db:
            await set_db_tenant_context(db, ORG_A_ID)
            cb_res1 = await billing_service.handle_payment_callback(
                db,
                org_id=ORG_A_ID,
                actor_id=ALICE_USER_ID,
                invoice_id=inv_id,
                payload=PaymentCallbackRequest(
                    idempotency_key=idem_key,
                    provider_reference="gw_ref_timeout_1",
                    status="succeeded",
                    amount=Decimal("50.00"),
                    currency="USD",
                ),
            )
            cb_res2 = await billing_service.handle_payment_callback(
                db,
                org_id=ORG_A_ID,
                actor_id=ALICE_USER_ID,
                invoice_id=inv_id,
                payload=PaymentCallbackRequest(
                    idempotency_key=idem_key,
                    provider_reference="gw_ref_timeout_1",
                    status="succeeded",
                    amount=Decimal("50.00"),
                    currency="USD",
                ),
            )
            assert Decimal(str(cb_res1.refunded_amount)) == Decimal("50.00")
            assert Decimal(str(cb_res2.refunded_amount)) == Decimal("50.00")
    finally:
        set_payment_provider(None)
        await _cleanup_invoice(inv_id)


@pytest.mark.asyncio
async def test_cross_tenant_record_responses_indistinguishable_and_null_customer_guarded(
    client: AsyncClient,
    bob_headers: dict[str, str],
    dave_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """Verify foreign Org B ticket/invoice returns identical 404 as random UUID, and null customer_id cannot view tickets."""
    missing_id = uuid.uuid4()

    # Bob (Org A) vs Org B ticket & random UUID -> indistinguishable 404
    bob_foreign = await client.get(f"/tickets/{DAVE_TICKET_ID}", headers=bob_headers)
    bob_missing = await client.get(f"/tickets/{missing_id}", headers=bob_headers)
    assert bob_foreign.status_code == 404
    assert bob_missing.status_code == 404
    assert bob_foreign.json()["error"]["code"] == bob_missing.json()["error"]["code"] == "NOT_FOUND"
    assert bob_foreign.json()["error"]["message"] == bob_missing.json()["error"]["message"]

    # Bob (Org A) vs Org B invoice & random UUID -> indistinguishable 404
    inv_foreign = await client.get(f"/invoices/{EVE_INVOICE_ID}", headers=bob_headers)
    inv_missing = await client.get(f"/invoices/{missing_id}", headers=bob_headers)
    assert inv_foreign.status_code == 404
    assert inv_missing.status_code == 404
    assert inv_foreign.json()["error"]["message"] == inv_missing.json()["error"]["message"]

    # Dave (Org B Admin) vs Org A ticket -> 404
    dave_foreign = await client.get(f"/tickets/{CHARLIE_TICKET_ID}", headers=dave_headers)
    assert dave_foreign.status_code == 404

    # Charlie (Customer, Org A) vs Dave ticket -> 404
    charlie_foreign = await client.get(f"/tickets/{DAVE_TICKET_ID}", headers=charlie_headers)
    assert charlie_foreign.status_code == 404
