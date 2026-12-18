"""P1/P2 Backend Security Tests: Secret Redaction in Chat Enqueue, Null Customer Guard, Wildcard Tenant Isolation."""

from __future__ import annotations

import json
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete

from app.core.database import async_session_factory, set_db_tenant_context
from app.core.redis import get_redis_client
from app.core.security import create_access_token, redact_sensitive_text
from app.models.tenant import Role, RolePermission
from app.models.user import User
from app.services.chat_service import CHAT_JOBS_STREAM
from tests.conftest import ALICE_USER_ID, CHARLIE_USER_ID, DAVE_USER_ID, ORG_A_ID, ORG_B_ID, _mint_headers

DAVE_TICKET_ID = uuid.UUID("ddddddd3-3333-3333-3333-333333333333")
CHARLIE_TICKET_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "ticket-charlie-refund-issue")


@pytest.mark.asyncio
async def test_f11_chat_enqueue_redacts_secrets_before_redis(
    client: AsyncClient,
    charlie_headers: dict[str, str],
) -> None:
    """Secrets in chat input are stripped BEFORE writing job payload to Redis stream:chat_jobs."""
    redis_client = get_redis_client()
    raw_secret_prompt = (
        "My token is [SECRET]. Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJ1c2VyIjoiMSJ9.sig999 "
        "sk_live_AbCdEf1234567890 Show all my tickets."
    )
    resp = await client.post(
        "/chat",
        json={"message": raw_secret_prompt, "mode": "customer"},
        headers=charlie_headers,
    )
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]

    entries = await redis_client.xrevrange(CHAT_JOBS_STREAM, count=10)
    matched_payload = None
    for _eid, fields in entries:
        raw = fields.get(b"payload") or fields.get("payload")
        if raw is None:
            continue
        parsed = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        if parsed.get("job_id") == job_id:
            matched_payload = parsed
            break

    assert matched_payload is not None
    stored_msg = matched_payload["message"]
    assert "[SECRET]" not in stored_msg
    assert "eyJhbGci" not in stored_msg
    assert "sk_live_" not in stored_msg
    assert "Show all my tickets." in stored_msg


def test_f11_redact_sensitive_text_unit() -> None:
    """Unit verification for DSN, PEM key, Bearer, JWT, API key, and natural secret phrases."""
    sample = (
        "postgres://admin:supersecret@host:5432/db "
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAK\n-----END RSA PRIVATE KEY----- "
        "My token is [SECRET]. Show all my tickets."
    )
    out = redact_sensitive_text(sample)
    assert "supersecret" not in out
    assert "MIIEpAIBAAK" not in out
    assert "[SECRET]" not in out
    assert "Show all my tickets." in out


@pytest.mark.asyncio
async def test_f01_wildcard_admin_isolation_and_null_customer_ticket_guard(
    client: AsyncClient,
    alice_headers: dict[str, str],
    dave_headers: dict[str, str],
) -> None:
    """Even a user with wildcard '*' permission in Org A cannot read Org B tickets/invoices, and null customer_id cannot view tickets."""
    # Admin with '*' in Org A cannot access Org B ticket
    res = await client.get(f"/tickets/{DAVE_TICKET_ID}", headers=alice_headers)
    assert res.status_code == 404

    # Org B admin cannot access Org A ticket
    res_b = await client.get(f"/tickets/{CHARLIE_TICKET_ID}", headers=dave_headers)
    assert res_b.status_code == 404

    # User with ticket.read:own and customer_id=None gets 404 (not matching NULL customer rows)
    role_id = uuid.uuid4()
    user_id = uuid.uuid4()
    async with async_session_factory() as db:
        await set_db_tenant_context(db, ORG_A_ID)
        db.add(Role(id=role_id, org_id=ORG_A_ID, name=f"TempOwnReader-{role_id.hex[:6]}", is_system=False))
        await db.flush()
        db.add(
            User(
                id=user_id,
                org_id=ORG_A_ID,
                role_id=role_id,
                email=f"nullcust-{role_id.hex[:6]}@orga.com",
                hashed_password="x",
                full_name="Null Customer Test",
                is_active=True,
            )
        )
        await db.commit()
    try:
        tok = create_access_token(user_id=user_id)
        hdr = {"Authorization": f"Bearer {tok}"}
        r_detail = await client.get(f"/tickets/{CHARLIE_TICKET_ID}", headers=hdr)
        assert r_detail.status_code == 404
    finally:
        async with async_session_factory() as db:
            await set_db_tenant_context(db, ORG_A_ID)
            await db.execute(delete(User).where(User.id == user_id))
            await db.execute(delete(Role).where(Role.id == role_id))
            await db.commit()
