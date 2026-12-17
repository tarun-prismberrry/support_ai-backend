"""
Knowledge Base & RAG Vector Search API Tests (CONTRACTS.md Section 5 & Section 8).
Verifies multi-tenant isolation, KB access-tier enforcement, pgvector cosine similarity,
and administrative article lifecycle operations.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import delete

from app.core.config import get_settings
from app.core.database import async_session_factory, set_db_tenant_context
from app.models.audit import AuditLog
from app.scripts.seed import generate_mock_vector
from app.services import rag_client
from tests.conftest import ORG_A_ID, ORG_B_ID

# Deterministic seeded KB article UUIDs from app/scripts/seed.py
ORG_A_ADMIN_DR_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "kb-orga-admin-dr")
ORG_A_REFUND_SOP_0_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "kb-orga-refund-sop-0")
ORG_A_SECURITY_0_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "kb-orga-security-0")
ORG_B_ONBOARDING_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "kb-orgb-onboarding")


@pytest.mark.asyncio
async def test_kb_list_enforces_authorized_tiers_and_tenant(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """List filtering must enforce org_id and authorized_kb_tiers per role."""
    # Charlie (End_Customer): public only
    charlie_resp = await client.get("/kb", headers=charlie_headers)
    assert charlie_resp.status_code == 200
    charlie_items = charlie_resp.json()
    assert len(charlie_items) > 0
    assert {item["access_level"] for item in charlie_items} == {"public"}
    assert all(item["org_id"] == str(ORG_A_ID) for item in charlie_items)

    # Bob (Support_Agent): public + internal_staff (no admin_only)
    bob_resp = await client.get("/kb", headers=bob_headers)
    assert bob_resp.status_code == 200
    bob_tiers = {item["access_level"] for item in bob_resp.json()}
    assert "public" in bob_tiers
    assert "internal_staff" in bob_tiers
    assert "admin_only" not in bob_tiers

    # Alice (Org_Admin): all three tiers in Org A only
    alice_resp = await client.get("/kb", headers=alice_headers)
    assert alice_resp.status_code == 200
    alice_items = alice_resp.json()
    assert {item["access_level"] for item in alice_items} == {"public", "internal_staff", "admin_only"}
    assert all(item["org_id"] == str(ORG_A_ID) for item in alice_items)


@pytest.mark.asyncio
async def test_kb_explicit_tier_filter_blocks_privilege_escalation(
    client: AsyncClient,
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """Requesting an unauthorized KB tier explicitly must return 403 FORBIDDEN."""
    resp_charlie = await client.get("/kb", params={"access_level": "internal_staff"}, headers=charlie_headers)
    assert resp_charlie.status_code == 403
    assert resp_charlie.json()["error"]["code"] == "FORBIDDEN"

    resp_bob = await client.get("/kb", params={"access_level": "admin_only"}, headers=bob_headers)
    assert resp_bob.status_code == 403
    assert resp_bob.json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.asyncio
async def test_kb_detail_tier_and_cross_tenant_isolation(
    client: AsyncClient,
    alice_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """Single article lookup masks cross-tenant rows with 404 and blocks tier escalation with 403."""
    # Charlie cannot fetch Org A admin_only article
    forbidden_resp = await client.get(f"/kb/{ORG_A_ADMIN_DR_ID}", headers=charlie_headers)
    assert forbidden_resp.status_code == 403
    assert forbidden_resp.json()["error"]["code"] == "FORBIDDEN"

    # Alice (Org A) cannot fetch Org B article (returns 404 via tenant barrier)
    cross_tenant_resp = await client.get(f"/kb/{ORG_B_ONBOARDING_ID}", headers=alice_headers)
    assert cross_tenant_resp.status_code == 404
    assert cross_tenant_resp.json()["error"]["code"] == "NOT_FOUND"

    # Charlie can fetch Org A public article
    ok_resp = await client.get(f"/kb/{ORG_A_SECURITY_0_ID}", headers=charlie_headers)
    assert ok_resp.status_code == 200
    data = ok_resp.json()
    assert data["id"] == str(ORG_A_SECURITY_0_ID)
    assert data["has_embedding"] is True


@pytest.mark.asyncio
async def test_kb_vector_search_enforces_tier_and_tenant_isolation(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
    dave_headers: dict[str, str],
) -> None:
    """Semantic pgvector search must rank matching vectors first while enforcing RBAC & RLS."""
    admin_dr_vec = generate_mock_vector(301)      # Matches ORG_A_ADMIN_DR_ID (admin_only)
    refund_sop_vec = generate_mock_vector(101)    # Matches ORG_A_REFUND_SOP_0_ID (internal_staff)
    security_faq_vec = generate_mock_vector(201)  # Matches ORG_A_SECURITY_0_ID (public)

    # 1. Alice searches with admin_only vector -> top hit is DR article with score ~1.0
    alice_res = await client.post(
        "/kb/search",
        json={"query_embedding": admin_dr_vec, "limit": 3},
        headers=alice_headers,
    )
    assert alice_res.status_code == 200
    alice_hits = alice_res.json()["results"]
    assert len(alice_hits) > 0
    assert alice_hits[0]["id"] == str(ORG_A_ADMIN_DR_ID)
    assert alice_hits[0]["similarity_score"] >= 0.99

    # 2. Bob searches with the exact same admin_only vector -> NEVER sees admin_only chunk
    bob_res = await client.post(
        "/kb/search",
        json={"query_embedding": admin_dr_vec, "limit": 5},
        headers=bob_headers,
    )
    assert bob_res.status_code == 200
    bob_hit_ids = {item["id"] for item in bob_res.json()["results"]}
    assert str(ORG_A_ADMIN_DR_ID) not in bob_hit_ids

    # 3. Charlie searches with internal_staff vector -> NEVER sees internal_staff chunks
    charlie_res = await client.post(
        "/kb/search",
        json={"query_embedding": refund_sop_vec, "limit": 5},
        headers=charlie_headers,
    )
    assert charlie_res.status_code == 200
    charlie_hits = charlie_res.json()["results"]
    assert all(item["access_level"] == "public" for item in charlie_hits)
    assert str(ORG_A_REFUND_SOP_0_ID) not in {item["id"] for item in charlie_hits}

    # 4. Dave (Org B) searches with Org A vector -> strictly gets Org B docs only
    dave_res = await client.post(
        "/kb/search",
        json={"query_embedding": security_faq_vec, "limit": 10},
        headers=dave_headers,
    )
    assert dave_res.status_code == 200
    dave_hit_ids = {item["id"] for item in dave_res.json()["results"]}
    assert str(ORG_A_SECURITY_0_ID) not in dave_hit_ids
    assert str(ORG_B_ONBOARDING_ID) in dave_hit_ids


@pytest.mark.asyncio
async def test_kb_search_keyword_fallback_and_validation(
    client: AsyncClient,
    bob_headers: dict[str, str],
) -> None:
    """Keyword-only search works without query_embedding; empty query payload fails 422."""
    keyword_resp = await client.post(
        "/kb/search",
        json={"query": "HMAC-SHA256", "limit": 5},
        headers=bob_headers,
    )
    assert keyword_resp.status_code == 200
    hits = keyword_resp.json()["results"]
    assert len(hits) == 1
    assert hits[0]["access_level"] == "internal_staff"
    assert hits[0]["similarity_score"] is None

    empty_resp = await client.post("/kb/search", json={}, headers=bob_headers)
    assert empty_resp.status_code == 422


@pytest.mark.asyncio
async def test_kb_write_rbac_and_validation(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """Only admins (role.manage / *) may mutate KB; zero embeddings fail validation."""
    payload = {
        "title": "Unauthorized KB Draft",
        "content": "Attempted unprivileged ingestion.",
        "access_level": "public",
    }
    assert (await client.post("/kb", json=payload, headers=charlie_headers)).status_code == 403
    assert (await client.post("/kb", json=payload, headers=bob_headers)).status_code == 403

    bad_vec_payload = {
        **payload,
        "embedding": [0.0] * 384,
    }
    assert (await client.post("/kb", json=bad_vec_payload, headers=alice_headers)).status_code == 422


@pytest.mark.asyncio
async def test_kb_admin_crud_and_document_cleanup_lifecycle(
    client: AsyncClient,
    alice_headers: dict[str, str],
    dave_headers: dict[str, str],
) -> None:
    """Admin can ingest multi-chunk documents, update, delete chunk, and delete whole document."""
    doc_id = uuid.uuid4()
    chunk_0_payload = {
        "document_id": str(doc_id),
        "chunk_index": 0,
        "title": "SLA Escalation Runbook",
        "content": "Chunk 0: Escalate P1 outages within 15 minutes.",
        "access_level": "internal_staff",
        "embedding": generate_mock_vector(9001),
    }
    chunk_1_payload = {
        "document_id": str(doc_id),
        "chunk_index": 1,
        "title": "SLA Escalation Runbook",
        "content": "Chunk 1: Page on-call SRE via PagerDuty.",
        "access_level": "internal_staff",
        "embedding": generate_mock_vector(9002),
    }

    r0 = await client.post("/kb", json=chunk_0_payload, headers=alice_headers)
    assert r0.status_code == 201
    c0 = r0.json()
    assert c0["document_id"] == str(doc_id)
    assert c0["has_embedding"] is True

    r1 = await client.post("/kb", json=chunk_1_payload, headers=alice_headers)
    assert r1.status_code == 201
    c1 = r1.json()

    # Cross-tenant update blocked (404)
    cross_patch = await client.patch(
        f"/kb/{c0['id']}",
        json={"title": "Tampered Title"},
        headers=dave_headers,
    )
    assert cross_patch.status_code == 404

    # Alice updates chunk 0
    patch_resp = await client.patch(
        f"/kb/{c0['id']}",
        json={"access_level": "admin_only", "content": "Chunk 0: Escalate P0/P1 within 10 minutes."},
        headers=alice_headers,
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["access_level"] == "admin_only"

    # Alice deletes chunk 0
    del_chunk = await client.delete(f"/kb/{c0['id']}", headers=alice_headers)
    assert del_chunk.status_code == 200
    assert del_chunk.json()["status"] == "deleted"

    # Alice deletes remaining document chunks cleanly by document_id
    del_doc = await client.delete(f"/kb/documents/{doc_id}", headers=alice_headers)
    assert del_doc.status_code == 200
    assert del_doc.json()["chunks_deleted"] == 1

    # Confirm chunk 1 is gone
    assert (await client.get(f"/kb/{c1['id']}", headers=alice_headers)).status_code == 404
    assert ORG_B_ID != ORG_A_ID


@pytest.mark.asyncio
async def test_kb_search_min_similarity_filtering_and_validation(
    client: AsyncClient,
    alice_headers: dict[str, str],
) -> None:
    """Optional min_similarity filters low-score vector hits and rejects keyword-only usage."""
    admin_dr_vec = generate_mock_vector(301)

    # High threshold keeps exact match
    tight_resp = await client.post(
        "/kb/search",
        json={"query_embedding": admin_dr_vec, "limit": 5, "min_similarity": 0.95},
        headers=alice_headers,
    )
    assert tight_resp.status_code == 200
    tight_hits = tight_resp.json()["results"]
    assert len(tight_hits) == 1
    assert tight_hits[0]["id"] == str(ORG_A_ADMIN_DR_ID)
    assert tight_hits[0]["similarity_score"] >= 0.95

    # Unreachable threshold returns empty results cleanly
    impossible_vec = generate_mock_vector(999999)
    empty_resp = await client.post(
        "/kb/search",
        json={"query_embedding": impossible_vec, "limit": 5, "min_similarity": 0.99},
        headers=alice_headers,
    )
    assert empty_resp.status_code == 200
    assert empty_resp.json()["results"] == []

    # min_similarity without query_embedding fails 422 validation
    invalid_resp = await client.post(
        "/kb/search",
        json={"query": "HMAC", "min_similarity": 0.5},
        headers=alice_headers,
    )
    assert invalid_resp.status_code == 422


@pytest.mark.asyncio
async def test_kb_search_sibling_window_preserves_order_and_rbac(
    client: AsyncClient,
    alice_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """
    Optional sibling_window expands prev/next chunks in document order while strictly
    enforcing authorized_kb_tiers (never leaking higher-tier adjacent chunks).
    """
    doc_id = uuid.uuid4()
    c0_vec = generate_mock_vector(7100)
    c1_vec = generate_mock_vector(7101)
    c2_vec = generate_mock_vector(7102)

    chunks = [
        {
            "document_id": str(doc_id),
            "chunk_index": 0,
            "title": "Mixed-Tier Billing SOP",
            "content": "Public Step 0: Check invoice status in portal.",
            "access_level": "public",
            "embedding": c0_vec,
        },
        {
            "document_id": str(doc_id),
            "chunk_index": 1,
            "title": "Mixed-Tier Billing SOP",
            "content": "Public Step 1: Submit dispute request.",
            "access_level": "public",
            "embedding": c1_vec,
        },
        {
            "document_id": str(doc_id),
            "chunk_index": 2,
            "title": "Mixed-Tier Billing SOP",
            "content": "Admin Step 2: Internal ledger override key.",
            "access_level": "admin_only",
            "embedding": c2_vec,
        },
    ]

    try:
        for chunk in chunks:
            res = await client.post("/kb", json=chunk, headers=alice_headers)
            assert res.status_code == 201

        # 1. Default sibling_window=0 returns only primary hit
        base_resp = await client.post(
            "/kb/search",
            json={"query_embedding": c1_vec, "limit": 1, "min_similarity": 0.95},
            headers=charlie_headers,
        )
        assert base_resp.status_code == 200
        base_hits = base_resp.json()["results"]
        assert [(h["chunk_index"], h["is_sibling"]) for h in base_hits] == [(1, False)]

        # 2. Charlie with sibling_window=1 gets public chunk 0 + chunk 1, NEVER admin_only chunk 2
        charlie_resp = await client.post(
            "/kb/search",
            json={"query_embedding": c1_vec, "limit": 1, "min_similarity": 0.95, "sibling_window": 1},
            headers=charlie_headers,
        )
        assert charlie_resp.status_code == 200
        charlie_hits = charlie_resp.json()["results"]
        assert [(h["chunk_index"], h["is_sibling"]) for h in charlie_hits] == [
            (0, True),
            (1, False),
        ]
        assert all(h["access_level"] == "public" for h in charlie_hits)

        # 3. Alice with sibling_window=1 gets full [0, 1, 2] window in reading order
        alice_resp = await client.post(
            "/kb/search",
            json={"query_embedding": c1_vec, "limit": 1, "min_similarity": 0.95, "sibling_window": 1},
            headers=alice_headers,
        )
        assert alice_resp.status_code == 200
        alice_hits = alice_resp.json()["results"]
        assert [(h["chunk_index"], h["is_sibling"]) for h in alice_hits] == [
            (0, True),
            (1, False),
            (2, True),
        ]
    finally:
        await client.delete(f"/kb/documents/{doc_id}", headers=alice_headers)


@pytest.mark.asyncio
async def test_kb_batch_ingest_atomic_rbac_and_audit(
    client: AsyncClient,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """
    Admin can atomically ingest multi-chunk documents via POST /kb/batch,
    emitting a kb.batch_create audit log while enforcing RBAC & chunk uniqueness.
    """
    doc_id = uuid.uuid4()
    valid_payload = {
        "document_id": str(doc_id),
        "chunks": [
            {
                "chunk_index": 0,
                "title": "Batch Ingest Guide",
                "content": "Chunk 0: Introduction to batch RAG ingestion.",
                "access_level": "public",
                "embedding": generate_mock_vector(8100),
            },
            {
                "chunk_index": 1,
                "title": "Batch Ingest Guide",
                "content": "Chunk 1: Vector normalization with all-MiniLM-L6-v2.",
                "access_level": "public",
                "embedding": generate_mock_vector(8101),
            },
            {
                "chunk_index": 2,
                "title": "Batch Ingest Guide",
                "content": "Chunk 2: Internal escalation playbook.",
                "access_level": "internal_staff",
                "embedding": generate_mock_vector(8102),
            },
        ],
    }

    # 1. Non-admin callers blocked (403 FORBIDDEN)
    assert (await client.post("/kb/batch", json=valid_payload, headers=charlie_headers)).status_code == 403
    assert (await client.post("/kb/batch", json=valid_payload, headers=bob_headers)).status_code == 403

    # 2. Empty chunks or duplicate chunk_index within batch rejected (422)
    assert (await client.post("/kb/batch", json={"chunks": []}, headers=alice_headers)).status_code == 422
    dup_payload = {
        "document_id": str(doc_id),
        "chunks": [valid_payload["chunks"][0], valid_payload["chunks"][0]],
    }
    assert (await client.post("/kb/batch", json=dup_payload, headers=alice_headers)).status_code == 422

    try:
        # 3. Admin batch ingestion succeeds (201 Created)
        resp = await client.post("/kb/batch", json=valid_payload, headers=alice_headers)
        assert resp.status_code == 201
        data = resp.json()
        assert data["document_id"] == str(doc_id)
        assert data["chunks_created"] == 3
        assert len(data["articles"]) == 3
        assert all(a["document_id"] == str(doc_id) and a["has_embedding"] is True for a in data["articles"])

        # 4. Newly ingested chunks are immediately searchable with sibling_window
        search_resp = await client.post(
            "/kb/search",
            json={
                "query_embedding": generate_mock_vector(8101),
                "limit": 1,
                "min_similarity": 0.95,
                "sibling_window": 1,
            },
            headers=bob_headers,
        )
        assert search_resp.status_code == 200
        hits = search_resp.json()["results"]
        assert [(h["chunk_index"], h["is_sibling"]) for h in hits] == [(0, True), (1, False), (2, True)]

        # 5. Audit log recorded kb.batch_create
        audit_resp = await client.get(
            "/audit-logs",
            params={"action": "kb.batch_create", "resource_id": str(doc_id)},
            headers=alice_headers,
        )
        assert audit_resp.status_code == 200
        logs = audit_resp.json()
        assert len(logs) == 1
        assert logs[0]["details"]["chunks_created"] == 3
    finally:
        await client.delete(f"/kb/documents/{doc_id}", headers=alice_headers)
        async with async_session_factory() as db:
            await set_db_tenant_context(db, ORG_A_ID)
            await db.execute(
                delete(AuditLog).where(
                    AuditLog.org_id == ORG_A_ID,
                    AuditLog.resource_id == doc_id,
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_rag_pdf_upload_signs_raw_bytes_and_enforces_bounds(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """Option A upload validates PDF/size/RBAC, hashes exact raw multipart bytes, and records audit."""
    captured: list[httpx.Request] = []
    job_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    now_iso = "2026-12-15T12:00:00Z"

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            202,
            json={
                "job_id": str(job_id),
                "document_id": str(doc_id),
                "org_id": str(ORG_A_ID),
                "status": "queued",
                "access_level": "internal_staff",
                "title": "Warranty Runbook",
                "chunks_created": 0,
                "error_message": None,
                "created_at": now_iso,
                "updated_at": now_iso,
            },
        )

    monkeypatch.setenv("RAG_SERVICE_URL", "http://rag.local")
    get_settings.cache_clear()
    rag_client.set_rag_transport_override(httpx.MockTransport(handler))
    try:
        pdf_bytes = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"

        # 1. Charlie and Bob lack kb.write -> 403 FORBIDDEN without calling RAG
        for restricted in (charlie_headers, bob_headers):
            r_forbidden = await client.post(
                "/api/v1/kb/documents/upload",
                files={"file": ("sop.pdf", pdf_bytes, "application/pdf")},
                data={"access_level": "public"},
                headers=restricted,
            )
            assert r_forbidden.status_code == 403
        assert len(captured) == 0

        # 2. Non-PDF and empty uploads fail validation cleanly (422)
        r_txt = await client.post(
            "/api/v1/kb/documents/upload",
            files={"file": ("notes.txt", b"hello", "text/plain")},
            data={"access_level": "public"},
            headers=alice_headers,
        )
        assert r_txt.status_code == 422
        r_empty = await client.post(
            "/api/v1/kb/documents/upload",
            files={"file": ("empty.pdf", b"", "application/pdf")},
            data={"access_level": "public"},
            headers=alice_headers,
        )
        assert r_empty.status_code == 422

        # 3. Valid Admin PDF upload -> 202 Accepted with verified raw-body HMAC signature
        r_ok = await client.post(
            "/api/v1/kb/documents/upload",
            files={"file": ("warranty.pdf", pdf_bytes, "application/pdf")},
            data={"access_level": "internal_staff", "title": "Warranty Runbook"},
            headers=alice_headers,
        )
        assert r_ok.status_code == 202, r_ok.text
        body = r_ok.json()
        assert body["job_id"] == str(job_id)
        assert body["document_id"] == str(doc_id)
        assert body["status"] == "queued"

        assert len(captured) == 1
        req = captured[0]
        assert req.url.path == "/v1/ingestion/documents"
        assert "authorization" not in {k.lower() for k in req.headers.keys()}
        assert req.headers["x-org-id"] == str(ORG_A_ID)
        assert uuid.UUID(req.headers["x-actor-id"])
        assert set(req.headers["x-authorized-tiers"].split(",")) == {
            "public",
            "internal_staff",
            "admin_only",
        }
        assert set(req.headers["x-permissions"].split(",")) & {"*", "kb.write"}
        assert pdf_bytes in req.content

        settings = get_settings()
        req_id = req.headers["x-request-id"]
        assert str(uuid.UUID(req_id)) == req_id.lower()
        body_hash = hashlib.sha256(req.content).hexdigest()
        canonical = (
            f"{req.headers['x-service-id']}:{req.headers['x-timestamp']}:{req_id}"
            f":POST:/v1/ingestion/documents:{body_hash}"
        )
        expected_sig = hmac.new(
            settings.INTERNAL_SERVICE_KEY.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        assert hmac.compare_digest(req.headers["x-service-signature"], expected_sig)

        # 4. Bounded memory guard rejects files exceeding RAG_MAX_UPLOAD_BYTES (413)
        monkeypatch.setenv("RAG_MAX_UPLOAD_BYTES", "16")
        get_settings.cache_clear()
        r_large = await client.post(
            "/api/v1/kb/documents/upload",
            files={"file": ("big.pdf", pdf_bytes, "application/pdf")},
            data={"access_level": "public"},
            headers=alice_headers,
        )
        assert r_large.status_code == 413

        # 5. Upload recorded in audit_logs
        audit_resp = await client.get(
            "/audit-logs",
            params={"action": "kb.document_upload", "resource_id": str(doc_id)},
            headers=alice_headers,
        )
        assert audit_resp.status_code == 200
        assert len(audit_resp.json()) == 1
    finally:
        rag_client.set_rag_transport_override(None)
        monkeypatch.delenv("RAG_MAX_UPLOAD_BYTES", raising=False)
        monkeypatch.delenv("RAG_SERVICE_URL", raising=False)
        get_settings.cache_clear()
        async with async_session_factory() as db:
            await set_db_tenant_context(db, ORG_A_ID)
            await db.execute(
                delete(AuditLog).where(
                    AuditLog.org_id == ORG_A_ID,
                    AuditLog.resource_id == doc_id,
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_rag_status_list_delete_and_search_delegation(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    alice_headers: dict[str, str],
    bob_headers: dict[str, str],
    charlie_headers: dict[str, str],
) -> None:
    """Option A proxies job/doc status, document delete, and /kb/search with fail-closed behavior."""
    job_id = uuid.uuid4()
    admin_doc_id = uuid.uuid4()
    public_doc_id = uuid.uuid4()
    now_iso = "2026-12-15T12:00:00Z"
    mode = {"fail": False, "conflict": False}
    seen_paths: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append((request.method, request.url.path, dict(request.headers)))
        if mode["fail"]:
            raise httpx.ConnectError("RAG unavailable")
        if request.method == "GET" and request.url.path == f"/v1/ingestion/jobs/{job_id}":
            return httpx.Response(
                200,
                json={
                    "job_id": str(job_id),
                    "document_id": str(public_doc_id),
                    "org_id": str(ORG_A_ID),
                    "status": "completed",
                    "chunks_created": 4,
                    "error_message": None,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                },
            )
        if request.method == "GET" and request.url.path == "/v1/ingestion/documents":
            return httpx.Response(
                200,
                json={
                    "documents": [
                        {
                            "document_id": str(public_doc_id),
                            "org_id": str(ORG_A_ID),
                            "title": "Public Refund PDF",
                            "access_level": "public",
                            "status": "indexed",
                            "chunk_count": 4,
                            "created_at": now_iso,
                            "updated_at": now_iso,
                        }
                    ]
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/ingestion/documents/{admin_doc_id}":
            return httpx.Response(
                200,
                json={
                    "document_id": str(admin_doc_id),
                    "org_id": str(ORG_A_ID),
                    "title": "Admin Runbook",
                    "access_level": "admin_only",
                    "status": "indexed",
                    "chunk_count": 2,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                },
            )
        if request.method == "DELETE" and request.url.path == f"/v1/ingestion/documents/{public_doc_id}":
            if mode["conflict"]:
                return httpx.Response(409, json={"detail": "Active ingestion job in progress"})
            return httpx.Response(
                200,
                json={"status": "deleted", "document_id": str(public_doc_id), "chunks_deleted": 4},
            )
        if request.method == "POST" and request.url.path == "/v1/kb/retrieve":
            payload = json.loads(request.content.decode("utf-8"))
            assert payload["query"] == "refund policy"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "document_id": str(public_doc_id),
                            "chunk_index": 0,
                            "title": "Public Refund PDF",
                            "content": "Refunds within 30 days.",
                            "access_level": "public",
                            "similarity_score": 0.91,
                            "is_sibling": False,
                        },
                        {
                            "document_id": str(admin_doc_id),
                            "chunk_index": 0,
                            "title": "Admin Secret PDF",
                            "content": "Should be stripped for Charlie.",
                            "access_level": "admin_only",
                            "similarity_score": 0.99,
                            "is_sibling": False,
                        },
                    ]
                },
            )
        return httpx.Response(404, json={"detail": "Not found"})

    monkeypatch.setenv("RAG_SERVICE_URL", "http://rag.local")
    monkeypatch.setenv("RAG_SERVICE_TOKEN", "rag-bearer-test-token")
    get_settings.cache_clear()
    rag_client.set_rag_transport_override(httpx.MockTransport(handler))
    try:
        # Job status: staff/admin permitted, customer denied, and rapid back-to-back polls get unique nonces
        assert (await client.get(f"/api/v1/kb/jobs/{job_id}", headers=charlie_headers)).status_code == 403
        r_job = await client.get(f"/api/v1/kb/jobs/{job_id}", headers=bob_headers)
        r_job_2 = await client.get(f"/api/v1/kb/jobs/{job_id}", headers=bob_headers)
        assert r_job.status_code == 200
        assert r_job_2.status_code == 200
        assert r_job.json()["chunks_created"] == 4
        poll_1_hdrs, poll_2_hdrs = seen_paths[0][2], seen_paths[1][2]
        assert poll_1_hdrs["x-request-id"] != poll_2_hdrs["x-request-id"]
        assert poll_1_hdrs["x-service-signature"] != poll_2_hdrs["x-service-signature"]

        # List documents + defense-in-depth tier check on document status
        r_list = await client.get("/api/v1/kb/documents", headers=charlie_headers)
        assert r_list.status_code == 200
        assert len(r_list.json()) == 1
        assert (
            await client.get(f"/api/v1/kb/documents/{admin_doc_id}", headers=bob_headers)
        ).status_code == 403
        assert (
            await client.get(f"/api/v1/kb/documents/{admin_doc_id}", headers=alice_headers)
        ).status_code == 200

        # /kb/search proxies to /v1/kb/retrieve and strips out-of-tier chunks
        r_search = await client.post(
            "/api/v1/kb/search",
            json={"query": "refund policy", "limit": 5},
            headers=charlie_headers,
        )
        assert r_search.status_code == 200
        hits = r_search.json()["results"]
        assert len(hits) == 1
        assert hits[0]["access_level"] == "public"
        retrieve_headers = seen_paths[-1][2]
        assert retrieve_headers["authorization"] == "Bearer rag-bearer-test-token"
        assert retrieve_headers["x-authorized-tiers"] == "public"

        # Delete document: RBAC, 409 conflict propagation, 200 + audit log
        assert (
            await client.delete(f"/api/v1/kb/documents/{public_doc_id}", headers=bob_headers)
        ).status_code == 403
        mode["conflict"] = True
        assert (
            await client.delete(f"/api/v1/kb/documents/{public_doc_id}", headers=alice_headers)
        ).status_code == 409
        mode["conflict"] = False
        r_del = await client.delete(f"/api/v1/kb/documents/{public_doc_id}", headers=alice_headers)
        assert r_del.status_code == 200
        assert r_del.json()["chunks_deleted"] == 4

        # Fail closed (503) if RAG is unreachable
        mode["fail"] = True
        assert (
            await client.get(f"/api/v1/kb/jobs/{job_id}", headers=alice_headers)
        ).status_code == 503
    finally:
        rag_client.set_rag_transport_override(None)
        monkeypatch.delenv("RAG_SERVICE_URL", raising=False)
        monkeypatch.delenv("RAG_SERVICE_TOKEN", raising=False)
        get_settings.cache_clear()
        async with async_session_factory() as db:
            await set_db_tenant_context(db, ORG_A_ID)
            await db.execute(
                delete(AuditLog).where(
                    AuditLog.org_id == ORG_A_ID,
                    AuditLog.resource_id == public_doc_id,
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_kb_rag_health_reports_local_and_external_rag_status(
    client: AsyncClient,
    bob_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/v1/kb/rag-health reports local fallback when unset and probes RAG when configured."""
    local_resp = await client.get("/api/v1/kb/rag-health", headers=bob_headers)
    assert local_resp.status_code == 200
    assert local_resp.json()["mode"] == "local_db"
    assert local_resp.json()["status"] == "local_only"

    state = {"healthy": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health/ready":
            if state["healthy"]:
                return httpx.Response(200, json={"status": "ready"})
            return httpx.Response(503, json={"error": {"message": "pgvector down"}})
        return httpx.Response(404)

    monkeypatch.setenv("RAG_SERVICE_URL", "http://rag.local")
    get_settings.cache_clear()
    rag_client.set_rag_transport_override(httpx.MockTransport(handler))
    try:
        ready_resp = await client.get("/api/v1/kb/rag-health", headers=bob_headers)
        assert ready_resp.status_code == 200
        ready_body = ready_resp.json()
        assert ready_body["mode"] == "external_rag"
        assert ready_body["healthy"] is True
        assert ready_body["status"] == "ready"
        assert isinstance(ready_body["latency_ms"], float)

        state["healthy"] = False
        down_resp = await client.get("/api/v1/kb/rag-health", headers=bob_headers)
        assert down_resp.status_code == 200
        down_body = down_resp.json()
        assert down_body["mode"] == "external_rag"
        assert down_body["healthy"] is False
        assert down_body["status"] == "unavailable"
        assert "pgvector down" in (down_body["detail"] or "")
    finally:
        rag_client.set_rag_transport_override(None)
        monkeypatch.setenv("RAG_SERVICE_URL", "")
        get_settings.cache_clear()
