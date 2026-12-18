"""
Pydantic v2 Schemas for Support Tickets, Public Dialogue Messages, and Internal Notes.
Adheres strictly to CONTRACTS.md Section 6.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

# ── Public Messages (Dialogue History) ───────────────────────────────────────

class TicketMessageCreate(BaseModel):
    """Payload to post a public message in a ticket conversation."""
    body: str = Field(..., min_length=1, max_length=10000, description="Message text content")
    sender_type: Optional[str] = Field(
        default=None,
        description=(
            "Deprecated: sender_type is strictly derived from the authenticated caller "
            "('customer' or 'support_agent'). Mismatched spoofing values are rejected with 403."
        ),
    )


class TicketMessageResponse(BaseModel):
    """Public dialogue message response."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ticket_id: uuid.UUID
    sender_type: str
    sender_id: Optional[uuid.UUID] = None
    body: str
    created_at: datetime


# ── Internal Notes (Staff-Only Whispers) ─────────────────────────────────────

class TicketNoteCreate(BaseModel):
    """Payload to add a private internal note to a ticket."""
    note: str = Field(..., min_length=1, max_length=10000, description="Internal staff note")


class TicketNoteResponse(BaseModel):
    """Internal note response matching CONTRACTS.md Section 6.5."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ticket_id: uuid.UUID
    org_id: uuid.UUID
    author_id: uuid.UUID
    note: str
    created_at: datetime


# ── Support Tickets ──────────────────────────────────────────────────────────

class TicketCreate(BaseModel):
    """Payload for submitting a new support ticket (CONTRACTS.md Section 6.3)."""
    title: str = Field(..., min_length=3, max_length=255)
    description: str = Field(..., min_length=5, max_length=10000)
    category: str = Field(..., min_length=2, max_length=64, description="e.g. Billing, Technical, Product")
    priority: str = Field(default="medium", description="low | medium | high | urgent")
    channel: str = Field(default="web", description="chat | email | web | phone")
    product_name: Optional[str] = Field(default=None, max_length=255)
    customer_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Target customer UUID. Ignored for customer callers; validated for staff callers.",
    )
    assigned_agent_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Optional staff assignee UUID (staff callers only). Leave null for auto-assign.",
    )


class TicketAssignRequest(BaseModel):
    """Payload for manual assignment, reassignment, or unassignment."""

    assigned_agent_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Target staff agent UUID within the same org, or null to unassign.",
    )


class TicketAutoAssignRequest(BaseModel):
    """Optional payload for manual/re-run automatic ticket assignment."""

    strategy: Optional[Literal["round_robin", "least_loaded"]] = Field(
        default=None,
        description="Override organization routing strategy for this assignment.",
    )
    force: bool = Field(
        default=False,
        description="Allow overwriting an existing assigned_agent_id.",
    )


class TicketStatusUpdate(BaseModel):
    """Payload for updating ticket lifecycle status (CONTRACTS.md Section 6.4)."""
    status: str = Field(..., description="open | in_progress | resolved | closed")
    resolution: Optional[str] = Field(default=None, max_length=5000, description="Resolution summary")


class TicketResponse(BaseModel):
    """Full ticket representation."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    org_id: uuid.UUID
    customer_id: uuid.UUID
    assigned_agent_id: Optional[uuid.UUID] = None
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    title: str
    description: str
    status: str
    priority: str
    category: str
    channel: str
    product_name: Optional[str] = None
    csat_rating: Optional[int] = None
    resolution: Optional[str] = None
    first_response_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class TicketCountResponse(BaseModel):
    """Authorized COUNT query response matching applied filters."""

    total_count: Optional[int] = None
    exact: bool = True
    applied_filters: dict[str, object] = Field(default_factory=dict)


class TicketSummaryResponse(BaseModel):
    """Authorized aggregate ticket summary across status, priority, category, and channel."""

    total_count: int = 0
    open_count: int = 0
    in_progress_count: int = 0
    resolved_count: int = 0
    closed_count: int = 0
    unassigned_count: int = 0
    by_status: dict[str, int] = Field(default_factory=dict)
    by_priority: dict[str, int] = Field(default_factory=dict)
    by_category: dict[str, int] = Field(default_factory=dict)
    by_channel: dict[str, int] = Field(default_factory=dict)
    applied_filters: dict[str, object] = Field(default_factory=dict)
