"""
Pydantic Schemas for the Async Chat Gateway (Redis Streams + SSE Pub/Sub).
Matches CONTRACTS.md v4.1 Section 5.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

ChatMode = Literal["customer", "copilot"]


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
