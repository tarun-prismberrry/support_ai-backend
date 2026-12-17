"""
Async Chat Gateway API Routes.
Enqueues chat turns onto Redis Streams and streams orchestrator replies via SSE.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import UserContext, get_current_user
from app.schemas.chat import (
    ChatAcceptedResponse,
    ChatConversationListResponse,
    ChatConversationMessagesResponse,
    ChatJobStatusResponse,
    ChatMode,
    ChatRequest,
)
from app.services import chat_service

router = APIRouter(prefix="/chat", tags=["Async Chat Gateway"])


def _resolve_last_seq(last_seq: int, last_event_id: Optional[str]) -> int:
    """Resolve effective SSE replay cursor from query param and Last-Event-ID header."""
    if last_event_id:
        try:
            parsed = int(last_event_id.strip())
            if parsed >= 0:
                return max(last_seq, parsed)
        except ValueError:
            pass
    return last_seq


@router.post(
    "",
    response_model=ChatAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def enqueue_chat(
    payload: ChatRequest,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChatAcceptedResponse:
    """
    Validate JWT and optional ticket ownership, push a context-enriched job
    (with zero raw JWTs) to `stream:chat_jobs`, and return SSE stream metadata.
    """
    try:
        return await chat_service.enqueue_chat_job(
            db,
            current_user=current_user,
            payload=payload,
        )
    except chat_service.ChatForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except chat_service.ChatNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except chat_service.ChatServiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/conversations",
    response_model=ChatConversationListResponse,
    status_code=status.HTTP_200_OK,
)
async def list_chat_conversations(
    mode: Optional[ChatMode] = Query(None, description="Filter by conversation channel ('customer' or 'copilot')"),
    ticket_id: Optional[uuid.UUID] = Query(None, description="Filter by associated ticket UUID"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChatConversationListResponse:
    """List persisted AI conversations scoped to the authenticated caller and tenant."""
    try:
        return await chat_service.list_user_conversations(
            db=db,
            current_user=current_user,
            mode=mode,
            ticket_id=ticket_id,
            limit=limit,
            offset=offset,
        )
    except chat_service.ChatForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except chat_service.ChatNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except chat_service.ChatValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except chat_service.ChatServiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=ChatConversationMessagesResponse,
    status_code=status.HTTP_200_OK,
)
async def get_chat_conversation_messages(
    conversation_id: str,
    mode: Optional[ChatMode] = Query(None, description="Optional channel scope ('customer' or 'copilot')"),
    ticket_id: Optional[uuid.UUID] = Query(None, description="Optional associated ticket UUID scope"),
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChatConversationMessagesResponse:
    """Retrieve persisted chronological message history for an owned AI conversation."""
    try:
        return await chat_service.get_user_conversation_messages(
            db=db,
            current_user=current_user,
            conversation_id=conversation_id,
            mode=mode,
            ticket_id=ticket_id,
            limit=limit,
            offset=offset,
        )
    except chat_service.ChatForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except chat_service.ChatNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except chat_service.ChatValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except chat_service.ChatServiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/{job_id}",
    response_model=ChatJobStatusResponse,
    status_code=status.HTTP_200_OK,
)
async def get_chat_status(
    job_id: uuid.UUID,
    current_user: UserContext = Depends(get_current_user),
) -> ChatJobStatusResponse:
    """Inspect current queue/completion status for a chat job owned by the caller."""
    try:
        return await chat_service.get_chat_job_status(
            job_id=job_id,
            current_user=current_user,
        )
    except chat_service.ChatNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except chat_service.ChatServiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/{job_id}/stream",
    status_code=status.HTTP_200_OK,
    responses={
        200: {
            "description": "Server-Sent Events stream of orchestrator events",
            "content": {"text/event-stream": {}},
        }
    },
)
async def stream_chat_job(
    job_id: uuid.UUID,
    last_seq: int = Query(0, ge=0, description="Replay events strictly after this sequence ID"),
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
    current_user: UserContext = Depends(get_current_user),
) -> StreamingResponse:
    """
    Replay missed events from `chat:history:{job_id}` and stream live events from
    `chat:events:{job_id}` (`status`, `token`, `tool_call`, `hitl_required`, `done`, `error`).
    """
    try:
        await chat_service.verify_chat_job_access(
            job_id=job_id,
            current_user=current_user,
        )
    except chat_service.ChatNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except chat_service.ChatServiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    effective_last_seq = _resolve_last_seq(last_seq, last_event_id)
    return StreamingResponse(
        chat_service.stream_chat_events(job_id=job_id, last_seq=effective_last_seq),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
