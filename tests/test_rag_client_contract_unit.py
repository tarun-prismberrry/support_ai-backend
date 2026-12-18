"""Unit tests for Backend <-> RAG API contract alignment and HMAC/Bearer header propagation."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from app.core.dependencies import UserContext
from app.core.security import sign_internal_headers
from app.schemas.rag import KnowledgeBaseSearchRequest
from app.services import rag_client


def _staff_user() -> UserContext:
    uid = uuid.uuid4()
    return UserContext(
        id=uid,
        user_id=uid,
        email="alice@orga.com",
        full_name="Alice Admin",
        org_id=uuid.uuid4(),
        customer_id=None,
        role="Org_Admin",
        permissions=["kb.write", "kb.delete", "ticket.read:org"],
        authorized_kb_tiers=["public", "internal_staff", "admin_only"],
    )


@pytest.mark.asyncio
async def test_retrieve_kb_via_rag_sends_strict_schema_and_auth_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAG_SERVICE_URL", "http://rag-api:8004")
    monkeypatch.setenv("RAG_SERVICE_TOKEN", "test-rag-token")
    monkeypatch.setenv("INTERNAL_SERVICE_KEY", "test-hmac-secret-0000000000000000")
    from app.core.config import get_settings

    get_settings.cache_clear()
    captured: list[httpx.Request] = []
    doc_id = uuid.uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "document_id": str(doc_id),
                        "chunk_index": 0,
                        "title": "Refund Policy",
                        "content": "Refunds over $100 require approval.",
                        "access_level": "internal_staff",
                        "similarity_score": 0.91,
                    },
                    {
                        "document_id": str(doc_id),
                        "chunk_index": 1,
                        "title": "Secret",
                        "content": "Admin only",
                        "access_level": "admin_only",
                        "similarity_score": 0.95,
                    },
                ]
            },
        )

    rag_client.set_rag_transport_override(httpx.MockTransport(handler))
    try:
        user = _staff_user()
        req = KnowledgeBaseSearchRequest(
            query="refund policy",
            limit=5,
            access_level="internal_staff",
        )
        res = await rag_client.retrieve_kb_via_rag(
            current_user=user,
            payload=req,
            allowed_tiers=["internal_staff"],
        )
    finally:
        rag_client.set_rag_transport_override(None)
        get_settings.cache_clear()

    assert len(captured) == 1
    sent_req = captured[0]
    body = json.loads(sent_req.content.decode("utf-8"))
    # Must match RAG KBRetrieveRequest (extra="forbid": only query and limit)
    assert body == {"query": "refund policy", "limit": 5}
    assert sent_req.headers["Authorization"] == "Bearer test-rag-token"
    assert sent_req.headers["X-Org-ID"] == str(user.org_id)
    assert sent_req.headers["X-Authorized-Tiers"] == "internal_staff"
    expected_sig = sign_internal_headers(
        service_id=sent_req.headers["X-Service-Id"],
        timestamp=int(sent_req.headers["X-Timestamp"]),
        method="POST",
        path="/v1/kb/retrieve",
        body=sent_req.content,
        secret="test-hmac-secret-0000000000000000",
        include_request_id=True,
        request_id=sent_req.headers["X-Request-ID"],
    )["X-Service-Signature"]
    assert sent_req.headers["X-Service-Signature"] == expected_sig
    # Unauthorized admin_only result filtered out
    assert len(res.results) == 1
    assert res.results[0].access_level == "internal_staff"
    assert res.results[0].document_id == doc_id


@pytest.mark.asyncio
async def test_list_job_and_delete_map_rag_response_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAG_SERVICE_URL", "http://rag-api:8004")
    monkeypatch.setenv("INTERNAL_SERVICE_KEY", "test-hmac-secret-0000000000000000")
    from app.core.config import get_settings

    get_settings.cache_clear()
    user = _staff_user()
    doc_id = uuid.uuid4()
    job_id = uuid.uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/ingestion/documents":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "document_id": str(doc_id),
                            "org_id": str(user.org_id),
                            "exists_in_index": True,
                            "active_chunk_count": 12,
                            "title": "Runbook",
                            "access_level": "public",
                            "latest_job": {
                                "job_id": str(job_id),
                                "org_id": str(user.org_id),
                                "document_id": str(doc_id),
                                "title": "Runbook",
                                "access_level": "public",
                                "original_filename": "runbook.pdf",
                                "file_sha256": "a" * 64,
                                "file_size_bytes": 1024,
                                "status": "completed",
                                "attempt_count": 1,
                                "max_attempts": 3,
                                "replace_existing": False,
                                "chunk_count": 12,
                                "created_at": "2026-12-17T10:00:00Z",
                                "completed_at": "2026-12-17T10:01:00Z",
                            },
                        }
                    ],
                    "total": 1,
                    "limit": 50,
                    "offset": 0,
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/ingestion/jobs/{job_id}":
            return httpx.Response(
                200,
                json={
                    "job_id": str(job_id),
                    "org_id": str(user.org_id),
                    "document_id": str(doc_id),
                    "title": "Runbook",
                    "access_level": "public",
                    "original_filename": "runbook.pdf",
                    "file_sha256": "a" * 64,
                    "file_size_bytes": 1024,
                    "status": "completed",
                    "attempt_count": 1,
                    "max_attempts": 3,
                    "replace_existing": False,
                    "chunk_count": 12,
                    "created_at": "2026-12-17T10:00:00Z",
                    "completed_at": "2026-12-17T10:01:00Z",
                },
            )
        if request.method == "DELETE" and request.url.path == f"/v1/ingestion/documents/{doc_id}":
            return httpx.Response(
                200,
                json={
                    "document_id": str(doc_id),
                    "org_id": str(user.org_id),
                    "deleted_chunks": 12,
                    "status": "deleted",
                },
            )
        return httpx.Response(404, json={"detail": "Not found"})

    rag_client.set_rag_transport_override(httpx.MockTransport(handler))
    try:
        docs_page = await rag_client.list_rag_documents(current_user=user)
        assert docs_page.total_count == 1
        assert docs_page.returned_count == 1
        assert docs_page.has_next is False
        assert docs_page.has_previous is False
        docs = docs_page.items
        assert len(docs) == 1
        assert docs[0].document_id == doc_id
        assert docs[0].chunk_count == 12
        assert docs[0].status == "completed"

        job = await rag_client.get_ingestion_job_status(current_user=user, job_id=job_id)
        assert job.chunks_created == 12
        assert job.status == "completed"

        deleted = await rag_client.delete_rag_document(current_user=user, document_id=doc_id)
        assert deleted.chunks_deleted == 12
        assert deleted.status == "deleted"
    finally:
        rag_client.set_rag_transport_override(None)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_upload_pdf_document_derives_title_when_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAG_SERVICE_URL", "http://rag-api:8004")
    monkeypatch.setenv("INTERNAL_SERVICE_KEY", "test-hmac-secret-0000000000000000")
    from app.core.config import get_settings

    get_settings.cache_clear()
    captured: list[httpx.Request] = []
    job_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    user = _staff_user()

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            202,
            json={
                "job_id": str(job_id),
                "document_id": str(doc_id),
                "org_id": str(user.org_id),
                "title": "northstar_policy",
                "access_level": "public",
                "status": "queued",
            },
        )

    rag_client.set_rag_transport_override(httpx.MockTransport(handler))
    try:
        res = await rag_client.upload_pdf_document(
            current_user=user,
            file_bytes=b"%PDF-1.4\n%test\n",
            filename="northstar_policy.pdf",
            content_type="application/pdf",
            access_level="public",
            title=None,
        )
    finally:
        rag_client.set_rag_transport_override(None)
        get_settings.cache_clear()

    assert res.job_id == job_id
    assert b'name="title"\r\n\r\nnorthstar_policy\r\n' in captured[0].content
