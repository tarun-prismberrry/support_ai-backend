"""
Local Development Redis Streams Worker (Mock Orchestrator).
Implements CONTRACTS.md v4.1 Section 5 consumer protocol so Backend + Frontend
can be tested end-to-end before Shashank's cp-agent_orchestrator is connected:
  - XREADGROUP / XAUTOCLAIM / Dead-Letter Queue (> 3 retries)
  - Execution lease (`job:lock:{job_id}`) with Lua release
  - Atomic Redis MULTI/EXEC (`RPUSH` + `EXPIRE` + `SET job:result` + `PUBLISH`)
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import uuid
from typing import Any

from app.core.redis import close_redis_pool, get_redis_client
from app.services.chat_service import (
    CHAT_EVENT_CHANNEL_PREFIX,
    CHAT_HISTORY_KEY_PREFIX,
    CHAT_JOB_META_TTL_SECONDS,
    CHAT_JOBS_CONSUMER_GROUP,
    CHAT_JOBS_DLQ_STREAM,
    CHAT_JOBS_STREAM,
    CHAT_RESULT_KEY_PREFIX,
    TERMINAL_EVENT_TYPES,
    ensure_chat_stream_groups,
)

LOCK_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""
MAX_DELIVERY_ATTEMPTS = 3
LOCK_TTL_SECONDS = 120


async def emit_atomic_event(
    *,
    job_id: str,
    seq: int,
    event_type: str,
    data: dict[str, Any],
) -> None:
    """Persist event history, optional terminal result, and Pub/Sub publish atomically."""
    redis_client = get_redis_client()
    payload = json.dumps({"seq": seq, "type": event_type, "data": data})
    history_key = f"{CHAT_HISTORY_KEY_PREFIX}{job_id}"
    channel = f"{CHAT_EVENT_CHANNEL_PREFIX}{job_id}"

    async with redis_client.pipeline(transaction=True) as pipe:
        pipe.rpush(history_key, payload)
        pipe.expire(history_key, CHAT_JOB_META_TTL_SECONDS)
        if event_type in TERMINAL_EVENT_TYPES:
            pipe.set(
                f"{CHAT_RESULT_KEY_PREFIX}{job_id}",
                payload,
                ex=CHAT_JOB_META_TTL_SECONDS,
            )
        pipe.publish(channel, payload)
        await pipe.execute()


async def process_entry(entry_id: bytes | str, fields: dict[Any, Any], worker_id: str) -> None:
    """Process one stream:chat_jobs message with lease, idempotency, and atomic SSE events."""
    redis_client = get_redis_client()
    raw_payload = fields.get(b"payload") or fields.get("payload")
    if not raw_payload:
        await redis_client.xack(CHAT_JOBS_STREAM, CHAT_JOBS_CONSUMER_GROUP, entry_id)
        return

    job = json.loads(raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else raw_payload)
    job_id = str(job["job_id"])
    thread_id = str(job["thread_id"])
    message = str(job["message"])
    context = job.get("context", {})

    # Skip execution if terminal result already recorded (idempotency)
    if await redis_client.exists(f"{CHAT_RESULT_KEY_PREFIX}{job_id}"):
        await redis_client.xack(CHAT_JOBS_STREAM, CHAT_JOBS_CONSUMER_GROUP, entry_id)
        return

    lock_key = f"job:lock:{job_id}"
    acquired = await redis_client.set(lock_key, worker_id, nx=True, ex=LOCK_TTL_SECONDS)
    if not acquired:
        return

    try:
        await emit_atomic_event(
            job_id=job_id,
            seq=1,
            event_type="status",
            data={"step": "retrieving_kb", "role": context.get("role")},
        )
        await asyncio.sleep(0.2)

        lower_msg = message.lower()
        if "refund" in lower_msg and ("250" in lower_msg or "150" in lower_msg or "over 100" in lower_msg):
            await emit_atomic_event(
                job_id=job_id,
                seq=2,
                event_type="hitl_required",
                data={
                    "invoice_id": "00000000-0000-0000-0000-000000000104",
                    "amount": "250.00",
                    "reason": "Requested via chat",
                    "idempotency_key": f"hitl-{job_id}",
                    "thread_id": thread_id,
                    "message": "Refund exceeds $100.00 and requires Org_Admin approval.",
                },
            )
            reply = (
                f"[{context.get('role')}] This refund exceeds $100.00. "
                "I have paused the request for Org_Admin HITL approval."
            )
        else:
            await emit_atomic_event(
                job_id=job_id,
                seq=2,
                event_type="tool_call",
                data={"tool": "retrieve_kb", "status": "completed"},
            )
            await asyncio.sleep(0.2)
            reply = (
                f"[{context.get('role')} · mode={job.get('mode', 'customer')}] Processed via Redis Stream worker "
                f"(user={context.get('user_id')}, org={context.get('org_id')}, "
                f"perms={context.get('permissions')}, tiers={context.get('authorized_kb_tiers')}): "
                f'"{message}"'
            )

        for chunk_idx, word in enumerate(reply.split(" "), start=3):
            await emit_atomic_event(
                job_id=job_id,
                seq=chunk_idx,
                event_type="token",
                data={"text": f"{word} "},
            )
            await asyncio.sleep(0.03)

        final_seq = 3 + len(reply.split(" "))
        await emit_atomic_event(
            job_id=job_id,
            seq=final_seq,
            event_type="done",
            data={"thread_id": thread_id, "reply": reply, "escalated_ticket_id": None},
        )
        await redis_client.xack(CHAT_JOBS_STREAM, CHAT_JOBS_CONSUMER_GROUP, entry_id)
    finally:
        await redis_client.eval(LOCK_RELEASE_LUA, 1, lock_key, worker_id)


async def reclaim_idle_entries(worker_id: str) -> None:
    """Reclaim idle pending entries (>60s) or move poisoned jobs (>3 deliveries) to DLQ."""
    redis_client = get_redis_client()
    _next_id, reclaimed, _deleted = await redis_client.xautoclaim(
        name=CHAT_JOBS_STREAM,
        groupname=CHAT_JOBS_CONSUMER_GROUP,
        consumername=worker_id,
        min_idle_time=60000,
        start_id="0-0",
        count=10,
    )
    if not reclaimed:
        return

    pending_info = await redis_client.xpending_range(
        name=CHAT_JOBS_STREAM,
        groupname=CHAT_JOBS_CONSUMER_GROUP,
        min="-",
        max="+",
        count=50,
    )
    deliveries = {p["message_id"]: p["times_delivered"] for p in pending_info}

    for entry_id, fields in reclaimed:
        if deliveries.get(entry_id, 1) > MAX_DELIVERY_ATTEMPTS:
            raw_payload = fields.get(b"payload") or fields.get("payload")
            if raw_payload:
                job = json.loads(
                    raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else raw_payload
                )
                await emit_atomic_event(
                    job_id=str(job["job_id"]),
                    seq=999,
                    event_type="error",
                    data={"code": "INTERNAL_ERROR", "message": "Max retries exceeded; moved to DLQ"},
                )
            await redis_client.xadd(CHAT_JOBS_DLQ_STREAM, fields)
            await redis_client.xack(CHAT_JOBS_STREAM, CHAT_JOBS_CONSUMER_GROUP, entry_id)
        else:
            await process_entry(entry_id, fields, worker_id)


async def run_worker() -> None:
    """Run the dev Redis Streams consumer loop until SIGINT/SIGTERM."""
    worker_id = f"mock-worker-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    await ensure_chat_stream_groups()
    redis_client = get_redis_client()
    print(f"Redis Streams dev worker '{worker_id}' listening on {CHAT_JOBS_STREAM}...")

    try:
        while not stop_event.is_set():
            await reclaim_idle_entries(worker_id)
            batches = await redis_client.xreadgroup(
                groupname=CHAT_JOBS_CONSUMER_GROUP,
                consumername=worker_id,
                streams={CHAT_JOBS_STREAM: ">"},
                count=5,
                block=2000,
            )
            for _stream_name, entries in batches:
                for entry_id, fields in entries:
                    await process_entry(entry_id, fields, worker_id)
    finally:
        await close_redis_pool()
        print("Worker stopped cleanly.")


if __name__ == "__main__":
    asyncio.run(run_worker())
