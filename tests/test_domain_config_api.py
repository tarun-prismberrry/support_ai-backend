"""Integration tests for Multi-Tenant OrgDomainConfig API, RBAC, RLS, and Chat Gateway propagation."""

from __future__ import annotations

import json
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select

from app.core.database import async_session_factory, set_db_tenant_context
from app.core.redis import get_redis_client
from app.models.tenant import OrgDomainConfig
from app.services.chat_service import CHAT_JOBS_STREAM
from app.services.domain_config_service import ORG_DOMAIN_CACHE_PREFIX
from tests.conftest import ORG_A_ID, ORG_B_ID


async def _snapshot_domain_configs() -> dict[uuid.UUID, dict[str, object]]:
    snapshot: dict[uuid.UUID, dict[str, object]] = {}
    for org_id in (ORG_A_ID, ORG_B_ID):
        async with async_session_factory() as session:
            await set_db_tenant_context(session, org_id)
            row = (
                await session.execute(
                    select(OrgDomainConfig).where(OrgDomainConfig.org_id == org_id)
                )
            ).scalar_one_or_none()
            if row is not None:
                snapshot[org_id] = {
                    "organization_description": row.organization_description,
                    "business_domain": row.business_domain,
                    "supported_products": list(row.supported_products or ()),
                    "supported_services": list(row.supported_services or ()),
                    "allowed_support_topics": list(row.allowed_support_topics or ()),
                    "supported_integrations": list(row.supported_integrations or ()),
                    "permitted_operations": list(row.permitted_operations or ()),
                    "customer_refusal_message": row.customer_refusal_message,
                    "staff_refusal_message": row.staff_refusal_message,
                }
    return snapshot


async def _restore_domain_configs(snapshot: dict[uuid.UUID, dict[str, object]]) -> None:
    for org_id in (ORG_A_ID, ORG_B_ID):
        async with async_session_factory() as session:
            await set_db_tenant_context(session, org_id)
            await session.execute(delete(OrgDomainConfig).where(OrgDomainConfig.org_id == org_id))
            if org_id in snapshot:
                session.add(OrgDomainConfig(org_id=org_id, **snapshot[org_id]))
            await session.commit()

    redis_client = get_redis_client()
    for org_id in (ORG_A_ID, ORG_B_ID):
        await redis_client.delete(f"{ORG_DOMAIN_CACHE_PREFIX}{org_id}")


@pytest.mark.asyncio
async def test_org_domain_config_rbac_and_tenant_isolation(
    client: AsyncClient,
    charlie_headers: dict[str, str],
    bob_headers: dict[str, str],
    alice_headers: dict[str, str],
    dave_headers: dict[str, str],
) -> None:
    """Only Org Admins can update their own org's domain config; Org A/B remain strictly isolated."""
    original_snapshot = await _snapshot_domain_configs()
    redis_client = get_redis_client()
    try:
        # Customer cannot read or update org domain config
        assert (await client.get("/api/v1/orgs/domain-config", headers=charlie_headers)).status_code == 403
        assert (
            await client.put(
                "/api/v1/orgs/domain-config",
                headers=charlie_headers,
                json={"business_domain": "hijacked_domain"},
            )
        ).status_code == 403

        # Support agent can read staff config, cannot mutate org settings
        bob_read = await client.get("/api/v1/orgs/domain-config", headers=bob_headers)
        assert bob_read.status_code == 200
        assert (
            await client.put(
                "/api/v1/orgs/domain-config",
                headers=bob_headers,
                json={"business_domain": "hijacked_domain"},
            )
        ).status_code == 403

        # Alice updates Org A to ISP domain
        alice_put = await client.put(
            "/api/v1/orgs/domain-config",
            headers=alice_headers,
            json={
                "organization_description": "Enterprise Fiber Internet & Managed Connectivity",
                "business_domain": "isp_telecommunications",
                "supported_products": ["Fiber Broadband", "Wi-Fi 6 Router"],
                "supported_services": ["Broadband Troubleshooting"],
                "allowed_support_topics": ["connectivity", "router", "billing", "tickets"],
                "supported_integrations": [],
                "customer_refusal_message": "I can assist only with Fiber Broadband, router, billing, and tickets.",
            },
        )
        assert alice_put.status_code == 200
        assert alice_put.json()["org_id"] == str(ORG_A_ID)
        assert alice_put.json()["business_domain"] == "isp_telecommunications"

        # Dave (Org B Admin) updates Org B independently to SaaS/Cloud
        dave_put = await client.put(
            "/api/v1/orgs/domain-config",
            headers=dave_headers,
            json={
                "organization_description": "Cloud SaaS Infrastructure & API Platform",
                "business_domain": "cloud_saas_platform",
                "supported_products": ["API Gateway Pro", "Database Cluster"],
                "supported_integrations": ["REST API", "JWT SSO"],
            },
        )
        assert dave_put.status_code == 200
        assert dave_put.json()["org_id"] == str(ORG_B_ID)
        assert dave_put.json()["business_domain"] == "cloud_saas_platform"

        # Verify Org A remains ISP (uncontaminated by Org B)
        alice_get = await client.get("/api/v1/orgs/domain-config", headers=alice_headers)
        assert alice_get.status_code == 200
        assert alice_get.json()["business_domain"] == "isp_telecommunications"

        # Verify Charlie's chat enqueue carries ONLY Org A's trusted domain_config into Redis stream
        await redis_client.delete(CHAT_JOBS_STREAM)
        chat_resp = await client.post(
            "/api/v1/chat",
            headers=charlie_headers,
            json={"message": "What is the capital of India?"},
        )
        assert chat_resp.status_code == 202
        entries = await redis_client.xrange(CHAT_JOBS_STREAM, count=5)
        assert len(entries) == 1
        _entry_id, fields = entries[0]
        raw_payload = fields[b"payload"] if b"payload" in fields else fields["payload"]
        payload = json.loads(raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else raw_payload)
        assert uuid.UUID(payload["context"]["domain_config"]["org_id"]) == ORG_A_ID
        assert payload["context"]["domain_config"]["business_domain"] == "isp_telecommunications"
        await redis_client.delete(CHAT_JOBS_STREAM)
    finally:
        await _restore_domain_configs(original_snapshot)
