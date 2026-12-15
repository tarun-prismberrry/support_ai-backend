"""
FastAPI Dependencies for Authentication, Tenant Context Injection, and Dynamic RBAC.
"""

from __future__ import annotations

import json
import uuid
from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.database import get_db, set_db_tenant_context
from app.core.redis import get_redis_client
from app.core.security import decode_access_token
from app.models.tenant import Role
from app.models.user import Customer, User

settings = get_settings()


class UserContext(BaseModel):
    """
    Authenticated User Context representing the resolved identity of the caller.
    Matches the GET /auth/me team contract.
    """
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID
    email: str
    full_name: str
    org_id: uuid.UUID
    customer_id: Optional[uuid.UUID] = None
    role: str
    permissions: list[str]
    authorized_kb_tiers: list[str]

    def has_permission(self, permission: str) -> bool:
        """Verify if caller possesses specific permission or administrative wildcard."""
        if "*" in self.permissions:
            return True
        return permission in self.permissions


def resolve_kb_tiers(permissions: list[str]) -> list[str]:
    """Calculate authorized KB access tiers based on role permissions."""
    if "*" in permissions:
        return ["public", "internal_staff", "admin_only"]
    tiers: list[str] = []
    if "kb.read:public" in permissions:
        tiers.append("public")
    if "kb.read:internal_staff" in permissions:
        tiers.append("internal_staff")
    if "kb.read:admin_only" in permissions:
        tiers.append("admin_only")
    return tiers


# Bearer token extractor for OpenAPI Swagger and microservice requests
security_scheme = HTTPBearer(auto_error=False)


def _extract_user_uuid_from_credentials(
    credentials: Optional[HTTPAuthorizationCredentials],
) -> uuid.UUID:
    """Decode Bearer JWT and return validated user UUID."""
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token is missing",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = decode_access_token(credentials.credentials)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired token: {str(exc)}",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    raw_user_id = payload.get("user_id") or payload.get("sub")
    if not raw_user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing user identity claim",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        return uuid.UUID(str(raw_user_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token contains malformed user identifier",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


async def resolve_live_user_by_id(
    db: AsyncSession,
    *,
    user_uuid: uuid.UUID,
    expected_org_id: Optional[uuid.UUID] = None,
) -> UserContext:
    """
    Resolve active User, Role permissions, and Customer profile directly from PostgreSQL
    (bypassing Redis cache) and bind transaction-scoped RLS tenant context.
    """
    user_stmt = select(User).where(User.id == user_uuid)
    user = (await db.execute(user_stmt)).scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account not found",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if expected_org_id is not None and user.org_id != expected_org_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Actor does not belong to target organization",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is disabled",
            headers={"WWW-Authenticate": "Bearer"},
        )

    await set_db_tenant_context(db, user.org_id)

    role_stmt = (
        select(Role)
        .options(selectinload(Role.permissions))
        .where(Role.id == user.role_id)
    )
    role = (await db.execute(role_stmt)).scalar_one_or_none()

    if not role:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User has no role assigned",
        )

    customer_stmt = select(Customer.id).where(Customer.user_id == user.id)
    customer_id = (await db.execute(customer_stmt)).scalar_one_or_none()

    permissions: list[str] = (
        [p.slug for p in role.permissions] if role.permissions else []
    )

    return UserContext(
        id=user.id,
        user_id=user.id,
        email=user.email,
        full_name=user.full_name,
        org_id=user.org_id,
        customer_id=customer_id,
        role=role.name,
        permissions=permissions,
        authorized_kb_tiers=resolve_kb_tiers(permissions),
    )


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    db: AsyncSession = Depends(get_db),
) -> UserContext:
    """
    Extract and decode Lean JWT access token, check Redis session cache,
    fall back to DB on cache miss, set PostgreSQL RLS context, and return UserContext.
    """
    user_uuid = _extract_user_uuid_from_credentials(credentials)

    # 1. Cache-Aside Check in Redis (<0.5ms fast path)
    redis_key = f"cache:user:{user_uuid}"
    try:
        redis_client = get_redis_client()
        cached_data = await redis_client.get(redis_key)
        if cached_data:
            user_data = json.loads(
                cached_data.decode("utf-8") if isinstance(cached_data, bytes) else cached_data
            )
            user_context = UserContext.model_validate(user_data)
            await set_db_tenant_context(db, user_context.org_id)
            return user_context
    except Exception:
        pass

    # 2. Cache Miss: resolve live from PostgreSQL
    user_context = await resolve_live_user_by_id(db, user_uuid=user_uuid)

    # 3. Populate Redis Cache with TTL (Look-Aside write)
    try:
        redis_client = get_redis_client()
        await redis_client.set(
            redis_key,
            user_context.model_dump_json(),
            ex=settings.USER_CACHE_TTL_SECONDS,
        )
    except Exception:
        pass

    return user_context


async def get_current_user_live(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    db: AsyncSession = Depends(get_db),
) -> UserContext:
    """
    Always verify user active status and RBAC permissions directly against PostgreSQL,
    bypassing Redis cache. Required for high-risk financial mutations and HITL approvals.
    """
    user_uuid = _extract_user_uuid_from_credentials(credentials)
    return await resolve_live_user_by_id(db, user_uuid=user_uuid)


async def invalidate_user_cache(user_id: uuid.UUID | str) -> None:
    """
    Invalidates cached UserContext in Redis.
    Must be called whenever user role, permissions, or active status change.
    """
    try:
        redis_client = get_redis_client()
        await redis_client.delete(f"cache:user:{user_id}")
    except Exception:
        pass


def require_permission(required_permission: str):
    """
    Dependency factory that verifies caller possesses the required permission.
    Supports administrative wildcard ('*').
    """
    async def permission_checker(
        current_user: UserContext = Depends(get_current_user),
    ) -> UserContext:
        if not current_user.has_permission(required_permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: missing required permission '{required_permission}'",
            )
        return current_user

    return permission_checker


def require_any_permission(*required_permissions: str):
    """
    Dependency factory that verifies caller holds at least one of the listed permissions
    (or administrative wildcard '*').
    """
    async def any_permission_checker(
        current_user: UserContext = Depends(get_current_user),
    ) -> UserContext:
        if any(current_user.has_permission(perm) for perm in required_permissions):
            return current_user
        joined = "' or '".join(required_permissions)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permission denied: missing required permission '{joined}'",
        )

    return any_permission_checker


def require_permission_live(required_permission: str):
    """
    Live-DB dependency factory bypassing Redis cache for financial/HITL endpoints.
    Ensures revoked permissions or deactivated users are blocked immediately.
    """
    async def live_permission_checker(
        current_user: UserContext = Depends(get_current_user_live),
    ) -> UserContext:
        if not current_user.has_permission(required_permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: missing required permission '{required_permission}'",
            )
        return current_user

    return live_permission_checker
