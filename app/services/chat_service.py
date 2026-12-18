"""
Async Chat Gateway Service Layer.
Enqueues chat turns onto Redis Streams (`stream:chat_jobs`) with pre-resolved
RBAC/tenant context (never raw JWTs) and relays sequenced orchestrator events
via `chat:history:{job_id}` replay + Redis Pub/Sub (`chat:events:{job_id}`) SSE.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
from redis.exceptions import ResponseError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import UserContext
from app.core.redis import get_redis_client
from app.core.security import redact_sensitive_text, sign_internal_headers
from app.models.ticket import Ticket
from app.services.domain_config_service import get_effective_domain_config_payload
from app.schemas.chat import (
    ChatAcceptedResponse,
    ChatConversationListResponse,
    ChatConversationMessagesResponse,
    ChatJobStatusResponse,
    ChatMode,
    ChatRequest,
)

CHAT_JOBS_STREAM = "stream:chat_jobs"
CHAT_JOBS_CONSUMER_GROUP = "orchestrator_workers"
CHAT_JOBS_DLQ_STREAM = "stream:chat_jobs:dlq"
CHAT_JOBS_MAXLEN = 10000
CHAT_JOB_META_PREFIX = "chat:job:"
CHAT_HISTORY_KEY_PREFIX = "chat:history:"
CHAT_EVENT_CHANNEL_PREFIX = "chat:events:"
CHAT_RESULT_KEY_PREFIX = "job:result:"
CHAT_JOB_META_TTL_SECONDS = 3600
TERMINAL_EVENT_TYPES = frozenset({"done", "error"})
ORCHESTRATOR_HISTORY_TIMEOUT_SECONDS = 10.0
_SAFE_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9:._-]{1,200}$")
_orchestrator_transport_override: Optional[httpx.AsyncBaseTransport] = None
logger = logging.getLogger(__name__)


def set_orchestrator_transport_override(transport: Optional[httpx.AsyncBaseTransport]) -> None:
    """Test hook to inject httpx.MockTransport for deterministic Orchestrator proxy tests."""
    global _orchestrator_transport_override
    _orchestrator_transport_override = transport


class ChatNotFoundError(LookupError):
    """Raised when a target ticket or chat job does not exist in caller scope."""


class ChatForbiddenError(PermissionError):
    """Raised when caller is not authorized for the requested conversation channel/mode."""


class ChatValidationError(ValueError):
    """Raised when conversation identifier or pagination parameters are malformed."""


class ChatServiceUnavailableError(RuntimeError):
    """Raised when Redis Streams / PubSub or Orchestrator internal API cannot be reached."""


async def ensure_chat_stream_groups() -> None:
    """
    Idempotently create the `orchestrator_workers` consumer group on `stream:chat_jobs`.
    Safe to call at startup and before enqueueing; ignores BUSYGROUP if already present.
    """
    try:
        redis_client = get_redis_client()
        await redis_client.xgroup_create(
            name=CHAT_JOBS_STREAM,
            groupname=CHAT_JOBS_CONSUMER_GROUP,
            id="0",
            mkstream=True,
        )
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise
    except Exception:
        # Allow app boot / non-Redis tests even if Redis is temporarily unavailable
        pass


def format_sse_event(
    event_type: str,
    data: Any,
    *,
    seq: Optional[int] = None,
) -> str:
    """Serialize a typed event payload into a standard Server-Sent Events frame."""
    lines: list[str] = []
    if seq is not None:
        lines.append(f"id: {seq}")
    lines.append(f"event: {event_type}")
    lines.append(f"data: {json.dumps(data)}")
    return "\n".join(lines) + "\n\n"


def _parse_event_message(raw_payload: bytes | str) -> tuple[Optional[int], str, Any]:
    """Extract (seq, event_type, data) from a Redis Pub/Sub, history, or result payload."""
    text = raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else raw_payload
    parsed = json.loads(text)
    if isinstance(parsed, dict) and "type" in parsed:
        raw_seq = parsed.get("seq")
        seq = int(raw_seq) if isinstance(raw_seq, int) else None
        return seq, str(parsed["type"]), parsed.get("data")
    return None, "done", parsed


async def _validate_ticket_access(
    db: AsyncSession,
    *,
    ticket_id: uuid.UUID,
    current_user: UserContext,
) -> None:
    """Ensure an optional ticket_id exists within the caller's tenant and ownership scope."""
    stmt = select(Ticket.id).where(
        Ticket.id == ticket_id,
        Ticket.org_id == current_user.org_id,
    )
    if not current_user.has_permission("ticket.read:org"):
        if not current_user.customer_id:
            raise ChatNotFoundError("Ticket not found")
        stmt = stmt.where(Ticket.customer_id == current_user.customer_id)

    exists = (await db.execute(stmt)).scalar_one_or_none()
    if not exists:
        raise ChatNotFoundError("Ticket not found")


def _is_authorized_staff(current_user: UserContext) -> bool:
    """Return True when the authenticated caller is a staff member permitted for copilot mode."""
    return current_user.customer_id is None and (
        current_user.has_permission("ticket.read:org")
        or current_user.has_permission("ticket.write:org")
        or current_user.has_permission("*")
    )


def _resolve_authorized_history_mode(
    current_user: UserContext,
    requested_mode: Optional[ChatMode],
    *,
    conversation_id: Optional[str] = None,
) -> Optional[ChatMode]:
    """Enforce customer/copilot mode separation for conversation history reads."""
    if requested_mode == "copilot" or (
        conversation_id is not None and conversation_id.startswith("copilot:")
    ):
        if not _is_authorized_staff(current_user):
            raise ChatForbiddenError("End customers are not authorized to access copilot conversations")
        return requested_mode

    if requested_mode is None and not _is_authorized_staff(current_user):
        return "customer"
    return requested_mode


async def enqueue_chat_job(
    db: AsyncSession,
    *,
    current_user: UserContext,
    payload: ChatRequest,
) -> ChatAcceptedResponse:
    """
    Validate mode authorization and optional ticket binding, store job ownership metadata,
    and push a context-enriched job (with zero raw JWTs) onto `stream:chat_jobs`.
    """
    if payload.mode == "copilot" and not _is_authorized_staff(current_user):
        raise ChatForbiddenError("End customers are not authorized to use internal copilot mode")

    if payload.ticket_id is not None:
        await _validate_ticket_access(
            db,
            ticket_id=payload.ticket_id,
            current_user=current_user,
        )

    job_id = uuid.uuid4()
    thread_id = payload.thread_id or uuid.uuid4()
    sanitized_message = redact_sensitive_text(payload.message)
    domain_config = await get_effective_domain_config_payload(db, org_id=current_user.org_id)

    job_payload = {
        "job_id": str(job_id),
        "thread_id": str(thread_id),
        "ticket_id": str(payload.ticket_id) if payload.ticket_id else None,
        "mode": payload.mode,
        "message": sanitized_message,
        "context": {
            "user_id": str(current_user.user_id),
            "org_id": str(current_user.org_id),
            "customer_id": str(current_user.customer_id) if current_user.customer_id else None,
            "role": current_user.role,
            "permissions": current_user.permissions,
            "authorized_kb_tiers": current_user.authorized_kb_tiers,
            "mode": payload.mode,
            "domain_config": domain_config,
        },
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    job_meta = {
        "org_id": str(current_user.org_id),
        "user_id": str(current_user.user_id),
        "thread_id": str(thread_id),
        "mode": payload.mode,
    }

    try:
        redis_client = get_redis_client()
        await ensure_chat_stream_groups()
        await redis_client.set(
            f"{CHAT_JOB_META_PREFIX}{job_id}",
            json.dumps(job_meta),
            ex=CHAT_JOB_META_TTL_SECONDS,
        )
        await redis_client.xadd(
            CHAT_JOBS_STREAM,
            {"payload": json.dumps(job_payload)},
            maxlen=CHAT_JOBS_MAXLEN,
            approximate=True,
        )
    except Exception as exc:
        raise ChatServiceUnavailableError("Failed to enqueue chat job to Redis") from exc

    return ChatAcceptedResponse(
        job_id=job_id,
        thread_id=thread_id,
        mode=payload.mode,
        stream_url=f"/api/v1/chat/{job_id}/stream",
    )


async def verify_chat_job_access(
    *,
    job_id: uuid.UUID,
    current_user: UserContext,
) -> dict[str, Any]:
    """Verify the chat job exists and belongs to the authenticated caller and tenant."""
    try:
        redis_client = get_redis_client()
        raw_meta = await redis_client.get(f"{CHAT_JOB_META_PREFIX}{job_id}")
    except Exception as exc:
        raise ChatServiceUnavailableError("Failed to read chat job metadata from Redis") from exc

    if not raw_meta:
        raise ChatNotFoundError("Chat job not found")

    meta = json.loads(raw_meta.decode("utf-8") if isinstance(raw_meta, bytes) else raw_meta)
    if (
        meta.get("org_id") != str(current_user.org_id)
        or meta.get("user_id") != str(current_user.user_id)
    ):
        raise ChatNotFoundError("Chat job not found")
    return meta


async def get_chat_job_status(
    *,
    job_id: uuid.UUID,
    current_user: UserContext,
) -> ChatJobStatusResponse:
    """Return current status ('queued', 'done', or 'error') and terminal payload if finished."""
    meta = await verify_chat_job_access(job_id=job_id, current_user=current_user)
    thread_id = uuid.UUID(meta["thread_id"])
    mode = meta.get("mode", "customer")

    try:
        redis_client = get_redis_client()
        raw_result = await redis_client.get(f"{CHAT_RESULT_KEY_PREFIX}{job_id}")
    except Exception as exc:
        raise ChatServiceUnavailableError("Failed to read chat job result from Redis") from exc

    if not raw_result:
        return ChatJobStatusResponse(
            job_id=job_id,
            thread_id=thread_id,
            mode=mode,
            status="queued",
            result=None,
        )

    _seq, event_type, event_data = _parse_event_message(raw_result)
    status_val = "error" if event_type == "error" else "done"
    return ChatJobStatusResponse(
        job_id=job_id,
        thread_id=thread_id,
        mode=mode,
        status=status_val,
        result=event_data if isinstance(event_data, dict) else {"value": event_data},
    )


async def stream_chat_events(
    *,
    job_id: uuid.UUID,
    last_seq: int = 0,
    heartbeat_interval: float = 15.0,
) -> AsyncGenerator[str, None]:
    """
    Subscribe to `chat:events:{job_id}` first, replay unseen sequenced events from
    `chat:history:{job_id}` (or fallback `job:result:{job_id}`), and then tail live
    Pub/Sub events with sequence deduplication until `done` or `error`.
    """
    redis_client = get_redis_client()
    history_key = f"{CHAT_HISTORY_KEY_PREFIX}{job_id}"
    result_key = f"{CHAT_RESULT_KEY_PREFIX}{job_id}"
    channel = f"{CHAT_EVENT_CHANNEL_PREFIX}{job_id}"
    seen_max_seq = last_seq

    pubsub = redis_client.pubsub()
    await pubsub.subscribe(channel)
    try:
        # 1. Replay persisted events newer than last_seq
        history_items = await redis_client.lrange(history_key, 0, -1)
        for raw_item in history_items:
            seq, event_type, event_data = _parse_event_message(raw_item)
            if seq is not None and seq <= seen_max_seq:
                continue
            if seq is not None:
                seen_max_seq = seq
            yield format_sse_event(event_type, event_data, seq=seq)
            if event_type in TERMINAL_EVENT_TYPES:
                return

        # 2. Fallback to mandatory terminal result key if history list is absent/expired
        cached_result = await redis_client.get(result_key)
        if cached_result:
            seq, event_type, event_data = _parse_event_message(cached_result)
            if seq is None or seq > seen_max_seq:
                yield format_sse_event(event_type, event_data, seq=seq)
            return

        # 3. Tail live Pub/Sub stream, deduplicating against already-replayed seq IDs
        while True:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True,
                timeout=heartbeat_interval,
            )
            if message is None:
                yield ": keepalive\n\n"
                continue

            raw_data = message.get("data")
            if raw_data is None:
                continue

            seq, event_type, event_data = _parse_event_message(raw_data)
            if seq is not None and seq <= seen_max_seq:
                continue
            if seq is not None:
                seen_max_seq = seq

            yield format_sse_event(event_type, event_data, seq=seq)
            if event_type in TERMINAL_EVENT_TYPES:
                break
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.aclose()


async def _call_orchestrator_internal(
    method: str,
    path: str,
    *,
    params: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Execute an HMAC-signed internal GET request against the Orchestrator API."""
    settings = get_settings()
    base_url = (settings.ORCHESTRATOR_INTERNAL_URL or "").strip().rstrip("/")
    if not base_url:
        raise ChatServiceUnavailableError("ORCHESTRATOR_INTERNAL_URL is not configured")

    headers = sign_internal_headers(
        service_id="agentic-backend",
        method=method.upper(),
        path=path,
        body=b"",
        secret=settings.INTERNAL_SERVICE_KEY,
        include_request_id=True,
    )
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(ORCHESTRATOR_HISTORY_TIMEOUT_SECONDS)
    }
    if _orchestrator_transport_override is not None:
        client_kwargs["transport"] = _orchestrator_transport_override

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.request(
                method=method.upper(),
                url=f"{base_url}{path}",
                params=params,
                headers=headers,
            )
    except httpx.HTTPError as exc:
        logger.warning("Orchestrator history call failed (%s)", type(exc).__name__)
        raise ChatServiceUnavailableError("Orchestrator history service is unavailable") from exc

    if resp.status_code == 404:
        raise ChatNotFoundError("Conversation not found")
    if resp.status_code in (400, 422):
        raise ChatValidationError("Invalid conversation history query")
    if resp.status_code in (401, 403):
        logger.warning("Orchestrator rejected internal HMAC request with HTTP %s", resp.status_code)
        raise ChatServiceUnavailableError("Orchestrator internal authentication failed")
    if resp.status_code >= 500 or resp.status_code != 200:
        logger.warning("Orchestrator history endpoint returned unexpected status %s", resp.status_code)
        raise ChatServiceUnavailableError("Orchestrator history service is unavailable")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise ChatServiceUnavailableError("Malformed response from Orchestrator") from exc
    if not isinstance(payload, dict):
        raise ChatServiceUnavailableError("Malformed response from Orchestrator")
    return payload


async def list_user_conversations(
    *,
    db: Optional[AsyncSession] = None,
    current_user: UserContext,
    mode: Optional[ChatMode] = None,
    ticket_id: Optional[uuid.UUID] = None,
    limit: int = 20,
    offset: int = 0,
) -> ChatConversationListResponse:
    """List persistent AI conversations belonging strictly to the authenticated caller."""
    effective_mode = _resolve_authorized_history_mode(current_user, mode)
    if ticket_id is not None:
        if db is None:
            raise ChatValidationError("Database session is required when filtering by ticket_id")
        await _validate_ticket_access(db, ticket_id=ticket_id, current_user=current_user)
    params: dict[str, str] = {
        "org_id": str(current_user.org_id),
        "user_id": str(current_user.user_id),
        "limit": str(limit),
        "offset": str(offset),
    }
    if effective_mode is not None:
        params["mode"] = effective_mode
    if ticket_id is not None:
        params["ticket_id"] = str(ticket_id)

    raw = await _call_orchestrator_internal("GET", "/internal/conversations", params=params)
    return ChatConversationListResponse.model_validate(raw)


async def get_user_conversation_messages(
    *,
    db: Optional[AsyncSession] = None,
    current_user: UserContext,
    conversation_id: str,
    mode: Optional[ChatMode] = None,
    ticket_id: Optional[uuid.UUID] = None,
    limit: int = 100,
    offset: int = 0,
) -> ChatConversationMessagesResponse:
    """Fetch chronological message history for an owned persistent AI conversation."""
    clean_conv_id = conversation_id.strip()
    if (
        not clean_conv_id
        or ".." in clean_conv_id
        or _SAFE_CONVERSATION_ID_RE.fullmatch(clean_conv_id) is None
    ):
        raise ChatValidationError("Invalid conversation_id format")

    effective_mode = _resolve_authorized_history_mode(
        current_user,
        mode,
        conversation_id=clean_conv_id,
    )
    if ticket_id is not None:
        if db is None:
            raise ChatValidationError("Database session is required when filtering by ticket_id")
        await _validate_ticket_access(db, ticket_id=ticket_id, current_user=current_user)
    params: dict[str, str] = {
        "org_id": str(current_user.org_id),
        "user_id": str(current_user.user_id),
        "limit": str(limit),
        "offset": str(offset),
    }
    if effective_mode is not None:
        params["mode"] = effective_mode
    if ticket_id is not None:
        params["ticket_id"] = str(ticket_id)

    raw = await _call_orchestrator_internal(
        "GET",
        f"/internal/conversations/{clean_conv_id}/messages",
        params=params,
    )
    return ChatConversationMessagesResponse.model_validate(raw)
