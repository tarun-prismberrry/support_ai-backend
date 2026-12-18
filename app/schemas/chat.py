"""
Pydantic Schemas for the Async Chat Gateway (Redis Streams + SSE Pub/Sub).
Matches CONTRACTS.md v4.1 Section 5.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

ChatMode = Literal["customer", "copilot"]
PersistedRole = Literal["human", "ai"]


class ChatRequest(BaseModel):
    """Payload to enqueue an asynchronous AI orchestrator chat turn."""

    thread_id: Optional[uuid.UUID] = None
    ticket_id: Optional[uuid.UUID] = None
    mode: ChatMode = Field(
        default="customer",
        description="Conversation channel: 'customer' (user support) or 'copilot' (private staff copilot)",
    )
    message: str = Field(..., min_length=1, max_length=10000)

    @field_validator("message")
    @classmethod
    def validate_non_empty_message(cls, value: str) -> str:
        """Reject whitespace-only chat prompts."""
        stripped = value.strip()
        if not stripped:
            raise ValueError("Chat message cannot be blank")
        return stripped


class ChatAcceptedResponse(BaseModel):
    """202 Accepted response returning job tracking IDs, channel mode, and SSE stream endpoint."""

    job_id: uuid.UUID
    thread_id: uuid.UUID
    mode: ChatMode
    stream_url: str


class ChatJobStatusResponse(BaseModel):
    """Polling/inspection view of an asynchronous chat job."""

    job_id: uuid.UUID
    thread_id: uuid.UUID
    mode: ChatMode
    status: Literal["queued", "done", "error"]
    result: Optional[dict[str, Any]] = None


class ChatConversationSummary(BaseModel):
    """Grouped persistent AI conversation summary owned by the caller."""

    conversation_id: str
    thread_id: uuid.UUID
    mode: ChatMode
    ticket_id: Optional[uuid.UUID] = None
    title: str
    message_count: int
    last_message: Optional[str] = None
    last_message_role: Optional[PersistedRole] = None
    created_at: datetime
    updated_at: datetime


class ChatConversationListResponse(BaseModel):
    """Paginated list of persistent AI conversations for the authenticated caller."""

    items: list[ChatConversationSummary]
    total: int
    limit: int
    offset: int


class ChatHistoryMessage(BaseModel):
    """Single persisted turn in chronological order."""

    message_id: uuid.UUID
    role: PersistedRole
    content: str
    message_order: int
    metadata: Optional[dict[str, Any]] = None
    created_at: datetime


class ChatConversationMessagesResponse(BaseModel):
    """Paginated chronological message history for an owned conversation."""

    conversation_id: str
    thread_id: uuid.UUID
    mode: ChatMode
    messages: list[ChatHistoryMessage]
    total: int
    limit: int
    offset: int
