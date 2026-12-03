"""
Pydantic v2 Schemas for Admin User Management (/api/v1/users).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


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
    customer_id: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime
