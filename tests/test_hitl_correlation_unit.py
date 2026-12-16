"""Isolated unit tests for HITL pre-commit correlation validation and failure recovery."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.billing import ApproveRefundRequest, RejectRefundRequest
from app.services import billing_service
from app.services.billing_service import (
    BillingConflictError,
    BillingNotFoundError,
    BillingUnavailableError,
    approve_refund,
    reject_refund,
)

ORG_A_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
ORG_B_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
ALICE_ID = uuid.UUID("aaaaaaa1-1111-1111-1111-111111111111")
BOB_ID = uuid.UUID("bbbbbbb1-1111-1111-1111-111111111111")


class _FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.streams: list[tuple[str, dict[str, str]]] = []
        self.fail_xadd = False

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        del ex
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.kv.pop(key, None) is not None else 0

    async def xadd(self, stream: str, fields: dict[str, str], **_kwargs: Any) -> str:
        if self.fail_xadd:
            raise ConnectionError("Redis stream down")
        self.streams.append((stream, fields))
        return f"{len(self.streams)}-0"


class _FakeScalarResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _FakeDB(AsyncSession):  # type: ignore[misc]
    def __init__(self, invoices: dict[tuple[uuid.UUID, uuid.UUID], Any]) -> None:
        self._invoices = invoices
        self.audit_logs: list[dict[str, Any]] = []
        self.pending_logs: list[dict[str, Any]] = []
        self.committed = 0
        self.rolled_back = 0

    async def execute(self, stmt: Any, params: Any = None) -> _FakeScalarResult:
        del params
        sql_text = str(stmt)
        if "FROM invoices" in sql_text:
            # Extract org_id & invoice_id from bound params if available
            compiled = stmt.compile()
            vals = list(compiled.params.values())
            for (inv_id, org_id), inv in self._invoices.items():
                if inv_id in vals and org_id in vals:
                    return _FakeScalarResult(inv)
            return _FakeScalarResult(None)
        if "FROM audit_logs" in sql_text:
            compiled = stmt.compile()
            vals = {str(v) for v in compiled.params.values()}
            for row in self.audit_logs:
                if row["org_id"] in vals and row["action"] in ("refund.approve", "refund.reject"):
                    details = row["details"]
                    if any(
                        str(details.get(k)) in vals
                        for k in ("execution_id", "job_id", "thread_id")
                        if details.get(k) is not None
                    ):
                        return _FakeScalarResult(row["id"])
            return _FakeScalarResult(None)
        return _FakeScalarResult(None)

    def add(self, obj: Any) -> None:
        self.pending_logs.append(
            {
                "id": obj.id or uuid.uuid4(),
                "org_id": str(obj.org_id),
                "actor_id": str(obj.actor_id),
                "action": obj.action,
                "resource_id": obj.resource_id,
                "details": dict(obj.details or {}),
            }
        )

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.audit_logs.extend(self.pending_logs)
        self.pending_logs.clear()
        self.committed += 1

    async def rollback(self) -> None:
        self.pending_logs.clear()
        self.rolled_back += 1


def _seed_ctx(
    redis: _FakeRedis,
    *,
    job_id: uuid.UUID,
    execution_id: uuid.UUID,
    thread_id: uuid.UUID,
    invoice_id: uuid.UUID,
    org_id: uuid.UUID = ORG_A_ID,
    amount: str = "150.00",
    mode: str = "copilot",
) -> None:
    redis.kv[f"hitl:job_ctx:{job_id}"] = json.dumps(
        {
            "job_id": str(job_id),
            "execution_id": str(execution_id),
            "thread_id": str(thread_id),
            "org_id": str(org_id),
            "mode": mode,
            "invoice_id": str(invoice_id),
            "amount": amount,
        }
    )


def _patch_env(
    monkeypatch: pytest.MonkeyPatch,
    redis: _FakeRedis,
    *,
    orch_url: str = "http://orchestrator-api:8003",
    http_handler: Any = None,
) -> None:
    monkeypatch.setattr(billing_service, "get_redis_client", lambda: redis)
    monkeypatch.setattr(
        billing_service,
        "settings",
        SimpleNamespace(
            JWT_SECRET_KEY="test-jwt-secret",
            ORCHESTRATOR_INTERNAL_URL=orch_url,
            INTERNAL_SERVICE_KEY="test-internal-secret",
        ),
    )
    monkeypatch.setattr(
        billing_service,
        "sign_internal_headers",
        lambda **_kw: {"X-Service-Id": "agentic-backend", "X-Timestamp": "1", "X-Service-Signature": "sig"},
    )

    class _FakeClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, url: str, **_kwargs: Any) -> httpx.Response:
            if http_handler is not None:
                return await http_handler(url)
            return httpx.Response(200, json={"valid": True, "status": "resumed"})

    monkeypatch.setattr(billing_service.httpx, "AsyncClient", _FakeClient)


@pytest.mark.asyncio
async def test_correct_invoice_and_execution_succeeds_and_duplicate_is_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv_id = uuid.uuid4()
    job_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    thread_id = uuid.uuid4()
    redis = _FakeRedis()
    _seed_ctx(redis, job_id=job_id, execution_id=exec_id, thread_id=thread_id, invoice_id=inv_id)
    _patch_env(monkeypatch, redis)

    db = _FakeDB(
        {
            (inv_id, ORG_A_ID): SimpleNamespace(
                id=inv_id, org_id=ORG_A_ID, amount=Decimal("250.00"), refunded_amount=Decimal("0.00")
            )
        }
    )
    payload = ApproveRefundRequest(
        amount=Decimal("150.00"),
        requested_by=BOB_ID,
        job_id=job_id,
        execution_id=exec_id,
        thread_id=thread_id,
        mode="copilot",
    )
    resp = await approve_refund(db, org_id=ORG_A_ID, approver_id=ALICE_ID, invoice_id=inv_id, payload=payload)
    assert resp.resume_dispatched is True
    assert db.committed == 1
    assert len(redis.streams) == 1

    # Duplicate approval -> 409 Conflict, no second dispatch
    with pytest.raises(BillingConflictError):
        await approve_refund(db, org_id=ORG_A_ID, approver_id=ALICE_ID, invoice_id=inv_id, payload=payload)
    assert db.committed == 1
    assert len(redis.streams) == 1


@pytest.mark.asyncio
async def test_wrong_invoice_or_wrong_execution_does_not_consume_approval_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv_a = uuid.uuid4()
    inv_b = uuid.uuid4()
    job_a = uuid.uuid4()
    exec_a = uuid.uuid4()
    exec_other = uuid.uuid4()
    thread_a = uuid.uuid4()
    redis = _FakeRedis()
    _seed_ctx(redis, job_id=job_a, execution_id=exec_a, thread_id=thread_a, invoice_id=inv_a)
    _patch_env(monkeypatch, redis)

    db = _FakeDB(
        {
            (inv_a, ORG_A_ID): SimpleNamespace(
                id=inv_a, org_id=ORG_A_ID, amount=Decimal("250.00"), refunded_amount=Decimal("0.00")
            ),
            (inv_b, ORG_A_ID): SimpleNamespace(
                id=inv_b, org_id=ORG_A_ID, amount=Decimal("250.00"), refunded_amount=Decimal("0.00")
            ),
        }
    )

    # Wrong invoice + correct execution -> 409, zero lock or audit log
    with pytest.raises(BillingConflictError):
        await approve_refund(
            db,
            org_id=ORG_A_ID,
            approver_id=ALICE_ID,
            invoice_id=inv_b,
            payload=ApproveRefundRequest(
                amount=Decimal("150.00"),
                requested_by=BOB_ID,
                job_id=job_a,
                execution_id=exec_a,
                thread_id=thread_a,
                mode="copilot",
            ),
        )
    assert db.committed == 0
    assert f"hitl:decision:{ORG_A_ID}:{exec_a}" not in redis.kv

    # Correct invoice + wrong execution -> 409, zero lock or audit log
    with pytest.raises(BillingConflictError):
        await approve_refund(
            db,
            org_id=ORG_A_ID,
            approver_id=ALICE_ID,
            invoice_id=inv_a,
            payload=ApproveRefundRequest(
                amount=Decimal("150.00"),
                requested_by=BOB_ID,
                job_id=job_a,
                execution_id=exec_other,
                thread_id=thread_a,
                mode="copilot",
            ),
        )
    assert db.committed == 0
    assert f"hitl:decision:{ORG_A_ID}:{exec_a}" not in redis.kv

    # Subsequent legitimate retry with matching invoice + execution SUCCEEDS!
    resp = await approve_refund(
        db,
        org_id=ORG_A_ID,
        approver_id=ALICE_ID,
        invoice_id=inv_a,
        payload=ApproveRefundRequest(
            amount=Decimal("150.00"),
            requested_by=BOB_ID,
            job_id=job_a,
            execution_id=exec_a,
            thread_id=thread_a,
            mode="copilot",
        ),
    )
    assert resp.resume_dispatched is True
    assert db.committed == 1


@pytest.mark.asyncio
async def test_cross_tenant_mismatch_rejected_without_consuming_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv_a = uuid.uuid4()
    job_a = uuid.uuid4()
    exec_a = uuid.uuid4()
    thread_a = uuid.uuid4()
    redis = _FakeRedis()
    _seed_ctx(redis, job_id=job_a, execution_id=exec_a, thread_id=thread_a, invoice_id=inv_a, org_id=ORG_A_ID)
    _patch_env(monkeypatch, redis)

    db = _FakeDB(
        {
            (inv_a, ORG_A_ID): SimpleNamespace(
                id=inv_a, org_id=ORG_A_ID, amount=Decimal("250.00"), refunded_amount=Decimal("0.00")
            )
        }
    )
    with pytest.raises(BillingNotFoundError, match="Invoice not found"):
        await approve_refund(
            db,
            org_id=ORG_B_ID,
            approver_id=uuid.uuid4(),
            invoice_id=inv_a,
            payload=ApproveRefundRequest(
                amount=Decimal("150.00"),
                job_id=job_a,
                execution_id=exec_a,
                thread_id=thread_a,
                mode="copilot",
            ),
        )
    assert db.committed == 0
    assert f"hitl:decision:{ORG_A_ID}:{exec_a}" not in redis.kv


@pytest.mark.asyncio
async def test_orchestrator_unavailable_or_redis_dispatch_failure_remains_recoverable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv_a = uuid.uuid4()
    job_a = uuid.uuid4()
    exec_a = uuid.uuid4()
    thread_a = uuid.uuid4()
    redis = _FakeRedis()
    _seed_ctx(redis, job_id=job_a, execution_id=exec_a, thread_id=thread_a, invoice_id=inv_a)

    async def _down(_url: str) -> httpx.Response:
        raise httpx.ConnectError("Orchestrator unreachable")

    _patch_env(monkeypatch, redis, http_handler=_down)
    db = _FakeDB(
        {
            (inv_a, ORG_A_ID): SimpleNamespace(
                id=inv_a, org_id=ORG_A_ID, amount=Decimal("250.00"), refunded_amount=Decimal("0.00")
            )
        }
    )
    payload = ApproveRefundRequest(
        amount=Decimal("150.00"),
        requested_by=BOB_ID,
        job_id=job_a,
        execution_id=exec_a,
        thread_id=thread_a,
        mode="copilot",
    )

    # 1) Orchestrator unavailable during pre-dispatch validation -> 503, zero lock/commit
    with pytest.raises(BillingUnavailableError):
        await approve_refund(db, org_id=ORG_A_ID, approver_id=ALICE_ID, invoice_id=inv_a, payload=payload)
    assert db.committed == 0
    assert f"hitl:decision:{ORG_A_ID}:{exec_a}" not in redis.kv

    # 2) Orchestrator /validate returns 200, but BOTH Redis xadd and /decision fail -> 503, lock released & rolled back
    async def _validate_only_fails_decision(url: str) -> httpx.Response:
        if url.endswith("/validate"):
            return httpx.Response(200, json={"valid": True, "mode": "copilot"})
        raise httpx.ConnectError("Webhook down")

    redis.fail_xadd = True
    _patch_env(monkeypatch, redis, http_handler=_validate_only_fails_decision)
    with pytest.raises(BillingUnavailableError):
        await approve_refund(db, org_id=ORG_A_ID, approver_id=ALICE_ID, invoice_id=inv_a, payload=payload)
    assert db.committed == 0
    assert db.rolled_back >= 1
    assert f"hitl:decision:{ORG_A_ID}:{exec_a}" not in redis.kv

    # 3) Recovery succeeds once Redis is back
    redis.fail_xadd = False
    _patch_env(monkeypatch, redis)
    resp = await approve_refund(db, org_id=ORG_A_ID, approver_id=ALICE_ID, invoice_id=inv_a, payload=payload)
    assert resp.resume_dispatched is True
    assert db.committed == 1


@pytest.mark.asyncio
async def test_rejection_validates_correlation_and_dispatches_without_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv_a = uuid.uuid4()
    inv_b = uuid.uuid4()
    job_a = uuid.uuid4()
    exec_a = uuid.uuid4()
    thread_a = uuid.uuid4()
    redis = _FakeRedis()
    _seed_ctx(redis, job_id=job_a, execution_id=exec_a, thread_id=thread_a, invoice_id=inv_a)
    _patch_env(monkeypatch, redis)

    db = _FakeDB(
        {
            (inv_a, ORG_A_ID): SimpleNamespace(
                id=inv_a, org_id=ORG_A_ID, amount=Decimal("250.00"), refunded_amount=Decimal("0.00")
            ),
            (inv_b, ORG_A_ID): SimpleNamespace(
                id=inv_b, org_id=ORG_A_ID, amount=Decimal("250.00"), refunded_amount=Decimal("0.00")
            ),
        }
    )

    with pytest.raises(BillingConflictError):
        await reject_refund(
            db,
            org_id=ORG_A_ID,
            approver_id=ALICE_ID,
            invoice_id=inv_b,
            payload=RejectRefundRequest(
                amount=Decimal("150.00"),
                reason="Wrong invoice",
                requested_by=BOB_ID,
                job_id=job_a,
                execution_id=exec_a,
                thread_id=thread_a,
                mode="copilot",
            ),
        )
    assert db.committed == 0

    rej = await reject_refund(
        db,
        org_id=ORG_A_ID,
        approver_id=ALICE_ID,
        invoice_id=inv_a,
        payload=RejectRefundRequest(
            amount=Decimal("150.00"),
            reason="Valid rejection",
            requested_by=BOB_ID,
            job_id=job_a,
            execution_id=exec_a,
            thread_id=thread_a,
            mode="copilot",
        ),
    )
    assert rej.status == "rejected"
    assert rej.resume_dispatched is True
    assert db.committed == 1
    stream_payload = json.loads(redis.streams[-1][1]["payload"])
    assert stream_payload["decision"] == "rejected"
    assert stream_payload["approval_token"] is None


@pytest.mark.asyncio
async def test_redis_published_but_http_ack_or_commit_fails_retains_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import IntegrityError

    inv_a = uuid.uuid4()
    job_a = uuid.uuid4()
    exec_a = uuid.uuid4()
    thread_a = uuid.uuid4()
    redis = _FakeRedis()
    _seed_ctx(redis, job_id=job_a, execution_id=exec_a, thread_id=thread_a, invoice_id=inv_a)

    async def _validate_ok_decision_down(url: str) -> httpx.Response:
        if url.endswith("/validate"):
            return httpx.Response(200, json={"valid": True, "mode": "copilot"})
        raise httpx.ConnectError("Orchestrator HTTP ack failed")

    _patch_env(monkeypatch, redis, http_handler=_validate_ok_decision_down)
    db = _FakeDB(
        {
            (inv_a, ORG_A_ID): SimpleNamespace(
                id=inv_a, org_id=ORG_A_ID, amount=Decimal("250.00"), refunded_amount=Decimal("0.00")
            )
        }
    )
    payload = ApproveRefundRequest(
        amount=Decimal("150.00"),
        requested_by=BOB_ID,
        job_id=job_a,
        execution_id=exec_a,
        thread_id=thread_a,
        mode="copilot",
    )

    # Case 2: Redis xadd succeeded, HTTP /decision ack failed -> 200, lock retained, expires_at sent
    resp = await approve_refund(
        db, org_id=ORG_A_ID, approver_id=ALICE_ID, invoice_id=inv_a, payload=payload
    )
    assert resp.resume_dispatched is True
    assert len(redis.streams) == 1
    published = json.loads(redis.streams[0][1]["payload"])
    assert isinstance(published["expires_at"], int)
    assert f"hitl:decision:{ORG_A_ID}:{exec_a}" in redis.kv

    # Subsequent retry is blocked with 409
    with pytest.raises(BillingConflictError):
        await approve_refund(
            db, org_id=ORG_A_ID, approver_id=ALICE_ID, invoice_id=inv_a, payload=payload
        )
    assert len(redis.streams) == 1

    # Case 3: Redis xadd succeeded, then db.commit() fails -> lock MUST NOT be released
    exec_b = uuid.uuid4()
    job_b = uuid.uuid4()
    _seed_ctx(redis, job_id=job_b, execution_id=exec_b, thread_id=thread_a, invoice_id=inv_a)

    class _CommitFailDB(_FakeDB):
        async def commit(self) -> None:
            raise IntegrityError("stmt", {}, Exception("dup"))

    db_fail = _CommitFailDB(
        {
            (inv_a, ORG_A_ID): SimpleNamespace(
                id=inv_a, org_id=ORG_A_ID, amount=Decimal("250.00"), refunded_amount=Decimal("0.00")
            )
        }
    )
    payload_b = ApproveRefundRequest(
        amount=Decimal("150.00"),
        requested_by=BOB_ID,
        job_id=job_b,
        execution_id=exec_b,
        thread_id=thread_a,
        mode="copilot",
    )
    with pytest.raises(BillingConflictError):
        await approve_refund(
            db_fail, org_id=ORG_A_ID, approver_id=ALICE_ID, invoice_id=inv_a, payload=payload_b
        )
    assert len(redis.streams) == 2
    assert f"hitl:decision:{ORG_A_ID}:{exec_b}" in redis.kv
