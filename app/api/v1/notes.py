"""
Internal Staff Notes API Routes (Private Whispers).
Strictly guarded by ticket.note:read and ticket.note:write permissions.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import UserContext, require_permission
from app.core.pagination import (
    SortColumnSpec,
    build_user_scope_hash,
    paginate_keyset_query,
    resolve_page_size,
    validate_sort_order,
)
from app.models.ticket import Ticket, TicketNote
from app.schemas.pagination import PaginatedResponse
from app.schemas.ticket import TicketNoteCreate, TicketNoteResponse

router = APIRouter(prefix="/tickets/{ticket_id}/notes", tags=["Internal Notes"])

NOTE_SORT_SPECS: dict[str, list[SortColumnSpec]] = {
    "created_at_asc": [
        SortColumnSpec(TicketNote.created_at, descending=False, kind="datetime"),
        SortColumnSpec(TicketNote.id, descending=False, kind="uuid"),
    ],
    "created_at_desc": [
        SortColumnSpec(TicketNote.created_at, descending=True, kind="datetime"),
        SortColumnSpec(TicketNote.id, descending=True, kind="uuid"),
    ],
}


@router.get("", response_model=PaginatedResponse[TicketNoteResponse], status_code=status.HTTP_200_OK)
async def list_internal_notes(
    ticket_id: uuid.UUID,
    sort_order: str = Query("created_at_asc", description="created_at_asc | created_at_desc"),
    cursor: Optional[str] = Query(None, description="Opaque keyset pagination cursor"),
    page_size: Optional[int] = Query(None, ge=1),
    limit: Optional[int] = Query(None, ge=1),
    include_total: bool = Query(True),
    current_user: UserContext = Depends(require_permission("ticket.note:read")),
    db: AsyncSession = Depends(get_db),
) -> PaginatedResponse[TicketNoteResponse]:
    """
    Retrieve internal staff notes with cursor-based keyset pagination.
    Strictly forbidden to customers.
    """
    t_stmt = select(Ticket.id).where(Ticket.id == ticket_id, Ticket.org_id == current_user.org_id)
    if not (await db.execute(t_stmt)).scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    effective_page_size = resolve_page_size(page_size, limit=limit)
    validated_sort = validate_sort_order(sort_order, NOTE_SORT_SPECS)
    sort_specs = NOTE_SORT_SPECS[validated_sort]

    base_stmt = select(TicketNote).where(
        TicketNote.ticket_id == ticket_id,
        TicketNote.org_id == current_user.org_id,
    )
    scope_hash = build_user_scope_hash(
        current_user,
        relevant_permissions=("ticket.note:read",),
        extra_tags=(f"ticket:{ticket_id}",),
    )
    return await paginate_keyset_query(
        db=db,
        base_stmt=base_stmt,
        resource="ticket_notes",
        org_id=current_user.org_id,
        user_id=current_user.user_id,
        scope_hash=scope_hash,
        sort_order=validated_sort,
        sort_specs=sort_specs,
        applied_filters={"ticket_id": ticket_id},
        page_size=effective_page_size,
        cursor=cursor,
        include_total=include_total,
        key_extractor=lambda row: [row.created_at, row.id],
        item_serializer=lambda row: TicketNoteResponse.model_validate(row),
    )


@router.post("", response_model=TicketNoteResponse, status_code=status.HTTP_201_CREATED)
async def add_internal_note(
    ticket_id: uuid.UUID,
    payload: TicketNoteCreate,
    current_user: UserContext = Depends(require_permission("ticket.note:write")),
    db: AsyncSession = Depends(get_db),
) -> TicketNote:
    """
    Add a private staff whisper to a ticket. Strictly forbidden to customers.
    """
    t_stmt = select(Ticket).where(Ticket.id == ticket_id, Ticket.org_id == current_user.org_id)
    t_res = await db.execute(t_stmt)
    if not t_res.scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    note = TicketNote(
        org_id=current_user.org_id,
        ticket_id=ticket_id,
        author_id=current_user.id,
        note=payload.note.strip(),
    )
    db.add(note)
    await db.commit()
    await db.refresh(note)
    return note
