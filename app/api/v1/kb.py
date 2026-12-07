"""
Knowledge Base & Semantic RAG API Routes.
Thin HTTP adapter delegating domain & pgvector operations to app.services.kb_service.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import UserContext, get_current_user, require_permission
from app.models.rag import KnowledgeBaseArticle
from app.schemas.rag import (
    AccessLevel,
    KnowledgeBaseArticleCreate,
    KnowledgeBaseArticleResponse,
    KnowledgeBaseArticleUpdate,
    KnowledgeBaseBatchCreate,
    KnowledgeBaseBatchResponse,
    KnowledgeBaseSearchRequest,
    KnowledgeBaseSearchResponse,
)
from app.services import kb_service

router = APIRouter(prefix="/kb", tags=["Knowledge Base"])


@router.get(
    "",
    response_model=list[KnowledgeBaseArticleResponse],
    status_code=status.HTTP_200_OK,
)
async def list_kb_articles(
    query: Optional[str] = Query(None, description="Case-insensitive keyword filter on title/content"),
    access_level: Optional[AccessLevel] = Query(None, description="Filter by visibility tier"),
    document_id: Optional[uuid.UUID] = Query(None, description="Filter chunks by parent document UUID"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[KnowledgeBaseArticle]:
    """List Knowledge Base article chunks scoped to caller's org and authorized_kb_tiers."""
    try:
        return await kb_service.list_articles(
            db,
            org_id=current_user.org_id,
            authorized_kb_tiers=current_user.authorized_kb_tiers,
            query=query,
            access_level=access_level,
            document_id=document_id,
            limit=limit,
            offset=offset,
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
    """Semantic pgvector search (or keyword fallback) with optional min_similarity & sibling expansion."""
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
    "/batch",
    response_model=KnowledgeBaseBatchResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_kb_articles_batch(
    payload: KnowledgeBaseBatchCreate,
    current_user: UserContext = Depends(require_permission("role.manage")),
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
    current_user: UserContext = Depends(require_permission("role.manage")),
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
    current_user: UserContext = Depends(require_permission("role.manage")),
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
    "/documents/{document_id}",
    status_code=status.HTTP_200_OK,
)
async def delete_kb_document(
    document_id: uuid.UUID,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Delete all chunks belonging to a source Knowledge Base document within the caller's org."""
    try:
        return await kb_service.delete_document(
            db,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            document_id=document_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete(
    "/{article_id}",
    status_code=status.HTTP_200_OK,
)
async def delete_kb_article(
    article_id: uuid.UUID,
    current_user: UserContext = Depends(require_permission("role.manage")),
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
