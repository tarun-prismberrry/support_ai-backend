"""
HMAC-Signed HTTP Gateway Client for the Independent RAG Microservice (Option A).
Forwards verified user identity, org scope, canonical permissions, and authorized KB tiers
while hashing exact raw request bytes (including bounded multipart PDF uploads).
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx

from app.core.config import get_settings
from app.core.dependencies import UserContext
from app.core.security import sign_internal_headers
from app.schemas.rag import (
    AccessLevel,
    KnowledgeBaseSearchRequest,
    KnowledgeBaseSearchResponse,
    KnowledgeBaseSearchResultItem,
    RagDeleteDocumentResponse,
    RagDocumentStatusResponse,
    RagIngestionJobResponse,
    RagJobStatusResponse,
    RagServiceHealthResponse,
)

# Optional transport override hook for deterministic pytest verification
_rag_transport_override: Optional[httpx.AsyncBaseTransport] = None


class RagGatewayError(Exception):
    """Base error raised when proxying requests to the external RAG microservice."""


class RagUnavailableError(RagGatewayError):
    """RAG service is unconfigured, unreachable, timed out, or returned 5xx."""


class RagNotFoundError(RagGatewayError):
    """Requested RAG job or document was not found in caller's org."""


class RagConflictError(RagGatewayError):
    """RAG rejected operation due to active ingestion or state conflict."""


class RagValidationError(RagGatewayError):
    """RAG or gateway rejected malformed file/input parameters."""


class RagForbiddenError(RagGatewayError):
    """RAG rejected caller permissions or tier access."""


class RagPayloadTooLargeError(RagGatewayError):
    """Uploaded PDF exceeds configured RAG_MAX_UPLOAD_BYTES bound."""


def set_rag_transport_override(transport: Optional[httpx.AsyncBaseTransport]) -> None:
    """Test hook to inject httpx.MockTransport cleanly without monkeypatching internals."""
    global _rag_transport_override
    _rag_transport_override = transport


def is_rag_configured() -> bool:
    """Return True when RAG_SERVICE_URL points to an active external RAG microservice."""
    return bool((get_settings().RAG_SERVICE_URL or "").strip())


async def check_rag_health() -> RagServiceHealthResponse:
    """Probe external RAG `/health/ready` when configured, or report local pgvector fallback mode."""
    settings = get_settings()
    base_url = (settings.RAG_SERVICE_URL or "").strip().rstrip("/")
    if not base_url:
        return RagServiceHealthResponse(
            configured=False,
            mode="local_db",
            healthy=True,
            status="local_only",
            latency_ms=None,
            detail="RAG_SERVICE_URL is unset; Backend using local support_ai_db fallback",
        )

    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(min(5.0, float(settings.RAG_TIMEOUT_SECONDS)))
    }
    if _rag_transport_override is not None:
        client_kwargs["transport"] = _rag_transport_override

    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(f"{base_url}/health/ready")
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    except (httpx.TimeoutException, httpx.HTTPError) as exc:
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return RagServiceHealthResponse(
            configured=True,
            mode="external_rag",
            healthy=False,
            status="unavailable",
            latency_ms=elapsed_ms,
            detail=f"External RAG service unreachable ({type(exc).__name__})",
        )

    if 200 <= resp.status_code < 300:
        return RagServiceHealthResponse(
            configured=True,
            mode="external_rag",
            healthy=True,
            status="ready",
            latency_ms=elapsed_ms,
            detail="External RAG microservice is ready",
        )

    return RagServiceHealthResponse(
        configured=True,
        mode="external_rag",
        healthy=False,
        status="unavailable",
        latency_ms=elapsed_ms,
        detail=_extract_error_message(resp),
    )


def _trusted_context_headers(current_user: UserContext) -> dict[str, str]:
    """Build v4.1 zero-JWT trusted identity and RBAC headers for RAG."""
    return {
        "X-Org-ID": str(current_user.org_id),
        "X-Actor-ID": str(current_user.user_id),
        "X-Authorized-Tiers": ",".join(current_user.authorized_kb_tiers),
        "X-Permissions": ",".join(current_user.permissions),
    }


def build_multipart_body(
    *,
    file_bytes: bytes,
    filename: str,
    content_type: str,
    fields: dict[str, str],
) -> tuple[bytes, str]:
    """
    Serialize multipart/form-data into deterministic wire bytes so the SHA-256 body
    digest signed in X-Service-Signature matches RAG's `await request.body()` byte-for-byte.
    """
    boundary = f"----AgenticBackendBoundary{uuid.uuid4().hex}"
    clean_name = Path(filename or "document.pdf").name.replace('"', "").replace("\r", "").replace("\n", "")
    if not clean_name:
        clean_name = "document.pdf"
    safe_ct = (content_type or "application/pdf").split(";")[0].strip() or "application/pdf"

    parts: list[bytes] = []
    for key, value in fields.items():
        clean_key = key.replace('"', "").replace("\r", "").replace("\n", "")
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{clean_key}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )

    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{clean_name}"\r\n'
            f"Content-Type: {safe_ct}\r\n\r\n"
        ).encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    raw_body = b"".join(parts)
    return raw_body, f"multipart/form-data; boundary={boundary}"


def _extract_error_message(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
            if payload.get("detail"):
                return str(payload["detail"])
            if payload.get("message"):
                return str(payload["message"])
    except Exception:
        pass
    return resp.text[:300] or f"RAG service returned HTTP {resp.status_code}"


def _raise_for_rag_status(resp: httpx.Response) -> None:
    if 200 <= resp.status_code < 300:
        return
    msg = _extract_error_message(resp)
    if resp.status_code == 404:
        raise RagNotFoundError(msg)
    if resp.status_code == 409:
        raise RagConflictError(msg)
    if resp.status_code == 413:
        raise RagPayloadTooLargeError(msg)
    if resp.status_code in (401, 403):
        raise RagForbiddenError(msg)
    if resp.status_code in (400, 422):
        raise RagValidationError(msg)
    raise RagUnavailableError(msg)


async def _send_signed_request(
    method: str,
    path: str,
    *,
    current_user: UserContext,
    raw_body: bytes = b"",
    content_type: Optional[str] = None,
    params: Optional[dict[str, str]] = None,
    extra_headers: Optional[dict[str, str]] = None,
) -> httpx.Response:
    settings = get_settings()
    base_url = (settings.RAG_SERVICE_URL or "").strip().rstrip("/")
    if not base_url:
        raise RagUnavailableError("External RAG service is not configured (RAG_SERVICE_URL is unset)")

    signed_headers = sign_internal_headers(
        service_id="agentic-backend",
        method=method.upper(),
        path=path,
        body=raw_body,
        secret=settings.INTERNAL_SERVICE_KEY,
        include_request_id=True,
    )
    headers: dict[str, str] = {
        **signed_headers,
        **_trusted_context_headers(current_user),
    }
    if content_type:
        headers["Content-Type"] = content_type
    if extra_headers:
        headers.update(extra_headers)

    client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(settings.RAG_TIMEOUT_SECONDS)}
    if _rag_transport_override is not None:
        client_kwargs["transport"] = _rag_transport_override

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.request(
                method=method.upper(),
                url=f"{base_url}{path}",
                content=raw_body if raw_body else None,
                params=params,
                headers=headers,
            )
    except (httpx.TimeoutException, httpx.HTTPError) as exc:
        raise RagUnavailableError(f"External RAG service unreachable ({type(exc).__name__})") from exc

    _raise_for_rag_status(resp)
    return resp


async def upload_pdf_document(
    *,
    current_user: UserContext,
    file_bytes: bytes,
    filename: str,
    content_type: str,
    access_level: AccessLevel = "public",
    title: Optional[str] = None,
    document_id: Optional[uuid.UUID] = None,
) -> RagIngestionJobResponse:
    """Sign raw multipart bytes and forward PDF upload to RAG `POST /v1/ingestion/documents`."""
    fields: dict[str, str] = {"access_level": access_level}
    if title and title.strip():
        fields["title"] = title.strip()
    if document_id is not None:
        fields["document_id"] = str(document_id)

    raw_body, multipart_ct = build_multipart_body(
        file_bytes=file_bytes,
        filename=filename,
        content_type=content_type,
        fields=fields,
    )
    resp = await _send_signed_request(
        "POST",
        "/v1/ingestion/documents",
        current_user=current_user,
        raw_body=raw_body,
        content_type=multipart_ct,
    )
    return RagIngestionJobResponse.model_validate(resp.json())


async def get_ingestion_job_status(
    *,
    current_user: UserContext,
    job_id: uuid.UUID,
) -> RagJobStatusResponse:
    """Fetch ingestion job progress from RAG `GET /v1/ingestion/jobs/{job_id}`."""
    resp = await _send_signed_request(
        "GET",
        f"/v1/ingestion/jobs/{job_id}",
        current_user=current_user,
    )
    return RagJobStatusResponse.model_validate(resp.json())


async def get_document_status(
    *,
    current_user: UserContext,
    document_id: uuid.UUID,
) -> RagDocumentStatusResponse:
    """Fetch document status/metadata from RAG `GET /v1/ingestion/documents/{document_id}`."""
    resp = await _send_signed_request(
        "GET",
        f"/v1/ingestion/documents/{document_id}",
        current_user=current_user,
    )
    return RagDocumentStatusResponse.model_validate(resp.json())


async def list_rag_documents(
    *,
    current_user: UserContext,
    access_level: Optional[AccessLevel] = None,
    limit: int = 50,
    offset: int = 0,
) -> list[RagDocumentStatusResponse]:
    """List RAG-managed documents visible to the caller's authorized tiers."""
    params: dict[str, str] = {"limit": str(limit), "offset": str(offset)}
    if access_level is not None:
        params["access_level"] = access_level
    resp = await _send_signed_request(
        "GET",
        "/v1/ingestion/documents",
        current_user=current_user,
        params=params,
    )
    body = resp.json()
    raw_items = body.get("documents", body) if isinstance(body, dict) else body
    if not isinstance(raw_items, list):
        raise RagUnavailableError("Invalid document list payload returned by RAG")
    return [RagDocumentStatusResponse.model_validate(item) for item in raw_items]


async def delete_rag_document(
    *,
    current_user: UserContext,
    document_id: uuid.UUID,
) -> RagDeleteDocumentResponse:
    """Delegate document deletion to RAG `DELETE /v1/ingestion/documents/{document_id}`."""
    resp = await _send_signed_request(
        "DELETE",
        f"/v1/ingestion/documents/{document_id}",
        current_user=current_user,
    )
    return RagDeleteDocumentResponse.model_validate(resp.json())


async def retrieve_kb_via_rag(
    *,
    current_user: UserContext,
    payload: KnowledgeBaseSearchRequest,
    allowed_tiers: list[str],
) -> KnowledgeBaseSearchResponse:
    """Proxy KB search to RAG `POST /v1/kb/retrieve` with trusted caller tier scope."""
    settings = get_settings()
    req_body: dict[str, Any] = {
        "query": (payload.query or "").strip(),
        "limit": payload.limit,
    }
    if payload.access_level is not None:
        req_body["access_level"] = payload.access_level
    if payload.min_similarity is not None:
        req_body["min_similarity"] = payload.min_similarity
    if payload.sibling_window:
        req_body["sibling_window"] = payload.sibling_window

    raw_body = json.dumps(req_body, separators=(",", ":")).encode("utf-8")
    extra: dict[str, str] = {"X-Authorized-Tiers": ",".join(allowed_tiers)}
    if settings.RAG_SERVICE_TOKEN:
        extra["Authorization"] = f"Bearer {settings.RAG_SERVICE_TOKEN}"

    resp = await _send_signed_request(
        "POST",
        "/v1/kb/retrieve",
        current_user=current_user,
        raw_body=raw_body,
        content_type="application/json",
        extra_headers=extra,
    )
    body = resp.json()
    raw_results = body.get("results", []) if isinstance(body, dict) else []
    items: list[KnowledgeBaseSearchResultItem] = []
    allowed_set = set(allowed_tiers)
    for row in raw_results:
        if not isinstance(row, dict):
            continue
        tier = str(row.get("access_level") or "")
        if tier not in allowed_set:
            continue
        doc_uuid = uuid.UUID(str(row["document_id"]))
        chunk_idx = int(row.get("chunk_index", 0))
        row_id = (
            uuid.UUID(str(row["id"]))
            if row.get("id")
            else uuid.uuid5(doc_uuid, f"chunk-{chunk_idx}")
        )
        items.append(
            KnowledgeBaseSearchResultItem(
                id=row_id,
                document_id=doc_uuid,
                chunk_index=chunk_idx,
                title=str(row["title"]),
                content=str(row["content"]),
                access_level=tier,
                similarity_score=(
                    float(row["similarity_score"]) if row.get("similarity_score") is not None else None
                ),
                is_sibling=bool(row.get("is_sibling", False)),
            )
        )
    return KnowledgeBaseSearchResponse(results=items)
