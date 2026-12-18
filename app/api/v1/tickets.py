"""
Support Ticket and Public Dialogue Message API Routes.
Enforces multi-tenant scoping, state transitions, and RBAC rules (CONTRACTS.md Section 6).
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Literal, Optional

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_log
from app.core.config import get_settings
from app.core.database import async_session_factory, get_db, set_db_tenant_context
from app.core.dependencies import UserContext, get_current_user, require_permission
from app.core.pagination import (
    SortColumnSpec,
    build_user_scope_hash,
    canonicalize_filters,
    execute_bounded_count,
    paginate_keyset_query,
    resolve_page_size,
    validate_sort_order,
)
from app.models.ticket import Ticket, TicketMessage
from app.models.user import Customer
from app.schemas.pagination import PaginatedResponse
from app.schemas.ticket import (
    TicketAssignRequest,
    TicketAutoAssignRequest,
    TicketCountResponse,
    TicketCreate,
    TicketMessageCreate,
    TicketMessageResponse,
    TicketResponse,
    TicketStatusUpdate,
    TicketSummaryResponse,
)
from app.services.ticket_assignment_service import (
    AssignmentBadRequestError,
    AssignmentConflictError,
    AssignmentNotFoundError,
    _validate_target_agent,
    assign_ticket_manual,
    auto_assign_ticket,
    claim_ticket,
)

router = APIRouter(prefix="/tickets", tags=["Tickets"])

# Valid state machine transitions
VALID_TRANSITIONS: dict[str, set[str]] = {
    "open": {"in_progress", "resolved", "closed"},
    "in_progress": {"resolved", "closed", "open"},
    "resolved": {"closed", "in_progress"},
    "closed": {"in_progress"},
}


TICKET_SORT_SPECS: dict[str, list[SortColumnSpec]] = {
    "created_at_desc": [
        SortColumnSpec(Ticket.created_at, descending=True, kind="datetime"),
        SortColumnSpec(Ticket.id, descending=True, kind="uuid"),
    ],
    "created_at_asc": [
        SortColumnSpec(Ticket.created_at, descending=False, kind="datetime"),
        SortColumnSpec(Ticket.id, descending=False, kind="uuid"),
    ],
    "updated_at_desc": [
        SortColumnSpec(Ticket.updated_at, descending=True, kind="datetime"),
        SortColumnSpec(Ticket.id, descending=True, kind="uuid"),
    ],
    "updated_at_asc": [
        SortColumnSpec(Ticket.updated_at, descending=False, kind="datetime"),
        SortColumnSpec(Ticket.id, descending=False, kind="uuid"),
    ],
}

TICKET_MESSAGE_SORT_SPECS: dict[str, list[SortColumnSpec]] = {
    "created_at_asc": [
        SortColumnSpec(TicketMessage.created_at, descending=False, kind="datetime"),
        SortColumnSpec(TicketMessage.id, descending=False, kind="uuid"),
    ],
    "created_at_desc": [
        SortColumnSpec(TicketMessage.created_at, descending=True, kind="datetime"),
        SortColumnSpec(TicketMessage.id, descending=True, kind="uuid"),
    ],
}

_TICKET_READ_PERMS = ("ticket.read:org", "ticket.read:assigned", "ticket.read:own")


def _resolve_ticket_read_scope(current_user: UserContext) -> tuple[str, bool]:
    """
    Resolve caller's ticket visibility scope (`org`, `assigned`, or `own`).
    Returns `(scope_mode, is_staff)` or raises 403 if caller lacks all ticket read perms.
    """
    if current_user.has_permission("ticket.read:org"):
        return "org", True
    if current_user.has_permission("ticket.read:assigned"):
        return "assigned", True
    if current_user.has_permission("ticket.read:own"):
        return "own", False
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Permission denied: missing ticket read permission",
    )


def _build_filtered_tickets_query(
    current_user: UserContext,
    *,
    query: Optional[str] = None,
    status_filter: Optional[str] = None,
    priority_filter: Optional[str] = None,
    category_filter: Optional[str] = None,
    customer_id: Optional[uuid.UUID] = None,
    assigned_agent_id: Optional[uuid.UUID] = None,
    unassigned: bool = False,
    channel_filter: Optional[str] = None,
    product_name: Optional[str] = None,
    created_after: Optional[datetime] = None,
    created_before: Optional[datetime] = None,
) -> tuple[Any, dict[str, Any], bool, str, bool]:
    """
    Construct tenant- and RBAC-scoped Ticket base SELECT query plus normalized filter dict.
    Returns `(stmt, applied_filters, is_staff, scope_hash, has_empty_scope)`.
    """
    scope_mode, is_staff = _resolve_ticket_read_scope(current_user)
    scope_hash = build_user_scope_hash(
        current_user,
        relevant_permissions=_TICKET_READ_PERMS,
        extra_tags=(scope_mode,),
    )
    stmt = select(Ticket).where(Ticket.org_id == current_user.org_id)

    if scope_mode == "own":
        if not current_user.customer_id:
            return stmt.where(sa.false()), {}, False, scope_hash, True
        if customer_id is not None and customer_id != current_user.customer_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Customers cannot filter tickets for another customer",
            )
        if assigned_agent_id is not None or unassigned:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Customers cannot filter tickets by internal agent assignment",
            )
        stmt = stmt.where(Ticket.customer_id == current_user.customer_id)
    elif scope_mode == "assigned":
        stmt = stmt.where(Ticket.assigned_agent_id == current_user.user_id)
        if customer_id is not None:
            stmt = stmt.where(Ticket.customer_id == customer_id)
    else:
        if customer_id is not None:
            stmt = stmt.where(Ticket.customer_id == customer_id)

    if status_filter and status_filter.strip():
        stmt = stmt.where(Ticket.status == status_filter.strip().lower())
    if priority_filter and priority_filter.strip():
        stmt = stmt.where(Ticket.priority == priority_filter.strip().lower())
    if category_filter and category_filter.strip():
        stmt = stmt.where(Ticket.category.ilike(category_filter.strip()))
    if channel_filter and channel_filter.strip():
        stmt = stmt.where(Ticket.channel == channel_filter.strip().lower())
    if product_name and product_name.strip():
        stmt = stmt.where(Ticket.product_name.ilike(f"%{product_name.strip()}%"))
    if created_after is not None:
        stmt = stmt.where(Ticket.created_at >= created_after)
    if created_before is not None:
        stmt = stmt.where(Ticket.created_at <= created_before)

    if is_staff:
        if unassigned:
            stmt = stmt.where(Ticket.assigned_agent_id.is_(None))
        elif assigned_agent_id is not None:
            stmt = stmt.where(Ticket.assigned_agent_id == assigned_agent_id)

    if query and query.strip():
        search_pattern = f"%{query.strip()}%"
        stmt = stmt.where(
            or_(
                Ticket.title.ilike(search_pattern),
                Ticket.description.ilike(search_pattern),
            )
        )

    applied_filters = canonicalize_filters(
        {
            "query": query,
            "status": status_filter.strip().lower() if status_filter and status_filter.strip() else None,
            "priority": (
                priority_filter.strip().lower()
                if priority_filter and priority_filter.strip()
                else None
            ),
            "category": (
                category_filter.strip().lower()
                if category_filter and category_filter.strip()
                else None
            ),
            "customer_id": customer_id,
            "assigned_agent_id": None if unassigned else assigned_agent_id,
            "unassigned": True if (is_staff and unassigned) else None,
            "channel": (
                channel_filter.strip().lower()
                if channel_filter and channel_filter.strip()
                else None
            ),
            "product_name": product_name,
            "created_after": created_after,
            "created_before": created_before,
        }
    )
    return stmt, applied_filters, is_staff, scope_hash, False


def _sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula-injection prefixes on CSV export."""
    text_val = "" if value is None else str(value)
    if text_val and text_val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text_val
    return text_val


@router.get("", response_model=PaginatedResponse[TicketResponse], status_code=status.HTTP_200_OK)
async def list_or_search_tickets(
    query: Optional[str] = Query(None, description="Case-insensitive search on title/description"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by status"),
    priority_filter: Optional[str] = Query(None, alias="priority", description="Filter by priority"),
    category_filter: Optional[str] = Query(None, alias="category", description="Filter by category"),
    customer_id: Optional[uuid.UUID] = Query(None, description="Filter by customer UUID (staff only)"),
    assigned_agent_id: Optional[uuid.UUID] = Query(None, description="Filter by assigned staff agent UUID"),
    unassigned: bool = Query(False, description="When true, return only unassigned tickets"),
    channel_filter: Optional[str] = Query(None, alias="channel", description="Filter by channel"),
    product_name: Optional[str] = Query(None, description="Filter by product name substring"),
    created_after: Optional[datetime] = Query(None, description="Filter created_at >= ISO timestamp"),
    created_before: Optional[datetime] = Query(None, description="Filter created_at <= ISO timestamp"),
    sort_order: str = Query("created_at_desc", description="created_at_desc | created_at_asc | updated_at_desc | updated_at_asc"),
    cursor: Optional[str] = Query(None, description="Opaque keyset pagination cursor"),
    page_size: Optional[int] = Query(None, ge=1, description="Items per page (default 10, max configurable)"),
    limit: Optional[int] = Query(None, ge=1, description="Deprecated alias for page_size"),
    include_total: bool = Query(True, description="Include bounded total_count metadata"),
    force_recount: bool = Query(False, description="Bypass short count cache and recompute COUNT(*)"),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedResponse[TicketResponse]:
    """
    List or search tickets using deterministic keyset cursor pagination.
    Staff sees all org tickets (enriched with customer info); customers see only their own.
    """
    effective_page_size = resolve_page_size(page_size, limit=limit)
    validated_sort = validate_sort_order(sort_order, TICKET_SORT_SPECS)
    sort_specs = TICKET_SORT_SPECS[validated_sort]

    base_stmt, applied_filters, is_staff, scope_hash, _is_empty = _build_filtered_tickets_query(
        current_user,
        query=query,
        status_filter=status_filter,
        priority_filter=priority_filter,
        category_filter=category_filter,
        customer_id=customer_id,
        assigned_agent_id=assigned_agent_id,
        unassigned=unassigned,
        channel_filter=channel_filter,
        product_name=product_name,
        created_after=created_after,
        created_before=created_before,
    )

    sort_attr = "updated_at" if validated_sort.startswith("updated_at") else "created_at"
    page_result = await paginate_keyset_query(
        db=db,
        base_stmt=base_stmt,
        resource="tickets",
        org_id=current_user.org_id,
        user_id=current_user.user_id,
        scope_hash=scope_hash,
        sort_order=validated_sort,
        sort_specs=sort_specs,
        applied_filters=applied_filters,
        page_size=effective_page_size,
        cursor=cursor,
        include_total=include_total,
        force_recount=force_recount,
        key_extractor=lambda row: [getattr(row, sort_attr), row.id],
        item_serializer=lambda row: TicketResponse.model_validate(row),
    )

    if is_staff and page_result.items:
        cust_ids = {item.customer_id for item in page_result.items}
        cust_rows = (
            await db.execute(
                select(Customer.id, Customer.full_name, Customer.email).where(
                    Customer.org_id == current_user.org_id,
                    Customer.id.in_(cust_ids),
                )
            )
        ).all()
        cust_map = {row.id: (row.full_name, row.email) for row in cust_rows}
        for item in page_result.items:
            info = cust_map.get(item.customer_id)
            if info:
                item.customer_name = info[0]
                item.customer_email = info[1]

    return page_result


@router.get("/count", response_model=TicketCountResponse, status_code=status.HTTP_200_OK)
async def count_tickets(
    query: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    priority_filter: Optional[str] = Query(None, alias="priority"),
    category_filter: Optional[str] = Query(None, alias="category"),
    customer_id: Optional[uuid.UUID] = Query(None),
    assigned_agent_id: Optional[uuid.UUID] = Query(None),
    unassigned: bool = Query(False),
    channel_filter: Optional[str] = Query(None, alias="channel"),
    product_name: Optional[str] = Query(None),
    created_after: Optional[datetime] = Query(None),
    created_before: Optional[datetime] = Query(None),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TicketCountResponse:
    """Execute an authorized COUNT(*) query matching the caller's RBAC scope and filters."""
    base_stmt, applied_filters, _is_staff, _scope_hash, is_empty = _build_filtered_tickets_query(
        current_user,
        query=query,
        status_filter=status_filter,
        priority_filter=priority_filter,
        category_filter=category_filter,
        customer_id=customer_id,
        assigned_agent_id=assigned_agent_id,
        unassigned=unassigned,
        channel_filter=channel_filter,
        product_name=product_name,
        created_after=created_after,
        created_before=created_before,
    )
    if is_empty:
        return TicketCountResponse(total_count=0, exact=True, applied_filters=applied_filters)

    count_stmt = select(func.count()).select_from(base_stmt.order_by(None).subquery())
    total = await execute_bounded_count(db, count_stmt)
    return TicketCountResponse(
        total_count=total,
        exact=(total is not None),
        applied_filters=applied_filters,
    )


@router.get("/summary", response_model=TicketSummaryResponse, status_code=status.HTTP_200_OK)
async def summarize_tickets(
    query: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    priority_filter: Optional[str] = Query(None, alias="priority"),
    category_filter: Optional[str] = Query(None, alias="category"),
    customer_id: Optional[uuid.UUID] = Query(None),
    assigned_agent_id: Optional[uuid.UUID] = Query(None),
    unassigned: bool = Query(False),
    channel_filter: Optional[str] = Query(None, alias="channel"),
    product_name: Optional[str] = Query(None),
    created_after: Optional[datetime] = Query(None),
    created_before: Optional[datetime] = Query(None),
    current_user: UserContext = Depends(require_permission("ticket.read:org")),
    db: AsyncSession = Depends(get_db),
) -> TicketSummaryResponse:
    """Compute database-level GROUP BY ticket counts without loading rows into memory."""
    base_stmt, applied_filters, _is_staff, _scope_hash, is_empty = _build_filtered_tickets_query(
        current_user,
        query=query,
        status_filter=status_filter,
        priority_filter=priority_filter,
        category_filter=category_filter,
        customer_id=customer_id,
        assigned_agent_id=assigned_agent_id,
        unassigned=unassigned,
        channel_filter=channel_filter,
        product_name=product_name,
        created_after=created_after,
        created_before=created_before,
    )
    if is_empty:
        return TicketSummaryResponse(applied_filters=applied_filters)

    sub = base_stmt.order_by(None).subquery()

    totals_row = (
        await db.execute(
            select(
                func.count(sub.c.id).label("total_count"),
                func.sum(case((sub.c.status == "open", 1), else_=0)).label("open_count"),
                func.sum(case((sub.c.status == "in_progress", 1), else_=0)).label("in_progress_count"),
                func.sum(case((sub.c.status == "resolved", 1), else_=0)).label("resolved_count"),
                func.sum(case((sub.c.status == "closed", 1), else_=0)).label("closed_count"),
                func.sum(case((sub.c.assigned_agent_id.is_(None), 1), else_=0)).label("unassigned_count"),
            )
        )
    ).one()

    async def _group_counts(col: Any) -> dict[str, int]:
        rows = (
            await db.execute(
                select(col, func.count(sub.c.id)).group_by(col)
            )
        ).all()
        return {str(key): int(cnt) for key, cnt in rows if key is not None}

    by_status = await _group_counts(sub.c.status)
    by_priority = await _group_counts(sub.c.priority)
    by_category = await _group_counts(sub.c.category)
    by_channel = await _group_counts(sub.c.channel)

    return TicketSummaryResponse(
        total_count=int(totals_row.total_count or 0),
        open_count=int(totals_row.open_count or 0),
        in_progress_count=int(totals_row.in_progress_count or 0),
        resolved_count=int(totals_row.resolved_count or 0),
        closed_count=int(totals_row.closed_count or 0),
        unassigned_count=int(totals_row.unassigned_count or 0),
        by_status=by_status,
        by_priority=by_priority,
        by_category=by_category,
        by_channel=by_channel,
        applied_filters=applied_filters,
    )


@router.get("/export", status_code=status.HTTP_200_OK)
async def export_tickets(
    export_format: Literal["csv", "json"] = Query("csv", alias="format"),
    query: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    priority_filter: Optional[str] = Query(None, alias="priority"),
    category_filter: Optional[str] = Query(None, alias="category"),
    customer_id: Optional[uuid.UUID] = Query(None),
    assigned_agent_id: Optional[uuid.UUID] = Query(None),
    unassigned: bool = Query(False),
    channel_filter: Optional[str] = Query(None, alias="channel"),
    product_name: Optional[str] = Query(None),
    created_after: Optional[datetime] = Query(None),
    created_before: Optional[datetime] = Query(None),
    sort_order: str = Query("created_at_desc"),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Stream authorized tickets in keyset batches up to configured export row bound."""
    settings = get_settings()
    validated_sort = validate_sort_order(sort_order, TICKET_SORT_SPECS)
    sort_specs = TICKET_SORT_SPECS[validated_sort]
    base_stmt, _filters, _is_staff, _scope_hash, is_empty = _build_filtered_tickets_query(
        current_user,
        query=query,
        status_filter=status_filter,
        priority_filter=priority_filter,
        category_filter=category_filter,
        customer_id=customer_id,
        assigned_agent_id=assigned_agent_id,
        unassigned=unassigned,
        channel_filter=channel_filter,
        product_name=product_name,
        created_after=created_after,
        created_before=created_before,
    )

    max_rows = int(settings.PAGINATION_EXPORT_MAX_ROWS)
    total_count = 0 if is_empty else await execute_bounded_count(
        db,
        select(func.count()).select_from(base_stmt.order_by(None).subquery()),
    )
    truncated = bool(total_count is not None and total_count > max_rows)

    sort_attr = "updated_at" if validated_sort.startswith("updated_at") else "created_at"
    order_clauses = [
        sa.desc(spec.column) if spec.descending else sa.asc(spec.column)
        for spec in sort_specs
    ]

    async def _iter_batches():
        if is_empty:
            return
        async with async_session_factory() as stream_db:
            await set_db_tenant_context(stream_db, current_user.org_id)
            emitted = 0
            last_key: Optional[tuple[Any, Any]] = None
            batch_size = 500
            while emitted < max_rows:
                remaining = min(batch_size, max_rows - emitted)
                stmt = base_stmt
                if last_key is not None:
                    cols = [spec.column for spec in sort_specs]
                    if sort_specs[0].descending:
                        stmt = stmt.where(sa.tuple_(*cols) < sa.tuple_(*last_key))
                    else:
                        stmt = stmt.where(sa.tuple_(*cols) > sa.tuple_(*last_key))
                stmt = stmt.order_by(*order_clauses).limit(remaining)
                rows = list((await stream_db.execute(stmt)).scalars().all())
                if not rows:
                    break
                yield rows
                emitted += len(rows)
                last_row = rows[-1]
                last_key = (getattr(last_row, sort_attr), last_row.id)
                if len(rows) < remaining:
                    break

    headers = {
        "X-Export-Max-Rows": str(max_rows),
        "X-Export-Truncated": "true" if truncated else "false",
    }

    if export_format == "json":
        headers["Content-Disposition"] = 'attachment; filename="tickets-export.json"'

        async def _json_stream():
            yield "["
            first = True
            async for batch in _iter_batches():
                for row in batch:
                    item_json = TicketResponse.model_validate(row).model_dump_json()
                    if not first:
                        yield ","
                    first = False
                    yield item_json
            yield "]"

        return StreamingResponse(_json_stream(), media_type="application/json", headers=headers)

    headers["Content-Disposition"] = 'attachment; filename="tickets-export.csv"'

    async def _csv_stream():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "id",
            "title",
            "status",
            "priority",
            "category",
            "channel",
            "product_name",
            "customer_id",
            "assigned_agent_id",
            "created_at",
            "updated_at",
        ])
        yield buf.getvalue()
        buf.seek(0)
        buf.truncate(0)

        async for batch in _iter_batches():
            for row in batch:
                writer.writerow([
                    _sanitize_csv_cell(row.id),
                    _sanitize_csv_cell(row.title),
                    _sanitize_csv_cell(row.status),
                    _sanitize_csv_cell(row.priority),
                    _sanitize_csv_cell(row.category),
                    _sanitize_csv_cell(row.channel),
                    _sanitize_csv_cell(row.product_name or ""),
                    _sanitize_csv_cell(row.customer_id),
                    _sanitize_csv_cell(row.assigned_agent_id or ""),
                    _sanitize_csv_cell(row.created_at.isoformat()),
                    _sanitize_csv_cell(row.updated_at.isoformat()),
                ])
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)

    return StreamingResponse(_csv_stream(), media_type="text/csv", headers=headers)


@router.post("", response_model=TicketResponse, status_code=status.HTTP_201_CREATED)
async def create_ticket(
    payload: TicketCreate,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Ticket:
    """
    Create a new support ticket.
    Customers automatically bind their own customer_id. Staff can target a customer.
    """
    is_staff = current_user.has_permission("ticket.write:org") or current_user.has_permission("*")

    if is_staff:
        if not payload.customer_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Staff callers must specify 'customer_id'",
            )
        target_customer_id = payload.customer_id
        # Verify customer exists in the same tenant
        cust_stmt = select(Customer).where(
            Customer.id == target_customer_id,
            Customer.org_id == current_user.org_id,
        )
        cust_res = await db.execute(cust_stmt)
        if not cust_res.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Customer not found in this organization",
            )
    else:
        # Caller is customer: strictly bind own customer_id
        if not current_user.customer_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Caller has no linked customer profile",
            )
        target_customer_id = current_user.customer_id

    explicit_agent_id: Optional[uuid.UUID] = None
    if is_staff and payload.assigned_agent_id is not None:
        try:
            await _validate_target_agent(
                db,
                org_id=current_user.org_id,
                agent_id=payload.assigned_agent_id,
            )
        except AssignmentNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except AssignmentBadRequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        explicit_agent_id = payload.assigned_agent_id

    ticket = Ticket(
        org_id=current_user.org_id,
        customer_id=target_customer_id,
        assigned_agent_id=explicit_agent_id,
        title=payload.title.strip(),
        description=payload.description.strip(),
        category=payload.category.strip(),
        priority=payload.priority.lower(),
        product_name=payload.product_name,
        channel=payload.channel.lower() if payload.channel else "web",   # <-- Add this!
        status="open",
    )
    db.add(ticket)
    await db.flush()

    if explicit_agent_id is not None:
        record_audit_log(
            db,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            action="ticket.assigned",
            resource_type="tickets",
            resource_id=ticket.id,
            details={
                "previous_agent_id": None,
                "assigned_agent_id": str(explicit_agent_id),
            },
        )
    else:
        await auto_assign_ticket(
            db,
            ticket_id=ticket.id,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            explicit=False,
        )

    await db.commit()
    await db.refresh(ticket)
    return ticket


def _raise_assignment_http(exc: Exception) -> None:
    if isinstance(exc, AssignmentNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if isinstance(exc, AssignmentConflictError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if isinstance(exc, AssignmentBadRequestError):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    raise exc


@router.patch("/{ticket_id}/assign", response_model=TicketResponse, status_code=status.HTTP_200_OK)
async def assign_ticket(
    ticket_id: uuid.UUID,
    payload: TicketAssignRequest,
    current_user: UserContext = Depends(require_permission("ticket.write:org")),
    db: AsyncSession = Depends(get_db),
) -> Ticket:
    """Manually assign, reassign, or unassign a ticket within the caller's organization."""
    try:
        return await assign_ticket_manual(
            db,
            ticket_id=ticket_id,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            assigned_agent_id=payload.assigned_agent_id,
        )
    except Exception as exc:
        _raise_assignment_http(exc)
        raise


@router.post("/{ticket_id}/claim", response_model=TicketResponse, status_code=status.HTTP_200_OK)
async def claim_unassigned_ticket(
    ticket_id: uuid.UUID,
    current_user: UserContext = Depends(require_permission("ticket.write:org")),
    db: AsyncSession = Depends(get_db),
) -> Ticket:
    """Atomically claim an unassigned ticket from the org queue for the authenticated staff agent."""
    if current_user.customer_id is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only staff agents can claim tickets",
        )
    try:
        return await claim_ticket(
            db,
            ticket_id=ticket_id,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
        )
    except Exception as exc:
        _raise_assignment_http(exc)
        raise


@router.post("/{ticket_id}/auto-assign", response_model=TicketResponse, status_code=status.HTTP_200_OK)
async def auto_assign_ticket_route(
    ticket_id: uuid.UUID,
    payload: Optional[TicketAutoAssignRequest] = None,
    current_user: UserContext = Depends(require_permission("ticket.write:org")),
    db: AsyncSession = Depends(get_db),
) -> Ticket:
    """Assign or re-route a ticket using the organization's round-robin or least-loaded policy."""
    req = payload or TicketAutoAssignRequest()
    try:
        return await auto_assign_ticket(
            db,
            ticket_id=ticket_id,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            strategy=req.strategy,
            force=req.force,
            explicit=True,
        )
    except Exception as exc:
        _raise_assignment_http(exc)
        raise


@router.get("/{ticket_id}", response_model=TicketResponse, status_code=status.HTTP_200_OK)
async def get_ticket_details(
    ticket_id: uuid.UUID,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Ticket:
    """
    Retrieve ticket details. Enforces tenant and ownership boundaries.
    """
    stmt = select(Ticket).where(Ticket.id == ticket_id, Ticket.org_id == current_user.org_id)
    if not current_user.has_permission("ticket.read:org"):
        if current_user.customer_id is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Ticket not found",
            )
        stmt = stmt.where(Ticket.customer_id == current_user.customer_id)

    result = await db.execute(stmt)
    ticket = result.scalar_one_or_none()
    if not ticket:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ticket not found",
        )
    return ticket


@router.patch("/{ticket_id}/status", response_model=TicketResponse, status_code=status.HTTP_200_OK)
async def update_ticket_status(
    ticket_id: uuid.UUID,
    payload: TicketStatusUpdate,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Ticket:
    """
    Update ticket lifecycle status with state machine and RBAC transition validation.
    """
    target_status = payload.status.lower()
    stmt = select(Ticket).where(Ticket.id == ticket_id, Ticket.org_id == current_user.org_id)
    result = await db.execute(stmt)
    ticket = result.scalar_one_or_none()

    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    is_staff = current_user.has_permission("ticket.status:update") or current_user.has_permission("*")

    if not is_staff:
        # Customer rule from CONTRACTS.md: hide other customers' tickets with 404,
        # and allow closing own resolved tickets only (403 on other transitions).
        is_own_ticket = (
            current_user.customer_id is not None
            and ticket.customer_id == current_user.customer_id
        )
        if not is_own_ticket:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Ticket not found",
            )
        if not (ticket.status == "resolved" and target_status == "closed"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Customers can only close resolved tickets",
            )
    else:
        # Staff state machine transition check
        allowed = VALID_TRANSITIONS.get(ticket.status, set())
        if target_status not in allowed:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Invalid status transition from '{ticket.status}' to '{target_status}'",
            )

    ticket.status = target_status
    if payload.resolution:
        ticket.resolution = payload.resolution
    if target_status == "resolved" and not ticket.resolved_at:
        ticket.resolved_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(ticket)
    return ticket


# ── Public Dialogue Messages ─────────────────────────────────────────────────

@router.get(
    "/{ticket_id}/messages",
    response_model=PaginatedResponse[TicketMessageResponse],
    status_code=status.HTTP_200_OK,
)
async def list_ticket_messages(
    ticket_id: uuid.UUID,
    sort_order: str = Query("created_at_asc", description="created_at_asc | created_at_desc"),
    cursor: Optional[str] = Query(None, description="Opaque keyset pagination cursor"),
    page_size: Optional[int] = Query(None, ge=1),
    limit: Optional[int] = Query(None, ge=1),
    include_total: bool = Query(True),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedResponse[TicketMessageResponse]:
    """List public dialogue messages in a ticket with cursor-based keyset pagination."""
    await get_ticket_details(ticket_id=ticket_id, current_user=current_user, db=db)

    effective_page_size = resolve_page_size(page_size, limit=limit)
    validated_sort = validate_sort_order(sort_order, TICKET_MESSAGE_SORT_SPECS)
    sort_specs = TICKET_MESSAGE_SORT_SPECS[validated_sort]

    base_stmt = select(TicketMessage).where(
        TicketMessage.ticket_id == ticket_id,
        TicketMessage.org_id == current_user.org_id,
    )
    scope_mode, _is_staff = _resolve_ticket_read_scope(current_user)
    scope_hash = build_user_scope_hash(
        current_user,
        relevant_permissions=_TICKET_READ_PERMS,
        extra_tags=(scope_mode, f"ticket:{ticket_id}"),
    )
    return await paginate_keyset_query(
        db=db,
        base_stmt=base_stmt,
        resource="ticket_messages",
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
        item_serializer=lambda row: TicketMessageResponse.model_validate(row),
    )


@router.post("/{ticket_id}/messages", response_model=TicketMessageResponse, status_code=status.HTTP_201_CREATED)
async def add_ticket_message(
    ticket_id: uuid.UUID,
    payload: TicketMessageCreate,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TicketMessage:
    """Post a public message to a ticket conversation with strict server-derived sender_type."""
    ticket = await get_ticket_details(ticket_id=ticket_id, current_user=current_user, db=db)

    # Derive sender_type strictly from authenticated context; reject spoofing attempts
    if current_user.customer_id is not None:
        if not current_user.has_permission("ticket.write:own"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: missing required permission 'ticket.write:own'",
            )
        if payload.sender_type and payload.sender_type.strip().lower() != "customer":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Customers cannot spoof staff, AI, or system sender types",
            )
        sender_type = "customer"
    elif current_user.has_permission("ticket.write:org"):
        if payload.sender_type and payload.sender_type.strip().lower() != "support_agent":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Staff callers cannot spoof AI, system, or customer sender types",
            )
        sender_type = "support_agent"
    else:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: missing required permission 'ticket.write:org'",
        )

    message = TicketMessage(
        org_id=current_user.org_id,
        ticket_id=ticket.id,
        sender_type=sender_type,
        sender_id=current_user.id,
        body=payload.body.strip(),
    )
    db.add(message)

    # Update first response timestamp ONLY for legitimate authenticated staff replies
    if sender_type == "support_agent" and not ticket.first_response_at:
        ticket.first_response_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(message)
    return message
