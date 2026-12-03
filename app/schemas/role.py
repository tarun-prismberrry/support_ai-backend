"""
Role and Permission Pydantic Schemas.
Defines payloads for dynamic RBAC creation, mutation, and serialization.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class PermissionResponse(BaseModel):
    """Canonical permission item representation."""

    id: uuid.UUID
    slug: str
    name: str
    category: str
    description: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class RoleCreate(BaseModel):
    """Payload for creating a custom tenant role."""

    name: str = Field(..., min_length=2, max_length=64, description="Role name unique within organization")
    description: Optional[str] = Field(None, max_length=500, description="Optional role description")
    permission_slugs: list[str] = Field(
        default_factory=list,
        description="List of canonical permission slugs to assign to this role",
    )


class RoleUpdate(BaseModel):
    """Payload for updating an existing custom tenant role."""

    name: Optional[str] = Field(None, min_length=2, max_length=64, description="Updated role name")
    description: Optional[str] = Field(None, max_length=500, description="Updated role description")
    permission_slugs: Optional[list[str]] = Field(
        None,
        description="Full replacement list of canonical permission slugs (omitted = unchanged)",
    )


class RoleResponse(BaseModel):
    """Representation of an RBAC role with resolved permission slugs."""

    id: uuid.UUID
    org_id: uuid.UUID
    name: str
    description: Optional[str] = None
    is_system: bool
    permissions: list[str] = Field(..., description="List of assigned canonical permission slugs")
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
