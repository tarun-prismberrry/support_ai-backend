"""
Customer Pydantic Schemas.
Defines payloads for customer CRM profiles, demographic attributes, and updates.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class CustomerBase(BaseModel):
    """Shared customer attributes."""

    full_name: str = Field(..., min_length=1, max_length=255, description="Customer full name")
    email: str = Field(..., min_length=3, max_length=255, description="Customer primary email address")
    phone: Optional[str] = Field(None, max_length=64, description="Contact phone number")
    age: Optional[int] = Field(None, ge=0, le=150, description="Kaggle demographic age")
    gender: Optional[str] = Field(None, max_length=32, description="Kaggle demographic gender")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Extensible JSON metadata attributes")


class CustomerCreate(CustomerBase):
    """Payload for staff creating a new customer profile."""
    pass


class CustomerUpdate(BaseModel):
    """Payload for staff updating customer details."""

    full_name: Optional[str] = Field(None, min_length=1, max_length=255)
    email: Optional[str] = Field(None, min_length=3, max_length=255)
    phone: Optional[str] = Field(None, max_length=64)
    age: Optional[int] = Field(None, ge=0, le=150)
    gender: Optional[str] = Field(None, max_length=32)
    metadata: Optional[dict[str, Any]] = None


class CustomerUpdateSelf(BaseModel):
    """Payload for customer self-service profile updates."""

    full_name: Optional[str] = Field(None, min_length=1, max_length=255)
    phone: Optional[str] = Field(None, max_length=64)
    metadata: Optional[dict[str, Any]] = None


class CustomerResponse(BaseModel):
    """Public customer profile representation."""

    id: uuid.UUID
    org_id: uuid.UUID
    user_id: Optional[uuid.UUID] = None
    full_name: str
    email: str
    phone: Optional[str] = None
    age: Optional[int] = None
    gender: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    @model_validator(mode="before")
    @classmethod
    def resolve_orm_metadata(cls, data: Any) -> Any:
        """Handles mapping of SQLAlchemy metadata_ column attribute to metadata field."""
        if hasattr(data, "metadata_"):
            return {
                "id": data.id,
                "org_id": data.org_id,
                "user_id": data.user_id,
                "full_name": data.full_name,
                "email": data.email,
                "phone": data.phone,
                "age": data.age,
                "gender": data.gender,
                "metadata": getattr(data, "metadata_", {}) or {},
                "created_at": data.created_at,
                "updated_at": data.updated_at,
            }
        return data
