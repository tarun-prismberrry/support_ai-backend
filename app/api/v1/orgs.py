"""
Organization Routing Settings API Routes (/api/v1/orgs/routing-settings).
Controls per-organization ticket auto-assignment strategy and escalation rules.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import UserContext, get_current_user, require_permission
from app.models.tenant import OrgDomainConfig, OrgRoutingSettings
from app.schemas.user import (
    OrgDomainConfigResponse,
    OrgDomainConfigUpdate,
    OrgRoutingSettingsResponse,
    OrgRoutingSettingsUpdate,
)
from app.services.domain_config_service import (
    get_or_default_domain_config_response,
    update_domain_config,
)
from app.services.ticket_assignment_service import (
    get_or_create_routing_settings,
    update_routing_settings,
)

router = APIRouter(prefix="/orgs", tags=["Organizations"])


@router.get(
    "/routing-settings",
    response_model=OrgRoutingSettingsResponse,
    status_code=status.HTTP_200_OK,
)
async def get_routing_settings(
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OrgRoutingSettings:
    """Retrieve the caller organization's ticket auto-assignment configuration."""
    if not (
        current_user.has_permission("org.settings:write")
        or current_user.has_permission("ticket.read:org")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: staff ticket or org settings access required",
        )
    settings_row = await get_or_create_routing_settings(db, org_id=current_user.org_id)
    await db.commit()
    return settings_row


@router.put(
    "/routing-settings",
    response_model=OrgRoutingSettingsResponse,
    status_code=status.HTTP_200_OK,
)
async def put_routing_settings(
    payload: OrgRoutingSettingsUpdate,
    current_user: UserContext = Depends(require_permission("org.settings:write")),
    db: AsyncSession = Depends(get_db),
) -> OrgRoutingSettings:
    """Update the caller organization's ticket auto-assignment settings."""
    return await update_routing_settings(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        auto_assign_enabled=payload.auto_assign_enabled,
        strategy=payload.strategy,
        assign_on_escalation_only=payload.assign_on_escalation_only,
    )


@router.get(
    "/domain-config",
    response_model=OrgDomainConfigResponse,
    status_code=status.HTTP_200_OK,
)
async def get_domain_config(
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OrgDomainConfigResponse:
    """Retrieve the caller organization's server-managed AI domain restriction configuration."""
    if not (
        current_user.has_permission("org.settings:write")
        or current_user.has_permission("ticket.read:org")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: staff ticket or org settings access required",
        )
    return await get_or_default_domain_config_response(db, org_id=current_user.org_id)


@router.put(
    "/domain-config",
    response_model=OrgDomainConfigResponse,
    status_code=status.HTTP_200_OK,
)
async def put_domain_config(
    payload: OrgDomainConfigUpdate,
    current_user: UserContext = Depends(require_permission("org.settings:write")),
    db: AsyncSession = Depends(get_db),
) -> OrgDomainConfig:
    """Update the caller organization's AI domain restriction config (Org Admin only)."""
    return await update_domain_config(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        payload=payload,
    )
