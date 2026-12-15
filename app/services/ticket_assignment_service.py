"""
Ticket Assignment & Routing Service.
Implements manual assignment, atomic self-claim, eligible agent listing,
and transactionally locked round-robin / least-loaded auto-assignment.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal, Optional

from sqlalchemy import case, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.audit import record_audit_log
from app.models.tenant import OrgRoutingSettings, OrgRoutingState, Permission, RolePermission
from app.models.ticket import Ticket
from app.models.user import Customer, User

RoutingStrategy = Literal["round_robin", "least_loaded"]
ACTIVE_TICKET_STATUSES = ("open", "in_progress")
STAFF_ASSIGN_PERMS = ("ticket.write:org", "*")


class AssignmentError(Exception):
    """Base error for ticket assignment operations."""


class AssignmentNotFoundError(AssignmentError):
    """Requested ticket, user, or org resource was not found."""


class AssignmentForbiddenError(AssignmentError):
    """Caller lacks permission to assign or claim the ticket."""


class AssignmentBadRequestError(AssignmentError):
    """Target assignee or routing payload violates validation rules."""


class AssignmentConflictError(AssignmentError):
    """Concurrency or state conflict (already claimed, already assigned, or no eligible agents)."""


def _staff_permission_exists():
    return exists(
        select(RolePermission.role_id)
        .join(Permission, Permission.id == RolePermission.permission_id)
        .where(
            RolePermission.role_id == User.role_id,
            Permission.slug.in_(STAFF_ASSIGN_PERMS),
        )
    )


async def _active_ticket_counts_by_agent(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
) -> dict[uuid.UUID, int]:
    stmt = (
        select(Ticket.assigned_agent_id, func.count(Ticket.id))
        .where(
            Ticket.org_id == org_id,
            Ticket.status.in_(ACTIVE_TICKET_STATUSES),
            Ticket.assigned_agent_id.is_not(None),
        )
        .group_by(Ticket.assigned_agent_id)
    )
    rows = (await db.execute(stmt)).all()
    return {agent_id: int(cnt) for agent_id, cnt in rows if agent_id is not None}


async def list_eligible_agents(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    available_only: bool = False,
) -> list[dict[str, Any]]:
    """Return active non-customer staff with ticket.write:org (or *) and their active ticket counts."""
    stmt = (
        select(User)
        .options(selectinload(User.role))
        .outerjoin(Customer, Customer.user_id == User.id)
        .where(
            User.org_id == org_id,
            User.is_active.is_(True),
            Customer.id.is_(None),
            _staff_permission_exists(),
        )
        .order_by(User.id.asc())
    )
    if available_only:
        stmt = stmt.where(User.is_available.is_(True))

    agents = list((await db.execute(stmt)).scalars().all())
    counts = await _active_ticket_counts_by_agent(db, org_id=org_id)
    return [
        {
            "id": agent.id,
            "org_id": agent.org_id,
            "full_name": agent.full_name,
            "email": agent.email,
            "role_name": agent.role.name if agent.role else "",
            "is_active": agent.is_active,
            "is_available": agent.is_available,
            "max_active_tickets": agent.max_active_tickets,
            "active_ticket_count": counts.get(agent.id, 0),
        }
        for agent in agents
    ]


async def get_or_create_routing_settings(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
) -> OrgRoutingSettings:
    """Fetch per-org routing settings row, lazily inserting defaults on first access."""
    await db.execute(
        pg_insert(OrgRoutingSettings)
        .values(org_id=org_id)
        .on_conflict_do_nothing(index_elements=["org_id"])
    )
    stmt = select(OrgRoutingSettings).where(OrgRoutingSettings.org_id == org_id)
    return (await db.execute(stmt)).scalar_one()


async def update_routing_settings(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    auto_assign_enabled: Optional[bool] = None,
    strategy: Optional[RoutingStrategy] = None,
    assign_on_escalation_only: Optional[bool] = None,
) -> OrgRoutingSettings:
    """Update per-organization routing configuration and record an audit log entry."""
    settings_row = await get_or_create_routing_settings(db, org_id=org_id)
    changes: dict[str, Any] = {}
    if auto_assign_enabled is not None and auto_assign_enabled != settings_row.auto_assign_enabled:
        changes["auto_assign_enabled"] = {
            "from": settings_row.auto_assign_enabled,
            "to": auto_assign_enabled,
        }
        settings_row.auto_assign_enabled = auto_assign_enabled
    if strategy is not None and strategy != settings_row.strategy:
        changes["strategy"] = {"from": settings_row.strategy, "to": strategy}
        settings_row.strategy = strategy
    if (
        assign_on_escalation_only is not None
        and assign_on_escalation_only != settings_row.assign_on_escalation_only
    ):
        changes["assign_on_escalation_only"] = {
            "from": settings_row.assign_on_escalation_only,
            "to": assign_on_escalation_only,
        }
        settings_row.assign_on_escalation_only = assign_on_escalation_only

    if changes:
        record_audit_log(
            db,
            org_id=org_id,
            actor_id=actor_id,
            action="org.routing_settings.update",
            resource_type="org_routing_settings",
            resource_id=org_id,
            details=changes,
        )

    await db.commit()
    await db.refresh(settings_row)
    return settings_row


async def update_my_availability(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    is_available: Optional[bool] = None,
    max_active_tickets: Optional[int] = None,
    update_max_active: bool = False,
) -> User:
    """Update a staff user's availability and active-ticket capacity limit."""
    stmt = (
        select(User)
        .options(selectinload(User.role), selectinload(User.customer))
        .where(User.id == user_id, User.org_id == org_id)
    )
    user = (await db.execute(stmt)).scalar_one_or_none()
    if not user:
        raise AssignmentNotFoundError("User not found in this organization")
    if user.customer is not None:
        raise AssignmentForbiddenError("Only staff users can manage agent availability")

    changes: dict[str, Any] = {}
    if is_available is not None and is_available != user.is_available:
        changes["is_available"] = {"from": user.is_available, "to": is_available}
        user.is_available = is_available
    if update_max_active and max_active_tickets != user.max_active_tickets:
        changes["max_active_tickets"] = {
            "from": user.max_active_tickets,
            "to": max_active_tickets,
        }
        user.max_active_tickets = max_active_tickets

    if changes:
        record_audit_log(
            db,
            org_id=org_id,
            actor_id=user_id,
            action="user.availability.update",
            resource_type="users",
            resource_id=user.id,
            details=changes,
        )

    await db.commit()
    await db.refresh(user)
    return user


async def pick_next_agent_id(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    strategy: RoutingStrategy = "round_robin",
) -> Optional[uuid.UUID]:
    """
    Pick the next eligible available agent under capacity in `org_id`.
    Locks `org_routing_state` via `SELECT ... FOR UPDATE` for concurrency-safe round-robin.
    """
    agents = await list_eligible_agents(db, org_id=org_id, available_only=True)
    candidates = [
        a
        for a in agents
        if a["max_active_tickets"] is None or a["active_ticket_count"] < a["max_active_tickets"]
    ]
    if not candidates:
        return None

    if strategy == "least_loaded":
        chosen = min(candidates, key=lambda a: (a["active_ticket_count"], str(a["id"])))
        return chosen["id"]

    await db.execute(
        pg_insert(OrgRoutingState)
        .values(org_id=org_id)
        .on_conflict_do_nothing(index_elements=["org_id"])
    )
    state_stmt = (
        select(OrgRoutingState)
        .where(OrgRoutingState.org_id == org_id)
        .with_for_update()
    )
    state = (await db.execute(state_stmt)).scalar_one()

    ordered_ids = [c["id"] for c in candidates]
    last_id = state.last_assigned_agent_id
    if last_id is None:
        chosen_id = ordered_ids[0]
    elif last_id in ordered_ids:
        chosen_id = ordered_ids[(ordered_ids.index(last_id) + 1) % len(ordered_ids)]
    else:
        chosen_id = next((uid for uid in ordered_ids if str(uid) > str(last_id)), ordered_ids[0])

    state.last_assigned_agent_id = chosen_id
    await db.flush()
    return chosen_id


async def _validate_target_agent(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
) -> User:
    stmt = (
        select(User)
        .options(selectinload(User.customer), selectinload(User.role))
        .where(User.id == agent_id, User.org_id == org_id)
    )
    target = (await db.execute(stmt)).scalar_one_or_none()
    if not target:
        raise AssignmentNotFoundError("Target agent not found in this organization")
    if not target.is_active:
        raise AssignmentBadRequestError("Target agent account is inactive")
    if target.customer is not None:
        raise AssignmentBadRequestError("Customers cannot be assigned to tickets")

    has_perm = (
        await db.execute(
            select(
                exists(
                    select(RolePermission.role_id)
                    .join(Permission, Permission.id == RolePermission.permission_id)
                    .where(
                        RolePermission.role_id == target.role_id,
                        Permission.slug.in_(STAFF_ASSIGN_PERMS),
                    )
                )
            )
        )
    ).scalar()
    if not has_perm:
        raise AssignmentBadRequestError("Target user does not hold staff ticket permissions")
    return target


async def assign_ticket_manual(
    db: AsyncSession,
    *,
    ticket_id: uuid.UUID,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    assigned_agent_id: Optional[uuid.UUID],
) -> Ticket:
    """Manually assign, reassign, or unassign a ticket within the caller's organization."""
    stmt = (
        select(Ticket)
        .where(Ticket.id == ticket_id, Ticket.org_id == org_id)
        .with_for_update()
    )
    ticket = (await db.execute(stmt)).scalar_one_or_none()
    if not ticket:
        raise AssignmentNotFoundError("Ticket not found")

    if assigned_agent_id is not None:
        await _validate_target_agent(db, org_id=org_id, agent_id=assigned_agent_id)

    previous_agent_id = ticket.assigned_agent_id
    ticket.assigned_agent_id = assigned_agent_id
    action = "ticket.assigned" if assigned_agent_id is not None else "ticket.unassigned"
    record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
        action=action,
        resource_type="tickets",
        resource_id=ticket.id,
        details={
            "previous_agent_id": str(previous_agent_id) if previous_agent_id else None,
            "assigned_agent_id": str(assigned_agent_id) if assigned_agent_id else None,
        },
    )
    await db.commit()
    await db.refresh(ticket)
    return ticket


async def claim_ticket(
    db: AsyncSession,
    *,
    ticket_id: uuid.UUID,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> Ticket:
    """Atomically self-claim an unassigned ticket (`assigned_agent_id IS NULL`)."""
    exists_stmt = select(Ticket.id).where(Ticket.id == ticket_id, Ticket.org_id == org_id)
    if not (await db.execute(exists_stmt)).scalar_one_or_none():
        raise AssignmentNotFoundError("Ticket not found")

    claim_stmt = (
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.org_id == org_id,
            Ticket.assigned_agent_id.is_(None),
        )
        .values(
            assigned_agent_id=actor_id,
            status=case((Ticket.status == "open", "in_progress"), else_=Ticket.status),
        )
        .returning(Ticket.id)
    )
    claimed_id = (await db.execute(claim_stmt)).scalar_one_or_none()
    if claimed_id is None:
        raise AssignmentConflictError("Ticket has already been claimed by another agent")

    record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
        action="ticket.claimed",
        resource_type="tickets",
        resource_id=ticket_id,
        details={"assigned_agent_id": str(actor_id)},
    )
    await db.commit()

    refreshed = (
        await db.execute(
            select(Ticket)
            .where(Ticket.id == ticket_id, Ticket.org_id == org_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return refreshed


async def auto_assign_ticket(
    db: AsyncSession,
    *,
    ticket_id: uuid.UUID,
    org_id: uuid.UUID,
    actor_id: Optional[uuid.UUID],
    strategy: Optional[RoutingStrategy] = None,
    force: bool = False,
    explicit: bool = False,
) -> Ticket:
    """
    Auto-assign a ticket using org routing policy (`round_robin` or `least_loaded`).
    When `explicit=False` (creation hook), respects `auto_assign_enabled`,
    `assign_on_escalation_only`, and quietly returns unassigned if no agents are eligible.
    """
    ticket_stmt = (
        select(Ticket)
        .where(Ticket.id == ticket_id, Ticket.org_id == org_id)
        .with_for_update()
    )
    ticket = (await db.execute(ticket_stmt)).scalar_one_or_none()
    if not ticket:
        raise AssignmentNotFoundError("Ticket not found")

    settings_row = await get_or_create_routing_settings(db, org_id=org_id)

    if not explicit:
        if (
            not settings_row.auto_assign_enabled
            or settings_row.assign_on_escalation_only
            or ticket.assigned_agent_id is not None
        ):
            return ticket
    elif ticket.assigned_agent_id is not None and not force:
        raise AssignmentConflictError("Ticket is already assigned; pass force=true to reassign")

    effective_strategy: RoutingStrategy = strategy or settings_row.strategy  # type: ignore[assignment]
    chosen_id = await pick_next_agent_id(db, org_id=org_id, strategy=effective_strategy)
    if chosen_id is None:
        if explicit:
            raise AssignmentConflictError("No eligible available agents in this organization")
        return ticket

    previous_agent_id = ticket.assigned_agent_id
    ticket.assigned_agent_id = chosen_id
    record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
        action="ticket.auto_assigned",
        resource_type="tickets",
        resource_id=ticket.id,
        details={
            "strategy": effective_strategy,
            "previous_agent_id": str(previous_agent_id) if previous_agent_id else None,
            "assigned_agent_id": str(chosen_id),
        },
    )
    if explicit:
        await db.commit()
        await db.refresh(ticket)
    return ticket
