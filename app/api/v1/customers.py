"""
Customer Profile API Routes.
Provides customer self-service access and staff CRM operations.
Enforces multi-tenant isolation, demographic attributes, and granular RBAC.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import (
    UserContext,
    get_current_user,
    require_permission,
)
from app.models.user import Customer
from app.schemas.customer import (
    CustomerCreate,
    CustomerResponse,
    CustomerUpdate,
    CustomerUpdateSelf,
)

router = APIRouter(prefix="/customers", tags=["Customers"])


# ── Customer Self-Service Endpoints ──────────────────────────────────────────

@router.get(
    "/me",
    response_model=CustomerResponse,
    status_code=status.HTTP_200_OK,
)
async def get_my_customer_profile(
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Customer:
    """
    Retrieve the customer profile linked to the caller's authenticated user account.
    Staff accounts without a linked customer profile return 404 NOT FOUND.
    """
    if not current_user.customer_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No customer profile linked to this user account",
        )

    stmt = select(Customer).where(
        Customer.id == current_user.customer_id,
        Customer.org_id == current_user.org_id,
    )
    result = await db.execute(stmt)
    customer = result.scalar_one_or_none()

    if not customer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer profile not found in this organization",
        )

    return customer


@router.patch(
    "/me",
    response_model=CustomerResponse,
    status_code=status.HTTP_200_OK,
)
async def update_my_customer_profile(
    payload: CustomerUpdateSelf,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Customer:
    """
    Self-service endpoint allowing an end-customer to update their contact details.
    """
    if not current_user.customer_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No customer profile linked to this user account",
        )

    stmt = select(Customer).where(
        Customer.id == current_user.customer_id,
        Customer.org_id == current_user.org_id,
    )
    result = await db.execute(stmt)
    customer = result.scalar_one_or_none()

    if not customer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer profile not found in this organization",
        )

    if payload.full_name is not None:
        customer.full_name = payload.full_name.strip()
    if payload.phone is not None:
        customer.phone = payload.phone.strip() if payload.phone else None
    if payload.metadata is not None:
        # Shallow merge existing metadata with new attributes
        updated_meta = dict(customer.metadata_ or {})
        updated_meta.update(payload.metadata)
        customer.metadata_ = updated_meta

    await db.commit()
    await db.refresh(customer)
    return customer


# ── Staff CRM Operations ─────────────────────────────────────────────────────

@router.get(
    "",
    response_model=list[CustomerResponse],
    status_code=status.HTTP_200_OK,
)
async def list_or_search_customers(
    query: Optional[str] = Query(None, description="Search by name, email, or phone"),
    limit: int = Query(10, ge=1, le=50),
    offset: int = Query(0, ge=0),
    current_user: UserContext = Depends(require_permission("ticket.read:org")),
    db: AsyncSession = Depends(get_db),
) -> list[Customer]:
    """
    List or search customer profiles within the caller's organization.
    Strictly guarded by 'ticket.read:org' (staff-only).
    """
    stmt = select(Customer).where(Customer.org_id == current_user.org_id)

    if query:
        pattern = f"%{query.strip()}%"
        stmt = stmt.where(
            or_(
                Customer.full_name.ilike(pattern),
                Customer.email.ilike(pattern),
                Customer.phone.ilike(pattern),
            )
        )

    stmt = stmt.order_by(Customer.created_at.desc()).limit(limit).offset(offset)
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.post(
    "",
    response_model=CustomerResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_customer_profile(
    payload: CustomerCreate,
    current_user: UserContext = Depends(require_permission("ticket.write:org")),
    db: AsyncSession = Depends(get_db),
) -> Customer:
    """
    Staff creates a new customer profile within the organization.
    """
    new_customer = Customer(
        id=uuid.uuid4(),
        org_id=current_user.org_id,
        full_name=payload.full_name.strip(),
        email=payload.email.strip().lower(),
        phone=payload.phone.strip() if payload.phone else None,
        age=payload.age,
        gender=payload.gender,
        metadata_=payload.metadata or {},
    )
    db.add(new_customer)
    await db.commit()
    await db.refresh(new_customer)
    return new_customer


@router.get(
    "/{customer_id}",
    response_model=CustomerResponse,
    status_code=status.HTTP_200_OK,
)
async def get_customer_details(
    customer_id: uuid.UUID,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Customer:
    """
    Retrieve details for a single customer profile.
    Staff members can view any customer in their org.
    Customer callers are strictly restricted to their own customer ID.
    """
    is_staff = (
        current_user.has_permission("ticket.read:org")
        or current_user.has_permission("*")
    )

    if not is_staff and current_user.customer_id != customer_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Customers can only access their own customer profile",
        )

    stmt = select(Customer).where(
        Customer.id == customer_id,
        Customer.org_id == current_user.org_id,
    )
    result = await db.execute(stmt)
    customer = result.scalar_one_or_none()

    if not customer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer not found in this organization",
        )

    return customer


@router.patch(
    "/{customer_id}",
    response_model=CustomerResponse,
    status_code=status.HTTP_200_OK,
)
async def update_customer_profile(
    customer_id: uuid.UUID,
    payload: CustomerUpdate,
    current_user: UserContext = Depends(require_permission("ticket.write:org")),
    db: AsyncSession = Depends(get_db),
) -> Customer:
    """
    Staff updates attributes on an existing customer profile.
    """
    stmt = select(Customer).where(
        Customer.id == customer_id,
        Customer.org_id == current_user.org_id,
    )
    result = await db.execute(stmt)
    customer = result.scalar_one_or_none()

    if not customer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer not found in this organization",
        )

    if payload.full_name is not None:
        customer.full_name = payload.full_name.strip()
    if payload.email is not None:
        customer.email = payload.email.strip().lower()
    if payload.phone is not None:
        customer.phone = payload.phone.strip() if payload.phone else None
    if payload.age is not None:
        customer.age = payload.age
    if payload.gender is not None:
        customer.gender = payload.gender
    if payload.metadata is not None:
        updated_meta = dict(customer.metadata_ or {})
        updated_meta.update(payload.metadata)
        customer.metadata_ = updated_meta

    await db.commit()
    await db.refresh(customer)
    return customer
