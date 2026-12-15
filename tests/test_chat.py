"""
Integration Tests for the Async Chat Gateway (Redis Streams + Pub/Sub SSE).
Covers CONTRACTS.md v4.1 Section 5: zero raw JWTs in Redis, context propagation,
ticket ownership validation, SSE sequence replay (`chat:history:{job_id}` +
`Last-Event-ID`), deduplication, terminal cache fallback, and cross-tenant isolation.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid

import httpx
import pytest
from httpx import AsyncClient

from app.core.config import get_settings
from app.core.redis import get_redis_client
from app.scripts.mock_orchestrator import process_entry
from app.services import chat_service
from app.services.chat_service import (
    CHAT_EVENT_CHANNEL_PREFIX,
    CHAT_HISTORY_KEY_PREFIX,
    CHAT_JOBS_CONSUMER_GROUP,
    CHAT_JOBS_STREAM,
    CHAT_RESULT_KEY_PREFIX,
)
from tests.conftest import (
    BOB_USER_ID,
    CHARLIE_CUSTOMER_ID,
    CHARLIE_USER_ID,
    ORG_A_ID,
)

CHARLIE_TICKET_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "ticket-charlie-refund-issue")
DAVE_TICKET_ID = uuid.UUID("ddddddd3-3333-3333-3333-333333333333")


@pytest.mark.asyncio
async def test_enqueue_chat_pushes_context_without_raw_jwt(
    client: AsyncClient,
    charlie_headers: dict[str, str],
) -> None:
    """POST /api/v1/chat enqueues a CONTRACTS.md v4.1 payload with ZERO raw JWTs."""
    redis_client = get_redis_client()
    await redis_client.delete(CHAT_JOBS_STREAM)

    resp = await client.post(
        "/api/v1/chat",
        headers=charlie_headers,
        json={
            "ticket_id": str(CHARLIE_TICKET_ID),
            "message": "Where is my refund for invoice #104?",
        },
    )
    assert resp.status_code == 202
    body = resp.json()
    job_id = uuid.UUID(body["job_id"])
    thread_id = uuid.UUID(body["thread_id"])
    assert body["stream_url"] == f"/api/v1/chat/{job_id}/stream"

    entries = await redis_client.xrange(CHAT_JOBS_STREAM, count=10)
    assert len(entries) == 1
    _entry_id, fields = entries[0]
    raw_payload = fields[b"payload"] if b"payload" in fields else fields["payload"]
    payload = json.loads(raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else raw_payload)

    assert "jwt_token" not in payload
    assert payload["job_id"] == str(job_id)
    assert payload["thread_id"] == str(thread_id)
    assert payload["ticket_id"] == str(CHARLIE_TICKET_ID)
    assert payload["mode"] == "customer"
    assert payload["message"] == "Where is my refund for invoice #104?"
    assert payload["context"]["user_id"] == str(CHARLIE_USER_ID)
    assert payload["context"]["org_id"] == str(ORG_A_ID)
    assert payload["context"]["customer_id"] == str(CHARLIE_CUSTOMER_ID)
    assert payload["context"]["role"] == "End_Customer"
    assert payload["context"]["mode"] == "customer"
    assert "ticket.write:own" in payload["context"]["permissions"]
    assert payload["context"]["authorized_kb_tiers"] == ["public"]


@pytest.mark.asyncio
async def test_chat_mode_authorization_separates_customer_and_copilot(
    client: AsyncClient,
    charlie_headers: dict[str, str],
    bob_headers: dict[str, str],
) -> None:
    """Customers are blocked from copilot mode (403); staff copilot mode propagates to Redis."""
    charlie_copilot = await client.post(
        "/api/v1/chat",
        headers=charlie_headers,
        json={"mode": "copilot", "message": "Try internal copilot"},
    )
    assert charlie_copilot.status_code == 403

    redis_client = get_redis_client()
    await redis_client.delete(CHAT_JOBS_STREAM)

    bob_copilot = await client.post(
        "/api/v1/chat",
        headers=bob_headers,
        json={
            "mode": "copilot",
            "ticket_id": str(CHARLIE_TICKET_ID),
            "message": "Summarize this ticket privately",
        },
    )
    assert bob_copilot.status_code == 202
    assert bob_copilot.json()["mode"] == "copilot"

    entries = await redis_client.xrange(CHAT_JOBS_STREAM, count=5)
    assert len(entries) == 1
    _id, fields = entries[0]
    raw_payload = fields[b"payload"] if b"payload" in fields else fields["payload"]
    payload = json.loads(raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else raw_payload)
    assert payload["mode"] == "copilot"
    assert payload["context"]["mode"] == "copilot"
    assert "jwt_token" not in payload


@pytest.mark.asyncio
async def test_enqueue_chat_rejects_blank_message_and_cross_tenant_ticket(
    client: AsyncClient,
    charlie_headers: dict[str, str],
) -> None:
    """Blank messages return 422 VALIDATION_ERROR; cross-tenant ticket_id returns 404 NOT_FOUND."""
    blank_resp = await client.post(
        "/api/v1/chat",
        headers=charlie_headers,
        json={"message": "   "},
    )
    assert blank_resp.status_code == 422
    assert blank_resp.json()["error"]["code"] == "VALIDATION_ERROR"

    cross_tenant_resp = await client.post(
        "/api/v1/chat",
        headers=charlie_headers,
        json={
            "ticket_id": str(DAVE_TICKET_ID),
            "message": "Read Org B ticket",
        },
    )
    assert cross_tenant_resp.status_code == 404
    assert cross_tenant_resp.json()["error"]["code"] == "NOT_FOUND"


@pytest.mark.asyncio
async def test_stream_chat_events_over_redis_pubsub_and_enforce_owner(
    client: AsyncClient,
    charlie_headers: dict[str, str],
    bob_headers: dict[str, str],
    dave_headers: dict[str, str],
) -> None:
    """SSE stream enforces caller/tenant isolation and relays sequenced Pub/Sub events."""
    enqueue_resp = await client.post(
        "/api/v1/chat",
        headers=charlie_headers,
        json={"message": "Check my refund status"},
    )
    assert enqueue_resp.status_code == 202
    job_id = enqueue_resp.json()["job_id"]
    stream_url = enqueue_resp.json()["stream_url"]

    bob_stream = await client.get(stream_url, headers=bob_headers)
    assert bob_stream.status_code == 404
    dave_stream = await client.get(stream_url, headers=dave_headers)
    assert dave_stream.status_code == 404

    redis_client = get_redis_client()
    channel = f"{CHAT_EVENT_CHANNEL_PREFIX}{job_id}"

    async def publish_worker_events() -> None:
        for _ in range(200):
            subs = await redis_client.pubsub_numsub(channel)
            if subs and subs[0][1] >= 1:
                break
            await asyncio.sleep(0.05)
        else:
            raise TimeoutError(f"SSE subscriber did not subscribe to {channel} within 10s")

        await redis_client.publish(
            channel,
            json.dumps({"seq": 1, "type": "status", "data": {"step": "retrieving_kb"}}),
        )
        await redis_client.publish(
            channel,
            json.dumps({"seq": 2, "type": "token", "data": {"text": "Refund approved."}}),
        )
        await redis_client.publish(
            channel,
            json.dumps({"seq": 3, "type": "done", "data": {"reply": "Refund approved."}}),
        )

    publisher = asyncio.create_task(publish_worker_events())
    try:
        async with client.stream("GET", stream_url, headers=charlie_headers) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            raw_stream = (await asyncio.wait_for(resp.aread(), timeout=15.0)).decode("utf-8")
    finally:
        await publisher

    assert "id: 1\nevent: status\n" in raw_stream
    assert '"step": "retrieving_kb"' in raw_stream
    assert "id: 2\nevent: token\n" in raw_stream
    assert '"text": "Refund approved."' in raw_stream
    assert "id: 3\nevent: done\n" in raw_stream


@pytest.mark.asyncio
async def test_stream_chat_replays_missed_history_and_deduplicates_pubsub(
    client: AsyncClient,
    charlie_headers: dict[str, str],
) -> None:
    """Reconnecting with Last-Event-ID replays seq > last_seq and deduplicates live Pub/Sub."""
    enqueue_resp = await client.post(
        "/api/v1/chat",
        headers=charlie_headers,
        json={"message": "Reconnect during HITL pause"},
    )
    assert enqueue_resp.status_code == 202
    job_id = enqueue_resp.json()["job_id"]
    stream_url = enqueue_resp.json()["stream_url"]

    redis_client = get_redis_client()
    history_key = f"{CHAT_HISTORY_KEY_PREFIX}{job_id}"
    channel = f"{CHAT_EVENT_CHANNEL_PREFIX}{job_id}"

    # Pre-existing events emitted before client reconnected with Last-Event-ID: 1
    await redis_client.rpush(
        history_key,
        json.dumps({"seq": 1, "type": "status", "data": {"step": "retrieving_kb"}}),
        json.dumps({"seq": 2, "type": "hitl_required", "data": {"amount": "250.00"}}),
    )

    async def publish_resumed_events() -> None:
        for _ in range(200):
            subs = await redis_client.pubsub_numsub(channel)
            if subs and subs[0][1] >= 1:
                break
            await asyncio.sleep(0.05)
        else:
            raise TimeoutError(f"SSE subscriber did not subscribe to {channel} within 10s")

        # Duplicate seq 2 should be suppressed; seq 3 should be streamed
        await redis_client.publish(
            channel,
            json.dumps({"seq": 2, "type": "hitl_required", "data": {"amount": "250.00"}}),
        )
        await redis_client.publish(
            channel,
            json.dumps({"seq": 3, "type": "done", "data": {"reply": "Awaiting admin approval."}}),
        )

    publisher = asyncio.create_task(publish_resumed_events())
    try:
        reconnect_headers = {**charlie_headers, "Last-Event-ID": "1"}
        async with client.stream("GET", stream_url, headers=reconnect_headers) as resp:
            assert resp.status_code == 200
            raw_stream = (await asyncio.wait_for(resp.aread(), timeout=15.0)).decode("utf-8")
    finally:
        await publisher

    assert "id: 1\n" not in raw_stream
    assert raw_stream.count("id: 2\n") == 1
    assert "event: hitl_required\n" in raw_stream
    assert "id: 3\nevent: done\n" in raw_stream


@pytest.mark.asyncio
async def test_stream_chat_returns_cached_terminal_result_if_already_finished(
    client: AsyncClient,
    bob_headers: dict[str, str],
) -> None:
    """If history is absent and worker already finished, cached job:result:{job_id} is returned."""
    enqueue_resp = await client.post(
        "/api/v1/chat",
        headers=bob_headers,
        json={"message": "Summarize open billing tickets"},
    )
    assert enqueue_resp.status_code == 202
    job_id = enqueue_resp.json()["job_id"]
    stream_url = enqueue_resp.json()["stream_url"]

    redis_client = get_redis_client()
    await redis_client.set(
        f"{CHAT_RESULT_KEY_PREFIX}{job_id}",
        json.dumps({"seq": 4, "type": "done", "data": {"actor": str(BOB_USER_ID), "reply": "All caught up."}}),
        ex=60,
    )

    async with client.stream("GET", stream_url, headers=bob_headers) as resp:
        assert resp.status_code == 200
        body = (await resp.aread()).decode("utf-8")

    assert "id: 4\nevent: done\n" in body
    assert '"reply": "All caught up."' in body


@pytest.mark.asyncio
async def test_chat_job_status_and_mock_worker_stream_roundtrip(
    client: AsyncClient,
    charlie_headers: dict[str, str],
    bob_headers: dict[str, str],
) -> None:
    """Consumer group is bootstrapped, status reflects queued -> done, and mock worker acks."""
    redis_client = get_redis_client()
    await redis_client.delete(CHAT_JOBS_STREAM)

    enqueue_resp = await client.post(
        "/api/v1/chat",
        headers=charlie_headers,
        json={"message": "Check SLA policy"},
    )
    assert enqueue_resp.status_code == 202
    job_id = enqueue_resp.json()["job_id"]

    # Consumer group must exist automatically
    groups = await redis_client.xinfo_groups(CHAT_JOBS_STREAM)
    assert any(
        (g[b"name"] if b"name" in g else g["name"]) in (CHAT_JOBS_CONSUMER_GROUP.encode(), CHAT_JOBS_CONSUMER_GROUP)
        for g in groups
    )

    # Queued status for Charlie; 404 for Bob
    status_resp = await client.get(f"/api/v1/chat/{job_id}", headers=charlie_headers)
    assert status_resp.status_code == 200
    assert status_resp.json()["status"] == "queued"
    assert (await client.get(f"/api/v1/chat/{job_id}", headers=bob_headers)).status_code == 404

    # Read from consumer group and execute mock_orchestrator worker step
    batches = await redis_client.xreadgroup(
        groupname=CHAT_JOBS_CONSUMER_GROUP,
        consumername="test-worker",
        streams={CHAT_JOBS_STREAM: ">"},
        count=1,
    )
    assert len(batches) == 1
    _stream_name, entries = batches[0]
    entry_id, fields = entries[0]
    await process_entry(entry_id, fields, "test-worker")

    done_resp = await client.get(f"/api/v1/chat/{job_id}", headers=charlie_headers)
    assert done_resp.status_code == 200
    assert done_resp.json()["status"] == "done"
    assert "Processed via Redis Stream worker" in done_resp.json()["result"]["reply"]

    # Pending entry list should be empty after XACK
    pending = await redis_client.xpending(CHAT_JOBS_STREAM, CHAT_JOBS_CONSUMER_GROUP)
    pending_count = pending[b"pending"] if b"pending" in pending else pending["pending"]
    assert pending_count == 0


@pytest.mark.asyncio
async def test_chat_conversations_and_messages_proxy_enforces_jwt_hmac_and_mode(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    charlie_headers: dict[str, str],
    bob_headers: dict[str, str],
) -> None:
    """Backend chat history routes propagate trusted JWT identity via 6-part HMAC without leaks."""
    captured: list[httpx.Request] = []
    mode_state = {"mode": "ok"}
    conv_id = str(uuid.uuid4())
    copilot_id = str(uuid.uuid4())
    msg_1_id = str(uuid.uuid4())
    msg_2_id = str(uuid.uuid4())
    now_iso = "2026-12-15T10:00:00Z"

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if mode_state["mode"] == "timeout":
            raise httpx.ReadTimeout("Orchestrator timed out")
        if mode_state["mode"] == "bad_hmac":
            return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "Bad HMAC"}})
        if request.url.path == "/internal/conversations":
            q_mode = request.url.params.get("mode")
            user_id = request.url.params.get("user_id")
            if user_id == str(BOB_USER_ID) and q_mode == "copilot":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "conversation_id": f"copilot:{copilot_id}",
                                "thread_id": copilot_id,
                                "mode": "copilot",
                                "title": "Copilot draft",
                                "message_count": 2,
                                "last_message": "Suggested reply ready.",
                                "last_message_role": "ai",
                                "created_at": now_iso,
                                "updated_at": now_iso,
                            }
                        ],
                        "total": 1,
                        "limit": 20,
                        "offset": 0,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "conversation_id": conv_id,
                            "thread_id": conv_id,
                            "mode": "customer",
                            "title": "Check my refund status",
                            "message_count": 2,
                            "last_message": "Refund eligible.",
                            "last_message_role": "ai",
                            "created_at": now_iso,
                            "updated_at": now_iso,
                        }
                    ],
                    "total": 1,
                    "limit": 20,
                    "offset": 0,
                },
            )
        if request.url.path == f"/internal/conversations/{conv_id}/messages":
            if request.url.params.get("user_id") != str(CHARLIE_USER_ID):
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Not found"}})
            return httpx.Response(
                200,
                json={
                    "conversation_id": conv_id,
                    "thread_id": conv_id,
                    "mode": "customer",
                    "messages": [
                        {
                            "message_id": msg_1_id,
                            "role": "human",
                            "content": "Check my refund status",
                            "message_order": 1,
                            "created_at": now_iso,
                        },
                        {
                            "message_id": msg_2_id,
                            "role": "ai",
                            "content": "Refund eligible.",
                            "message_order": 2,
                            "created_at": now_iso,
                        },
                    ],
                    "total": 2,
                    "limit": 100,
                    "offset": 0,
                },
            )
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Not found"}})

    monkeypatch.setenv("ORCHESTRATOR_INTERNAL_URL", "http://orchestrator.local")
    get_settings.cache_clear()
    chat_service.set_orchestrator_transport_override(httpx.MockTransport(handler))
    try:
        # 1. Unauthenticated caller rejected
        assert (await client.get("/api/v1/chat/conversations")).status_code == 401

        # 2. Customer listing ignores forged ?org_id / ?user_id query params & locks mode=customer
        list_resp = await client.get(
            "/api/v1/chat/conversations",
            params={"org_id": str(uuid.uuid4()), "user_id": str(BOB_USER_ID)},
            headers=charlie_headers,
        )
        assert list_resp.status_code == 200, list_resp.text
        assert list_resp.json()["total"] == 1
        assert list_resp.json()["items"][0]["thread_id"] == conv_id

        req = captured[-1]
        assert req.url.params["org_id"] == str(ORG_A_ID)
        assert req.url.params["user_id"] == str(CHARLIE_USER_ID)
        assert req.url.params["mode"] == "customer"
        assert "authorization" not in {k.lower() for k in req.headers.keys()}

        # Verify 6-part X-Request-ID HMAC signature
        settings = get_settings()
        req_id = req.headers["x-request-id"]
        assert str(uuid.UUID(req_id)) == req_id.lower()
        body_hash = hashlib.sha256(b"").hexdigest()
        canonical = (
            f"{req.headers['x-service-id']}:{req.headers['x-timestamp']}:{req_id}"
            f":GET:/internal/conversations:{body_hash}"
        )
        expected_sig = hmac.new(
            settings.INTERNAL_SERVICE_KEY.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        assert hmac.compare_digest(req.headers["x-service-signature"], expected_sig)

        # 3. Customer cannot list or read copilot conversations (403)
        assert (
            await client.get(
                "/api/v1/chat/conversations",
                params={"mode": "copilot"},
                headers=charlie_headers,
            )
        ).status_code == 403
        assert (
            await client.get(
                f"/api/v1/chat/conversations/copilot:{copilot_id}/messages",
                headers=charlie_headers,
            )
        ).status_code == 403

        # 4. Staff (Bob) can list copilot conversations
        bob_copilot = await client.get(
            "/api/v1/chat/conversations",
            params={"mode": "copilot"},
            headers=bob_headers,
        )
        assert bob_copilot.status_code == 200
        assert bob_copilot.json()["items"][0]["mode"] == "copilot"

        # 5. Customer fetches owned conversation messages chronologically; Bob gets 404
        msgs_resp = await client.get(
            f"/api/v1/chat/conversations/{conv_id}/messages",
            headers=charlie_headers,
        )
        assert msgs_resp.status_code == 200
        assert [m["message_order"] for m in msgs_resp.json()["messages"]] == [1, 2]
        assert (
            await client.get(
                f"/api/v1/chat/conversations/{conv_id}/messages",
                headers=bob_headers,
            )
        ).status_code == 404

        # 6. Malformed path-traversal conversation_id rejected (422)
        assert (
            await client.get(
                "/api/v1/chat/conversations/..bad/messages",
                headers=charlie_headers,
            )
        ).status_code == 422

        # 7. Orchestrator HMAC rejection and timeout fail closed (503)
        mode_state["mode"] = "bad_hmac"
        assert (
            await client.get("/api/v1/chat/conversations", headers=charlie_headers)
        ).status_code == 503
        mode_state["mode"] = "timeout"
        assert (
            await client.get("/api/v1/chat/conversations", headers=charlie_headers)
        ).status_code == 503

        # 8. Unconfigured ORCHESTRATOR_INTERNAL_URL fails closed (503)
        monkeypatch.setenv("ORCHESTRATOR_INTERNAL_URL", "")
        get_settings.cache_clear()
        assert (
            await client.get("/api/v1/chat/conversations", headers=charlie_headers)
        ).status_code == 503
    finally:
        chat_service.set_orchestrator_transport_override(None)
        monkeypatch.delenv("ORCHESTRATOR_INTERNAL_URL", raising=False)
        get_settings.cache_clear()
