"""
Knowledge Base & Semantic RAG API Routes.
Acts as the Auth/RBAC gateway & HMAC proxy to the independent RAG microservice (Option A)
when RAG_SERVICE_URL is configured, with local support_ai_db fallback when unset.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_log
from app.core.config import get_settings
from app.core.database import get_db
from app.core.dependencies import (
    UserContext,
    get_current_user,
    require_any_permission,
)
from app.models.rag import KnowledgeBaseArticle
from app.schemas.pagination import PaginatedResponse
from app.schemas.rag import (
    AccessLevel,
    KnowledgeBaseArticleCreate,
    KnowledgeBaseArticleResponse,
    KnowledgeBaseArticleUpdate,
    KnowledgeBaseBatchCreate,
    KnowledgeBaseBatchResponse,
    KnowledgeBaseSearchRequest,
    KnowledgeBaseSearchResponse,
    RagDeleteDocumentResponse,
    RagDocumentStatusResponse,
    RagIngestionJobResponse,
    RagJobStatusResponse,
)
from app.services import kb_service, rag_client

router = APIRouter(prefix="/kb", tags=["Knowledge Base"])

_HTTP_413 = getattr(status, "HTTP_413_CONTENT_TOO_LARGE", 413)


def _raise_rag_http(exc: Exception) -> None:
    if isinstance(exc, rag_client.RagNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if isinstance(exc, rag_client.RagConflictError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if isinstance(exc, rag_client.RagPayloadTooLargeError):
        raise HTTPException(status_code=_HTTP_413, detail=str(exc)) from exc
    if isinstance(exc, rag_client.RagForbiddenError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if isinstance(exc, rag_client.RagValidationError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    if isinstance(exc, rag_client.RagUnavailableError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    raise exc


async def _read_bounded_pdf(file: UploadFile) -> bytes:
    """Stream-read an uploaded PDF up to RAG_MAX_UPLOAD_BYTES so memory stays bounded."""
    max_bytes = get_settings().RAG_MAX_UPLOAD_BYTES
    filename = (file.filename or "").strip()
    content_type = (file.content_type or "").split(";")[0].strip().lower()
    if not filename.lower().endswith(".pdf") and content_type != "application/pdf":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Only PDF files (.pdf / application/pdf) are supported",
        )

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=_HTTP_413,
                detail=f"PDF upload exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB",
            )
        chunks.append(chunk)

    raw_bytes = b"".join(chunks)
    if not raw_bytes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Uploaded PDF file is empty",
        )
    return raw_bytes


@router.get(
    "",
    response_model=PaginatedResponse[KnowledgeBaseArticleResponse],
    status_code=status.HTTP_200_OK,
)
async def list_kb_articles(
    query: Optional[str] = Query(None, description="Case-insensitive keyword filter on title/content"),
    access_level: Optional[AccessLevel] = Query(None, description="Filter by visibility tier"),
    document_id: Optional[uuid.UUID] = Query(None, description="Filter chunks by parent document UUID"),
    sort_order: str = Query("chunk_index_asc", description="chunk_index_asc | created_at_desc | created_at_asc"),
    cursor: Optional[str] = Query(None, description="Opaque keyset pagination cursor"),
    page_size: Optional[int] = Query(None, ge=1),
    limit: Optional[int] = Query(None, ge=1),
    include_total: bool = Query(True),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedResponse[KnowledgeBaseArticleResponse]:
    """List Knowledge Base article chunks with cursor-based keyset pagination."""
    try:
        return await kb_service.list_articles(
            db,
            org_id=current_user.org_id,
            user_id=current_user.user_id,
            authorized_kb_tiers=current_user.authorized_kb_tiers,
            query=query,
            access_level=access_level,
            document_id=document_id,
            sort_order=sort_order,
            cursor=cursor,
            page_size=page_size,
            limit=limit,
            include_total=include_total,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.post(
    "/search",
    response_model=KnowledgeBaseSearchResponse,
    status_code=status.HTTP_200_OK,
)
async def search_kb_articles(
    payload: KnowledgeBaseSearchRequest,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseSearchResponse:
    """Semantic search delegating to external RAG when configured, or local pgvector fallback."""
    try:
        allowed_tiers = kb_service.resolve_allowed_tiers(
            current_user.authorized_kb_tiers,
            payload.access_level,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    if rag_client.is_rag_configured() and payload.query_embedding is None:
        try:
            return await rag_client.retrieve_kb_via_rag(
                current_user=current_user,
                payload=payload,
                allowed_tiers=allowed_tiers,
            )
        except Exception as exc:
            _raise_rag_http(exc)
            raise

    try:
        return await kb_service.search_articles(
            db,
            org_id=current_user.org_id,
            authorized_kb_tiers=current_user.authorized_kb_tiers,
            payload=payload,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.post(
    "/documents/upload",
    response_model=RagIngestionJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_kb_pdf_document(
    file: UploadFile = File(..., description="PDF document to ingest"),
    access_level: AccessLevel = Form("public"),
    title: Optional[str] = Form(None),
    document_id: Optional[uuid.UUID] = Form(None),
    current_user: UserContext = Depends(require_any_permission("kb.write", "role.manage")),
    db: AsyncSession = Depends(get_db),
) -> RagIngestionJobResponse:
    """Authenticate, bound-read PDF bytes, and HMAC-forward multipart upload to RAG."""
    raw_bytes = await _read_bounded_pdf(file)
    try:
        result = await rag_client.upload_pdf_document(
            current_user=current_user,
            file_bytes=raw_bytes,
            filename=file.filename or "document.pdf",
            content_type=file.content_type or "application/pdf",
            access_level=access_level,
            title=title,
            document_id=document_id,
        )
    except Exception as exc:
        _raise_rag_http(exc)
        raise

    record_audit_log(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        action="kb.document_upload",
        resource_type="rag_documents",
        resource_id=result.document_id or result.job_id,
        details={
            "job_id": str(result.job_id),
            "document_id": str(result.document_id) if result.document_id else None,
            "access_level": access_level,
            "filename": file.filename,
            "size_bytes": len(raw_bytes),
        },
    )
    await db.commit()
    return result


@router.get(
    "/jobs/{job_id}",
    response_model=RagJobStatusResponse,
    status_code=status.HTTP_200_OK,
)
async def get_kb_ingestion_job_status(
    job_id: uuid.UUID,
    current_user: UserContext = Depends(
        require_any_permission("kb.write", "role.manage", "ticket.read:org")
    ),
) -> RagJobStatusResponse:
    """Poll asynchronous PDF ingestion job status from RAG."""
    try:
        return await rag_client.get_ingestion_job_status(
            current_user=current_user,
            job_id=job_id,
        )
    except Exception as exc:
        _raise_rag_http(exc)
        raise


@router.get(
    "/documents",
    response_model=PaginatedResponse[RagDocumentStatusResponse],
    status_code=status.HTTP_200_OK,
)
async def list_kb_documents(
    access_level: Optional[AccessLevel] = Query(None, description="Filter by visibility tier"),
    query: Optional[str] = Query(None, description="Case-insensitive document title filter"),
    sort_order: str = Query("updated_at_desc", description="updated_at_desc | updated_at_asc | title_asc"),
    cursor: Optional[str] = Query(None, description="Opaque pagination cursor"),
    page_size: Optional[int] = Query(None, ge=1),
    limit: Optional[int] = Query(None, ge=1),
    include_total: bool = Query(True),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedResponse[RagDocumentStatusResponse]:
    """List Knowledge Base documents scoped to caller's org and authorized_kb_tiers."""
    try:
        kb_service.resolve_allowed_tiers(current_user.authorized_kb_tiers, access_level)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    if rag_client.is_rag_configured():
        try:
            return await rag_client.list_rag_documents(
                current_user=current_user,
                access_level=access_level,
                cursor=cursor,
                page_size=page_size,
                limit=limit,
            )
        except Exception as exc:
            _raise_rag_http(exc)
            raise

    try:
        return await kb_service.list_documents(
            db,
            org_id=current_user.org_id,
            user_id=current_user.user_id,
            authorized_kb_tiers=current_user.authorized_kb_tiers,
            access_level=access_level,
            query=query,
            sort_order=sort_order,
            cursor=cursor,
            page_size=page_size,
            limit=limit,
            include_total=include_total,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.get(
    "/documents/{document_id}",
    response_model=RagDocumentStatusResponse,
    status_code=status.HTTP_200_OK,
)
async def get_kb_document_status(
    document_id: uuid.UUID,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RagDocumentStatusResponse:
    """Retrieve Knowledge Base document status/metadata within caller's authorized tiers."""
    if rag_client.is_rag_configured():
        try:
            doc = await rag_client.get_document_status(
                current_user=current_user,
                document_id=document_id,
            )
        except Exception as exc:
            _raise_rag_http(exc)
            raise
        if doc.access_level not in current_user.authorized_kb_tiers:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: caller lacks access to '{doc.access_level}' KB tier",
            )
        return doc

    try:
        return await kb_service.get_document(
            db,
            org_id=current_user.org_id,
            authorized_kb_tiers=current_user.authorized_kb_tiers,
            document_id=document_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.delete(
    "/documents/{document_id}",
    response_model=RagDeleteDocumentResponse,
    status_code=status.HTTP_200_OK,
)
async def delete_kb_document(
    document_id: uuid.UUID,
    current_user: UserContext = Depends(require_any_permission("kb.delete", "role.manage")),
    db: AsyncSession = Depends(get_db),
) -> RagDeleteDocumentResponse | dict[str, Any]:
    """Delete a KB document via RAG when configured, or locally in support_ai_db when unset."""
    if rag_client.is_rag_configured():
        try:
            res = await rag_client.delete_rag_document(
                current_user=current_user,
                document_id=document_id,
            )
        except Exception as exc:
            _raise_rag_http(exc)
            raise

        record_audit_log(
            db,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            action="kb.document_delete",
            resource_type="rag_documents",
            resource_id=document_id,
            details={
                "document_id": str(document_id),
                "chunks_deleted": res.chunks_deleted,
                "source": "rag_service",
            },
        )
        await db.commit()
        return res

    try:
        return await kb_service.delete_document(
            db,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            document_id=document_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/batch",
    response_model=KnowledgeBaseBatchResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_kb_articles_batch(
    payload: KnowledgeBaseBatchCreate,
    current_user: UserContext = Depends(require_any_permission("kb.write", "role.manage")),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseBatchResponse:
    """Atomically ingest multiple chunks of a Knowledge Base document in one transaction."""
    document_id, articles = await kb_service.create_articles_batch(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        payload=payload,
    )
    return KnowledgeBaseBatchResponse(
        document_id=document_id,
        chunks_created=len(articles),
        articles=[KnowledgeBaseArticleResponse.model_validate(a) for a in articles],
    )


@router.post(
    "",
    response_model=KnowledgeBaseArticleResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_kb_article(
    payload: KnowledgeBaseArticleCreate,
    current_user: UserContext = Depends(require_any_permission("kb.write", "role.manage")),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseArticle:
    """Ingest a single Knowledge Base article chunk into the caller's organization."""
    return await kb_service.create_article(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        payload=payload,
    )


@router.get(
    "/{article_id}",
    response_model=KnowledgeBaseArticleResponse,
    status_code=status.HTTP_200_OK,
)
async def get_kb_article(
    article_id: uuid.UUID,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseArticle:
    """Retrieve a single Knowledge Base chunk, enforcing tenant and tier boundaries."""
    try:
        return await kb_service.get_article(
            db,
            org_id=current_user.org_id,
            authorized_kb_tiers=current_user.authorized_kb_tiers,
            article_id=article_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.patch(
    "/{article_id}",
    response_model=KnowledgeBaseArticleResponse,
    status_code=status.HTTP_200_OK,
)
async def update_kb_article(
    article_id: uuid.UUID,
    payload: KnowledgeBaseArticleUpdate,
    current_user: UserContext = Depends(require_any_permission("kb.write", "role.manage")),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseArticle:
    """Update title, content, visibility tier, or vector embedding of a Knowledge Base chunk."""
    try:
        return await kb_service.update_article(
            db,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            article_id=article_id,
            payload=payload,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete(
    "/{article_id}",
    status_code=status.HTTP_200_OK,
)
async def delete_kb_article(
    article_id: uuid.UUID,
    current_user: UserContext = Depends(require_any_permission("kb.delete", "role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Delete a single Knowledge Base article chunk within the caller's organization."""
    try:
        return await kb_service.delete_article(
            db,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            article_id=article_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
