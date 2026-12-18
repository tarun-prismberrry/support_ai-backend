"""
Per-Organization AI Domain Restriction Configuration Service.
Manages tenant-scoped business domain scope with strict server-side trust,
per-org Redis caching (never shared across tenants), and audit logging.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_log
from app.core.redis import get_redis_client
from app.models.tenant import OrgDomainConfig
from app.schemas.user import OrgDomainConfigResponse, OrgDomainConfigUpdate

ORG_DOMAIN_CACHE_PREFIX = "cache:org_domain:"
ORG_DOMAIN_CACHE_TTL_SECONDS = 300

DEFAULT_CUSTOMER_SUPPORT_TOPICS: tuple[str, ...] = (
    "customer support",
    "account access and authentication",
    "ticket management and issue tracking",
    "billing, invoices, subscriptions, and refunds",
    "supported products, services, and integrations",
    "product troubleshooting and configuration",
)

DEFAULT_PERMITTED_OPERATIONS: tuple[str, ...] = (
    "ticket_lookup",
    "ticket_creation",
    "ticket_status_update",
    "internal_note_summary",
    "customer_reply_drafting",
    "invoice_lookup",
    "refund_inquiry",
    "refund_execution",
    "kb_search",
)


def build_conservative_default_payload(org_id: uuid.UUID) -> dict[str, Any]:
    """Return a conservative customer-support default domain configuration for any tenant."""
    return {
        "org_id": str(org_id),
        "organization_description": (
            "Multi-tenant customer support, billing, and authorized product assistance."
        ),
        "business_domain": "customer_support",
        "supported_products": [],
        "supported_services": [],
        "allowed_support_topics": list(DEFAULT_CUSTOMER_SUPPORT_TOPICS),
        "supported_integrations": [],
        "permitted_operations": list(DEFAULT_PERMITTED_OPERATIONS),
        "customer_refusal_message": None,
        "staff_refusal_message": None,
    }


def serialize_domain_config_row(row: OrgDomainConfig) -> dict[str, Any]:
    """Serialize an OrgDomainConfig ORM row into the trusted context payload dict."""
    return {
        "org_id": str(row.org_id),
        "organization_description": row.organization_description,
        "business_domain": row.business_domain,
        "supported_products": list(row.supported_products or ()),
        "supported_services": list(row.supported_services or ()),
        "allowed_support_topics": list(
            row.allowed_support_topics or DEFAULT_CUSTOMER_SUPPORT_TOPICS
        ),
        "supported_integrations": list(row.supported_integrations or ()),
        "permitted_operations": list(row.permitted_operations or DEFAULT_PERMITTED_OPERATIONS),
        "customer_refusal_message": row.customer_refusal_message,
        "staff_refusal_message": row.staff_refusal_message,
    }


async def get_or_default_domain_config_response(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
) -> OrgDomainConfigResponse:
    """Fetch stored OrgDomainConfig or return a non-persisted conservative default."""
    stmt = select(OrgDomainConfig).where(OrgDomainConfig.org_id == org_id)
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is not None:
        return OrgDomainConfigResponse.model_validate(row)
    now = datetime.now(timezone.utc)
    default_payload = build_conservative_default_payload(org_id)
    return OrgDomainConfigResponse(
        org_id=org_id,
        organization_description=default_payload["organization_description"],
        business_domain=default_payload["business_domain"],
        supported_products=default_payload["supported_products"],
        supported_services=default_payload["supported_services"],
        allowed_support_topics=default_payload["allowed_support_topics"],
        supported_integrations=default_payload["supported_integrations"],
        permitted_operations=default_payload["permitted_operations"],
        customer_refusal_message=default_payload["customer_refusal_message"],
        staff_refusal_message=default_payload["staff_refusal_message"],
        created_at=now,
        updated_at=now,
    )


async def get_effective_domain_config_payload(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
) -> dict[str, Any]:
    """Resolve tenant-scoped domain configuration with strict org_id cache isolation."""
    cache_key = f"{ORG_DOMAIN_CACHE_PREFIX}{org_id}"
    try:
        redis_client = get_redis_client()
        cached = await redis_client.get(cache_key)
        if cached:
            parsed = json.loads(cached.decode("utf-8") if isinstance(cached, bytes) else cached)
            if isinstance(parsed, dict) and str(parsed.get("org_id")) == str(org_id):
                return parsed
    except Exception:
        pass

    payload = build_conservative_default_payload(org_id)
    try:
        stmt = select(OrgDomainConfig).where(OrgDomainConfig.org_id == org_id)
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row is not None:
            payload = serialize_domain_config_row(row)
    except Exception:
        return payload

    try:
        redis_client = get_redis_client()
        await redis_client.set(cache_key, json.dumps(payload), ex=ORG_DOMAIN_CACHE_TTL_SECONDS)
    except Exception:
        pass

    return payload


async def update_domain_config(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    payload: OrgDomainConfigUpdate,
) -> OrgDomainConfig:
    """Upsert per-organization domain configuration (Org Admin only) and invalidate tenant cache."""
    defaults = build_conservative_default_payload(org_id)
    await db.execute(
        pg_insert(OrgDomainConfig)
        .values(
            org_id=org_id,
            organization_description=defaults["organization_description"],
            business_domain=defaults["business_domain"],
            supported_products=defaults["supported_products"],
            supported_services=defaults["supported_services"],
            allowed_support_topics=defaults["allowed_support_topics"],
            supported_integrations=defaults["supported_integrations"],
            permitted_operations=defaults["permitted_operations"],
        )
        .on_conflict_do_nothing(index_elements=["org_id"])
    )
    stmt = select(OrgDomainConfig).where(OrgDomainConfig.org_id == org_id)
    row = (await db.execute(stmt)).scalar_one()

    changes: dict[str, Any] = {}
    updatable_fields = (
        "organization_description",
        "business_domain",
        "supported_products",
        "supported_services",
        "allowed_support_topics",
        "supported_integrations",
        "permitted_operations",
        "customer_refusal_message",
        "staff_refusal_message",
    )
    for field in updatable_fields:
        new_value: Optional[Any] = getattr(payload, field)
        if new_value is None and field not in payload.model_fields_set:
            continue
        cleaned = new_value.strip() if isinstance(new_value, str) else new_value
        if cleaned != getattr(row, field):
            changes[field] = {"from": getattr(row, field), "to": cleaned}
            setattr(row, field, cleaned)

    if changes:
        record_audit_log(
            db,
            org_id=org_id,
            actor_id=actor_id,
            action="org.domain_config.update",
            resource_type="org_domain_configs",
            resource_id=org_id,
            details=changes,
        )

    await db.commit()
    await db.refresh(row)

    try:
        redis_client = get_redis_client()
        await redis_client.delete(f"{ORG_DOMAIN_CACHE_PREFIX}{org_id}")
    except Exception:
        pass

    return row
