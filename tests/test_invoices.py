"""
Invoices & HITL Refund Pipeline Integration Tests (CONTRACTS.md §6.1-6.2 & §8).
Tests invoice queries, approval tokens, HMAC verification, balance checks, and idempotency replay.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select

from app.core.config import Settings
from app.core.database import async_session_factory, set_db_tenant_context
from app.core.redis import get_redis_client
from app.core.security import sign_internal_headers
from app.models.billing import Invoice
from app.models.tenant import Role, RolePermission
from app.models.user import User
from app.services.billing_service import HITL_DECISIONS_STREAM
from tests.conftest import ALICE_USER_ID, BOB_USER_ID, ORG_A_ID, ORG_B_ID, _mint_headers

# Charlie's flagship $250 invoice ID from seed.py
CHARLIE_INVOICE_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "invoice-charlie-refund-target")


@pytest.mark.asyncio
async def test_customer_views_own_invoices(client: AsyncClient, charlie_headers: dict[str, str]) -> None:
    """Customer can view their own billing history."""
    response = await client.get("/invoices", headers=charlie_headers)
    assert response.status_code == 200
    payload = response.json()
    invoices = payload["items"]
    assert payload["total_count"] >= len(invoices) > 0
    # Every invoice must belong to Charlie
    for inv in invoices:
        assert inv["customer_id"] == "ccccccc2-2222-2222-2222-222222222222"


@pytest.mark.asyncio
async def test_cross_tenant_invoice_isolation(client: AsyncClient, dave_headers: dict[str, str]) -> None:
    """Org B Admin (Dave) cannot access Org A invoices (must return 404)."""
    response = await client.get(f"/invoices/{CHARLIE_INVOICE_ID}", headers=dave_headers)
    assert response.status_code == 404
    data = response.json()
    assert data["error"]["code"] == "NOT_FOUND"


@pytest.mark.asyncio
async def test_refund_over_100_requires_hitl_approval(client: AsyncClient, bob_headers: dict[str, str]) -> None:
    """Refunding > $100 without an approval token must be rejected with REQUIRES_APPROVAL."""
    payload = {
        "amount": "250.00",
        "reason": "Customer cancellation within policy window",
        "idempotency_key": f"test-no-approval-{uuid.uuid4()}",
    }
    response = await client.post(f"/invoices/{CHARLIE_INVOICE_ID}/refund", json=payload, headers=bob_headers)
    assert response.status_code == 400
    data = response.json()
    assert data["error"]["code"] == "REQUIRES_APPROVAL"
    assert "Refund amount $250.00 exceeds threshold $100.00" in data["error"]["message"]


@pytest.mark.asyncio
async def test_full_hitl_refund_workflow(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
) -> None:
    """
    End-to-End HITL Refund Pipeline:
    1. Admin Alice generates HMAC approval token for a $250 invoice.
    2. Support Agent Bob submits the refund with the valid approval token.
    3. Operation succeeds: remaining balance drops to $0.00.
    4. Repeating the exact request replays idempotently from cache.
    """
    # Create an isolated test invoice so Charlie's seeded flagship invoice remains untouched
    test_inv_id = uuid.uuid4()
    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        test_inv = Invoice(
            id=test_inv_id,
            org_id=ORG_A_ID,
            customer_id=uuid.UUID("ccccccc2-2222-2222-2222-222222222222"),
            product_name="HITL Test Cloud Service",
            amount=Decimal("250.00"),
            currency="USD",
            status="paid",
            refunded_amount=Decimal("0.00"),
        )
        db.add(test_inv)
        await db.commit()

    # 1. Admin approves refund
    approve_resp = await client.post(
        f"/invoices/{test_inv_id}/approve-refund",
        json={"amount": "250.00"},
        headers=alice_headers,
    )
    assert approve_resp.status_code == 200
    approval_data = approve_resp.json()
    approval_token = approval_data["approval_token"]
    assert approval_token is not None

    # 2. Agent executes refund with valid approval token
    idempotency_key = f"hitl-test-{uuid.uuid4()}"
    refund_payload = {
        "amount": "250.00",
        "reason": "Customer switched to monthly subscription",
        "approval_token": approval_token,
        "idempotency_key": idempotency_key,
    }
    refund_resp = await client.post(
        f"/invoices/{test_inv_id}/refund",
        json=refund_payload,
        headers=bob_headers,
    )
    assert refund_resp.status_code == 200
    result = refund_resp.json()
    assert result["status"] == "refunded"
    assert Decimal(str(result["amount"])) == Decimal("250.00")
    assert Decimal(str(result["remaining_balance"])) == Decimal("0.00")

    # 3. Idempotency Replay Test: re-submitting with identical idempotency_key
    replay_resp = await client.post(
        f"/invoices/{test_inv_id}/refund",
        json=refund_payload,
        headers=bob_headers,
    )
    assert replay_resp.status_code == 200
    replay_result = replay_resp.json()
    assert replay_result["idempotency_key"] == idempotency_key
    assert "previously processed" in replay_result["message"]


@pytest.mark.asyncio
async def test_refund_approve_permission_separation_and_separation_of_duties(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
) -> None:
    """Support_Agent Bob (refund.issue only) cannot approve/reject refunds; self-approval blocked."""
    # Bob lacks 'refund.approve' -> 403 on both approve-refund and reject-refund
    approve_bob = await client.post(
        f"/api/v1/invoices/{CHARLIE_INVOICE_ID}/approve-refund",
        json={"amount": "150.00"},
        headers=bob_headers,
    )
    assert approve_bob.status_code == 403

    reject_bob = await client.post(
        f"/api/v1/invoices/{CHARLIE_INVOICE_ID}/reject-refund",
        json={"amount": "150.00", "reason": "Insufficient proof"},
        headers=bob_headers,
    )
    assert reject_bob.status_code == 403

    # Separation of duties: Alice cannot approve a request where requested_by == Alice
    self_approve = await client.post(
        f"/api/v1/invoices/{CHARLIE_INVOICE_ID}/approve-refund",
        json={"amount": "150.00", "requested_by": str(ALICE_USER_ID)},
        headers=alice_headers,
    )
    assert self_approve.status_code == 403


@pytest.mark.asyncio
async def test_live_financial_auth_blocks_revoked_permission_even_with_stale_redis_cache(
    client: AsyncClient,
    alice_headers: dict[str, str],
) -> None:
    """Financial routes bypass stale 300s Redis cache and block revoked roles immediately."""
    # Create a custom user & role with 'refund.issue' first, warm Redis cache via /auth/me,
    # then drop the role's permission in DB WITHOUT clearing Redis cache -> /refund must 403.
    role_resp = await client.post(
        "/api/v1/roles",
        headers=alice_headers,
        json={
            "name": f"TempBilling-{uuid.uuid4().hex[:6]}",
            "description": "Temp role for stale cache test",
            "permission_slugs": ["refund.issue"],
        },
    )
    assert role_resp.status_code == 201
    role_id = uuid.UUID(role_resp.json()["id"])

    user_resp = await client.post(
        "/api/v1/users",
        headers=alice_headers,
        json={
            "email": f"temp-billing-{uuid.uuid4().hex[:6]}@orga.com",
            "full_name": "Temp Billing User",
            "password": "Password123!",
            "role_id": str(role_id),
        },
    )
    assert user_resp.status_code == 201
    temp_user_id = uuid.UUID(user_resp.json()["id"])
    temp_headers = _mint_headers(temp_user_id)

    try:
        # Warm Redis cache with 'refund.issue'
        me_resp = await client.get("/api/v1/auth/me", headers=temp_headers)
        assert me_resp.status_code == 200
        assert "refund.issue" in me_resp.json()["permissions"]

        # Revoke 'refund.issue' directly in DB (simulating stale Redis cache)
        async with async_session_factory() as db:
            await set_db_tenant_context(db, ORG_A_ID)
            from sqlalchemy import delete
            await db.execute(delete(RolePermission).where(RolePermission.role_id == role_id))
            await db.commit()

        # Stale Redis cache still returns 'refund.issue' on /auth/me,
        # but live financial authorization on /refund MUST reject with 403!
        stale_me = await client.get("/api/v1/auth/me", headers=temp_headers)
        assert "refund.issue" in stale_me.json()["permissions"]

        refund_resp = await client.post(
            f"/api/v1/invoices/{CHARLIE_INVOICE_ID}/refund",
            headers=temp_headers,
            json={
                "amount": "10.00",
                "reason": "Stale cache security check",
                "idempotency_key": f"stale-cache-{uuid.uuid4()}",
            },
        )
        assert refund_resp.status_code == 403
    finally:
        async with async_session_factory() as db:
            await set_db_tenant_context(db, ORG_A_ID)
            user_obj = (await db.execute(select(User).where(User.id == temp_user_id))).scalar_one_or_none()
            if user_obj:
                await db.delete(user_obj)
            role_obj = (await db.execute(select(Role).where(Role.id == role_id))).scalar_one_or_none()
            if role_obj:
                await db.delete(role_obj)
            await db.commit()


@pytest.mark.asyncio
async def test_internal_refund_endpoint_and_hitl_decision_dispatch(
    client: AsyncClient,
    alice_headers: dict[str, str],
) -> None:
    """
    Verifies POST /api/v1/internal/invoices/{id}/refund HMAC timestamped signing,
    skew/tamper/replay rejection, live RBAC, and single-use HITL decision dispatch.
    """
    redis_client = get_redis_client()
    await redis_client.delete(HITL_DECISIONS_STREAM)

    test_inv_id = uuid.uuid4()
    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        db.add(
            Invoice(
                id=test_inv_id,
                org_id=ORG_A_ID,
                customer_id=uuid.UUID("ccccccc2-2222-2222-2222-222222222222"),
                product_name="Internal Refund Test Product",
                amount=Decimal("200.00"),
                currency="USD",
                status="paid",
                refunded_amount=Decimal("0.00"),
            )
        )
        await db.commit()

    internal_path = f"/api/v1/internal/invoices/{test_inv_id}/refund"

    def signed_post_args(body_dict: dict, *, service_id: str = "mcp-service", timestamp: int | None = None):
        raw_body = json.dumps(body_dict).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            **sign_internal_headers(
                service_id=service_id,
                method="POST",
                path=internal_path,
                body=raw_body,
                timestamp=timestamp,
            ),
        }
        return raw_body, headers

    # 1. Missing HMAC headers -> 401
    missing_hdr_resp = await client.post(
        internal_path,
        json={
            "actor_id": str(BOB_USER_ID),
            "org_id": str(ORG_A_ID),
            "amount": "25.00",
            "reason": "Missing internal signature",
            "idempotency_key": f"int-bad-{uuid.uuid4()}",
        },
    )
    assert missing_hdr_resp.status_code == 401

    # 2. Expired timestamp (>60s skew) -> 401
    expired_body, expired_headers = signed_post_args(
        {
            "actor_id": str(BOB_USER_ID),
            "org_id": str(ORG_A_ID),
            "amount": "25.00",
            "reason": "Expired signature test",
            "idempotency_key": f"int-exp-{uuid.uuid4()}",
        },
        timestamp=int(time.time()) - 120,
    )
    assert (await client.post(internal_path, content=expired_body, headers=expired_headers)).status_code == 401

    # 3. Unknown service ID -> 401
    unk_body, unk_headers = signed_post_args(
        {
            "actor_id": str(BOB_USER_ID),
            "org_id": str(ORG_A_ID),
            "amount": "25.00",
            "reason": "Unknown service ID test",
            "idempotency_key": f"int-unk-{uuid.uuid4()}",
        },
        service_id="rogue-service",
    )
    assert (await client.post(internal_path, content=unk_body, headers=unk_headers)).status_code == 401

    # 4. Tampered body (signature mismatch) -> 401
    orig_body, orig_headers = signed_post_args(
        {
            "actor_id": str(BOB_USER_ID),
            "org_id": str(ORG_A_ID),
            "amount": "25.00",
            "reason": "Original amount",
            "idempotency_key": f"int-tamper-{uuid.uuid4()}",
        }
    )
    tampered_body = orig_body.replace(b'"25.00"', b'"99.00"')
    assert (await client.post(internal_path, content=tampered_body, headers=orig_headers)).status_code == 401

    # 5. Valid signed request + Bob <= $100 executes cleanly, and exact replay is blocked (401)
    idem_key = f"int-ok-{uuid.uuid4()}"
    ok_body, ok_headers = signed_post_args(
        {
            "actor_id": str(BOB_USER_ID),
            "org_id": str(ORG_A_ID),
            "amount": "50.00",
            "reason": "Autonomous <= $100 MCP refund",
            "idempotency_key": idem_key,
        }
    )
    ok_resp = await client.post(internal_path, content=ok_body, headers=ok_headers)
    assert ok_resp.status_code == 200
    assert Decimal(str(ok_resp.json()["remaining_balance"])) == Decimal("150.00")

    replay_sig_resp = await client.post(internal_path, content=ok_body, headers=ok_headers)
    assert replay_sig_resp.status_code == 401

    # 6. Internal > $100 without approval_token -> 400 REQUIRES_APPROVAL
    hitl_body, hitl_headers = signed_post_args(
        {
            "actor_id": str(BOB_USER_ID),
            "org_id": str(ORG_A_ID),
            "amount": "150.00",
            "reason": "Needs HITL approval",
            "idempotency_key": f"int-hitl-{uuid.uuid4()}",
        }
    )
    req_app_resp = await client.post(internal_path, content=hitl_body, headers=hitl_headers)
    assert req_app_resp.status_code == 400
    assert req_app_resp.json()["error"]["code"] == "REQUIRES_APPROVAL"

    # 4. Alice approves paused Orchestrator execution -> dispatches stream:hitl_decisions; replay -> 409
    exec_id = uuid.uuid4()
    job_id = uuid.uuid4()
    thread_id = uuid.uuid4()
    approve_resp = await client.post(
        f"/api/v1/invoices/{test_inv_id}/approve-refund",
        headers=alice_headers,
        json={
            "amount": "150.00",
            "requested_by": str(BOB_USER_ID),
            "job_id": str(job_id),
            "execution_id": str(exec_id),
            "thread_id": str(thread_id),
            "mode": "customer",
        },
    )
    assert approve_resp.status_code == 200
    app_data = approve_resp.json()
    assert app_data["resume_dispatched"] is True
    assert app_data["decision_id"] is not None

    # Duplicate decision for same execution_id -> 409 CONFLICT
    dup_resp = await client.post(
        f"/api/v1/invoices/{test_inv_id}/reject-refund",
        headers=alice_headers,
        json={
            "amount": "150.00",
            "reason": "Duplicate decision attempt",
            "job_id": str(job_id),
            "execution_id": str(exec_id),
            "thread_id": str(thread_id),
            "mode": "customer",
        },
    )
    assert dup_resp.status_code == 409

    # Fresh paused execution rejected -> invoice balance stays $150.00, stream gets decision='rejected'
    exec_id_2 = uuid.uuid4()
    reject_resp = await client.post(
        f"/api/v1/invoices/{test_inv_id}/reject-refund",
        headers=alice_headers,
        json={
            "amount": "150.00",
            "reason": "Outside refund policy window",
            "requested_by": str(BOB_USER_ID),
            "execution_id": str(exec_id_2),
            "thread_id": str(thread_id),
            "mode": "customer",
        },
    )
    assert reject_resp.status_code == 200
    assert reject_resp.json()["status"] == "rejected"
    assert reject_resp.json()["resume_dispatched"] is True

    stream_entries = await redis_client.xrange(HITL_DECISIONS_STREAM, count=10)
    assert len(stream_entries) == 2
    decisions = [
        json.loads((f[b"payload"] if b"payload" in f else f["payload"]).decode("utf-8"))
        for _id, f in stream_entries
    ]
    assert decisions[0]["decision"] == "approved"
    assert decisions[0]["mode"] == "customer"
    assert decisions[1]["decision"] == "rejected"
    assert decisions[1]["approval_token"] is None


@pytest.mark.asyncio
async def test_internal_hmac_replay_fails_closed_on_redis_error(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding B-1: Redis failure during HMAC replay check returns 503 SERVICE_UNAVAILABLE."""

    class BrokenRedis:
        async def set(self, *_args, **_kwargs):
            raise ConnectionError("Redis unreachable")

    monkeypatch.setattr("app.api.v1.internal.get_redis_client", lambda: BrokenRedis())

    internal_path = f"/api/v1/internal/invoices/{CHARLIE_INVOICE_ID}/refund"
    raw_body = json.dumps(
        {
            "actor_id": str(BOB_USER_ID),
            "org_id": str(ORG_A_ID),
            "amount": "10.00",
            "reason": "Redis outage test",
            "idempotency_key": f"b1-redis-down-{uuid.uuid4()}",
        }
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        **sign_internal_headers(
            service_id="mcp-service",
            method="POST",
            path=internal_path,
            body=raw_body,
        ),
    }

    resp = await client.post(internal_path, content=raw_body, headers=headers)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_production_settings_reject_default_secrets_and_enforce_pool_budget() -> None:
    """Findings B-2 & B-7: Settings enforce 5/5 pool defaults and reject dev secrets in production."""
    dev_settings = Settings(_env_file=None)
    assert dev_settings.DB_POOL_SIZE == 5
    assert dev_settings.DB_MAX_OVERFLOW == 5

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            ENVIRONMENT="production",
            JWT_SECRET_KEY="dev-secret-key-change-in-production-min-32-chars",
            INTERNAL_SERVICE_KEY="prod-strong-secret-key-at-least-32-characters",
        )

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            ENVIRONMENT="production",
            JWT_SECRET_KEY="prod-strong-jwt-secret-key-at-least-32-chars",
            INTERNAL_SERVICE_KEY="",
        )

    prod_ok = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        JWT_SECRET_KEY="prod-strong-jwt-secret-key-at-least-32-chars",
        INTERNAL_SERVICE_KEY="prod-strong-internal-secret-key-32-plus-chars",
    )
    assert prod_ok.ENVIRONMENT == "production"


def test_use_rds_toggle_routes_between_rds_and_local_postgres() -> None:
    """USE_RDS=true preserves configured RDS URLs; USE_RDS=false switches to LOCAL_DATABASE_*."""
    rds_cfg = Settings(
        _env_file=None,
        USE_RDS=True,
        DATABASE_URL="postgresql+asyncpg://app_user:app_pass@rds.example.com:5432/support_ai_db",
        DATABASE_ADMIN_URL="postgresql+asyncpg://postgres:pw@rds.example.com:5432/support_ai_db",
    )
    assert "rds.example.com" in rds_cfg.DATABASE_URL
    assert "rds.example.com" in rds_cfg.migration_database_url

    local_cfg = Settings(
        _env_file=None,
        USE_RDS=False,
        DATABASE_URL="postgresql+asyncpg://app_user:app_pass@rds.example.com:5432/support_ai_db",
        DATABASE_ADMIN_URL="postgresql+asyncpg://postgres:pw@rds.example.com:5432/support_ai_db",
        LOCAL_DATABASE_URL="postgresql+asyncpg://app_user:app_pass@localhost:5433/support_ai_db",
        LOCAL_DATABASE_ADMIN_URL="postgresql+asyncpg://postgres:postgres@localhost:5433/support_ai_db",
    )
    assert local_cfg.DATABASE_URL == "postgresql+asyncpg://app_user:app_pass@localhost:5433/support_ai_db"
    assert (
        local_cfg.migration_database_url
        == "postgresql+asyncpg://postgres:postgres@localhost:5433/support_ai_db"
    )


@pytest.mark.asyncio
async def test_concurrent_identical_refunds_execute_exactly_once(
    client: AsyncClient,
    bob_headers: dict[str, str],
) -> None:
    """Finding B-3: Concurrent identical issue_refund calls serialize and refund only once."""
    test_inv_id = uuid.uuid4()
    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        db.add(
            Invoice(
                id=test_inv_id,
                org_id=ORG_A_ID,
                customer_id=uuid.UUID("ccccccc2-2222-2222-2222-222222222222"),
                product_name="Concurrent Refund Lock Test",
                amount=Decimal("100.00"),
                currency="USD",
                status="paid",
                refunded_amount=Decimal("0.00"),
            )
        )
        await db.commit()

    idem_key = f"concurrent-{uuid.uuid4()}"
    payload = {
        "amount": "50.00",
        "reason": "Concurrent duplicate check",
        "idempotency_key": idem_key,
    }

    r1, r2 = await asyncio.gather(
        client.post(f"/api/v1/invoices/{test_inv_id}/refund", json=payload, headers=bob_headers),
        client.post(f"/api/v1/invoices/{test_inv_id}/refund", json=payload, headers=bob_headers),
    )
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert Decimal(str(r1.json()["remaining_balance"])) == Decimal("50.00")
    assert Decimal(str(r2.json()["remaining_balance"])) == Decimal("50.00")

    # Verify DB invoice was mutated exactly once and replay does not raise MultipleResultsFound
    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        inv = (await db.execute(select(Invoice).where(Invoice.id == test_inv_id))).scalar_one()
        assert inv.refunded_amount == Decimal("50.00")

    r3 = await client.post(f"/api/v1/invoices/{test_inv_id}/refund", json=payload, headers=bob_headers)
    assert r3.status_code == 200
    assert Decimal(str(r3.json()["remaining_balance"])) == Decimal("50.00")


@pytest.mark.asyncio
async def test_idempotency_key_conflict_on_mismatch_and_org_isolation(
    client: AsyncClient,
    bob_headers: dict[str, str],
    dave_headers: dict[str, str],
) -> None:
    """Finding B-4: Reusing idempotency_key with different invoice/amount returns 409; Org B stays isolated."""
    inv_a1 = uuid.uuid4()
    inv_a2 = uuid.uuid4()
    inv_b1 = uuid.uuid4()

    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        db.add_all(
            [
                Invoice(
                    id=inv_a1,
                    org_id=ORG_A_ID,
                    customer_id=uuid.UUID("ccccccc2-2222-2222-2222-222222222222"),
                    product_name="Idempotency Scope A1",
                    amount=Decimal("100.00"),
                    currency="USD",
                    status="paid",
                    refunded_amount=Decimal("0.00"),
                ),
                Invoice(
                    id=inv_a2,
                    org_id=ORG_A_ID,
                    customer_id=uuid.UUID("ccccccc2-2222-2222-2222-222222222222"),
                    product_name="Idempotency Scope A2",
                    amount=Decimal("100.00"),
                    currency="USD",
                    status="paid",
                    refunded_amount=Decimal("0.00"),
                ),
            ]
        )
        await db.commit()

        await set_db_tenant_context(db, ORG_B_ID)
        db.add(
            Invoice(
                id=inv_b1,
                org_id=ORG_B_ID,
                customer_id=uuid.UUID("eeeeeee2-2222-2222-2222-222222222222"),
                product_name="Idempotency Scope B1",
                amount=Decimal("100.00"),
                currency="USD",
                status="paid",
                refunded_amount=Decimal("0.00"),
            )
        )
        await db.commit()

    shared_key = f"scoped-key-{uuid.uuid4()}"
    ok_resp = await client.post(
        f"/api/v1/invoices/{inv_a1}/refund",
        headers=bob_headers,
        json={"amount": "20.00", "reason": "First refund", "idempotency_key": shared_key},
    )
    assert ok_resp.status_code == 200

    # (a) Different amount with same idempotency_key -> 409 CONFLICT
    diff_amt = await client.post(
        f"/api/v1/invoices/{inv_a1}/refund",
        headers=bob_headers,
        json={"amount": "30.00", "reason": "Changed amount", "idempotency_key": shared_key},
    )
    assert diff_amt.status_code == 409

    # (b) Different invoice_id with same idempotency_key -> 409 CONFLICT
    diff_inv = await client.post(
        f"/api/v1/invoices/{inv_a2}/refund",
        headers=bob_headers,
        json={"amount": "20.00", "reason": "Different invoice", "idempotency_key": shared_key},
    )
    assert diff_inv.status_code == 409

    # (c) Org B (Dave) using identical key on Org B invoice executes independently -> 200 OK
    org_b_resp = await client.post(
        f"/api/v1/invoices/{inv_b1}/refund",
        headers=dave_headers,
        json={"amount": "20.00", "reason": "Org B independent", "idempotency_key": shared_key},
    )
    assert org_b_resp.status_code == 200
    assert Decimal(str(org_b_resp.json()["remaining_balance"])) == Decimal("80.00")


@pytest.mark.asyncio
async def test_hitl_decision_guard_fails_closed_on_redis_error_and_locks_thread_id(
    client: AsyncClient,
    alice_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding B-5: thread_id-only HITL requests are single-use and Redis errors fail closed (503)."""
    test_inv_id = uuid.uuid4()
    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        db.add(
            Invoice(
                id=test_inv_id,
                org_id=ORG_A_ID,
                customer_id=uuid.UUID("ccccccc2-2222-2222-2222-222222222222"),
                product_name="Thread HITL Lock Test",
                amount=Decimal("250.00"),
                currency="USD",
                status="paid",
                refunded_amount=Decimal("0.00"),
            )
        )
        await db.commit()

    thread_only_id = uuid.uuid4()
    r1, r2 = await asyncio.gather(
        client.post(
            f"/api/v1/invoices/{test_inv_id}/approve-refund",
            headers=alice_headers,
            json={"amount": "250.00", "thread_id": str(thread_only_id), "mode": "customer"},
        ),
        client.post(
            f"/api/v1/invoices/{test_inv_id}/reject-refund",
            headers=alice_headers,
            json={
                "amount": "250.00",
                "reason": "Concurrent reject",
                "thread_id": str(thread_only_id),
                "mode": "customer",
            },
        ),
    )
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]

    # Redis outage on a fresh thread_id must fail closed with 503 SERVICE_UNAVAILABLE
    class BrokenRedis:
        async def set(self, *_args, **_kwargs):
            raise ConnectionError("Redis unavailable")

    monkeypatch.setattr("app.services.billing_service.get_redis_client", lambda: BrokenRedis())
    outage_resp = await client.post(
        f"/api/v1/invoices/{test_inv_id}/approve-refund",
        headers=alice_headers,
        json={"amount": "250.00", "thread_id": str(uuid.uuid4()), "mode": "customer"},
    )
    assert outage_resp.status_code == 503
    assert outage_resp.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
