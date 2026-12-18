"""Shared cursor-based keyset pagination schemas across all list endpoints."""

from __future__ import annotations

from typing import Any, Generic, Optional, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PaginatedResponse(BaseModel, Generic[T]):
    """Standard cursor-based keyset pagination envelope."""

    items: list[T]
    total_count: Optional[int] = Field(
        default=None,
        description=(
            "Exact count of matching authorized records when available within query timeout; "
            "null when unavailable."
        ),
    )
    page_size: int = Field(..., ge=1, description="Requested maximum number of items per page")
    returned_count: int = Field(..., ge=0, description="Actual number of items in this page")
    has_next: bool = Field(..., description="Whether a subsequent page exists")
    has_previous: bool = Field(..., description="Whether a preceding page exists")
    next_cursor: Optional[str] = Field(
        default=None,
        description="Opaque integrity-protected cursor for the next page",
    )
    previous_cursor: Optional[str] = Field(
        default=None,
        description="Opaque integrity-protected cursor for the previous page",
    )
    applied_filters: dict[str, Any] = Field(
        default_factory=dict,
        description="Normalized filters active for this result set",
    )
    sort_order: str = Field(..., description="Deterministic sort specification applied")
