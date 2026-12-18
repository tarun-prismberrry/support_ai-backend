"""
Pydantic v2 Schemas for Admin User Management (/api/v1/users).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class UserCreate(BaseModel):
    """Payload for an administrator to provision a user within their organization."""

    email: str = Field(..., min_length=3, max_length=255)
    full_name: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=8, max_length=255)
    role_id: uuid.UUID
    is_active: bool = True
    customer_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Optional existing customer profile UUID in the same org to link 1:1",
    )


class UserUpdate(BaseModel):
    """Payload for updating a user's profile, role assignment, or active status."""

    full_name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    role_id: Optional[uuid.UUID] = None
    is_active: Optional[bool] = None


class UserResponse(BaseModel):
    """Public user representation (never exposes hashed_password)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    org_id: uuid.UUID
    role_id: uuid.UUID
    role_name: str
    email: str
    full_name: str
    is_active: bool
    is_available: bool = True
    max_active_tickets: Optional[int] = None
    customer_id: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime


class AgentSummaryResponse(BaseModel):
    """Eligible staff agent summary with live active workload for assignment UI."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    org_id: uuid.UUID
    full_name: str
    email: str
    role_name: str
    is_active: bool
    is_available: bool
    max_active_tickets: Optional[int] = None
    active_ticket_count: int


class AgentAvailabilityUpdate(BaseModel):
    """Payload for staff agent self-availability and max workload updates."""

    is_available: Optional[bool] = None
    max_active_tickets: Optional[int] = Field(default=None, ge=1, le=500)


class OrgRoutingSettingsResponse(BaseModel):
    """Per-organization ticket routing configuration."""

    model_config = ConfigDict(from_attributes=True)

    org_id: uuid.UUID
    auto_assign_enabled: bool
    strategy: Literal["round_robin", "least_loaded"]
    assign_on_escalation_only: bool
    created_at: datetime
    updated_at: datetime


class OrgRoutingSettingsUpdate(BaseModel):
    """Payload to update per-organization ticket routing settings."""

    auto_assign_enabled: Optional[bool] = None
    strategy: Optional[Literal["round_robin", "least_loaded"]] = None
    assign_on_escalation_only: Optional[bool] = None


def _clean_string_list(values: Optional[list[str]]) -> Optional[list[str]]:
    if values is None:
        return None
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in values:
        val = str(item).strip()
        if val and val.lower() not in seen:
            cleaned.append(val[:120])
            seen.add(val.lower())
    return cleaned[:40]


class OrgDomainConfigResponse(BaseModel):
    """Per-organization server-managed domain restriction configuration."""

    model_config = ConfigDict(from_attributes=True)

    org_id: uuid.UUID
    organization_description: str
    business_domain: str
    supported_products: list[str]
    supported_services: list[str]
    allowed_support_topics: list[str]
    supported_integrations: list[str]
    permitted_operations: list[str]
    customer_refusal_message: Optional[str] = None
    staff_refusal_message: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class OrgDomainConfigUpdate(BaseModel):
    """Admin-only payload to update per-organization AI domain restriction config."""

    organization_description: Optional[str] = Field(default=None, max_length=1500)
    business_domain: Optional[str] = Field(default=None, min_length=2, max_length=255)
    supported_products: Optional[list[str]] = Field(default=None, max_length=40)
    supported_services: Optional[list[str]] = Field(default=None, max_length=40)
    allowed_support_topics: Optional[list[str]] = Field(default=None, max_length=40)
    supported_integrations: Optional[list[str]] = Field(default=None, max_length=40)
    permitted_operations: Optional[list[str]] = Field(default=None, max_length=40)
    customer_refusal_message: Optional[str] = Field(default=None, max_length=500)
    staff_refusal_message: Optional[str] = Field(default=None, max_length=500)

    @field_validator(
        "supported_products",
        "supported_services",
        "allowed_support_topics",
        "supported_integrations",
        "permitted_operations",
    )
    @classmethod
    def _normalize_lists(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        return _clean_string_list(value)
