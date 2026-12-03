"""
Knowledge Base & Semantic RAG API Routes.
Provides tenant-isolated article management and tier-enforced pgvector search
matching CONTRACTS.md Section 5.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_log
from app.core.database import get_db
from app.core.dependencies import UserContext, get_current_user, require_permission
from app.models.rag import KnowledgeBaseArticle
from app.schemas.rag import (
    AccessLevel,
    KnowledgeBaseArticleCreate,
    KnowledgeBaseArticleResponse,
    KnowledgeBaseArticleUpdate,
    KnowledgeBaseSearchRequest,
    KnowledgeBaseSearchResponse,
    KnowledgeBaseSearchResultItem,
)

router = APIRouter(prefix="/kb", tags=["Knowledge Base"])


def _resolve_allowed_tiers(
    current_user: UserContext,
    requested_tier: Optional[AccessLevel],
) -> list[str]:
    """
    Validate optional tier filter against caller's authorized_kb_tiers.
    Raises 403 FORBIDDEN if caller explicitly requests an unauthorized tier.
    """
    if requested_tier is not None:
        if requested_tier not in current_user.authorized_kb_tiers:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: caller lacks access to '{requested_tier}' KB tier",
            )
        return [requested_tier]
    return list(current_user.authorized_kb_tiers)


# ── Knowledge Base Retrieval & Vector Search ─────────────────────────────────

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
    """
    List Knowledge Base article chunks within the caller's organization,
    strictly filtered to the caller's authorized_kb_tiers.
    """
    allowed_tiers = _resolve_allowed_tiers(current_user, access_level)
    if not allowed_tiers:
        return []

    stmt = select(KnowledgeBaseArticle).where(
        KnowledgeBaseArticle.org_id == current_user.org_id,
        KnowledgeBaseArticle.access_level.in_(allowed_tiers),
    )

    if document_id is not None:
        stmt = stmt.where(KnowledgeBaseArticle.document_id == document_id)

    if query and query.strip():
        pattern = f"%{query.strip()}%"
        stmt = stmt.where(
            or_(
                KnowledgeBaseArticle.title.ilike(pattern),
                KnowledgeBaseArticle.content.ilike(pattern),
            )
        )

    stmt = (
        stmt.order_by(
            KnowledgeBaseArticle.document_id.asc(),
            KnowledgeBaseArticle.chunk_index.asc(),
            KnowledgeBaseArticle.created_at.desc(),
        )
        .limit(limit)
        .offset(offset)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


def _to_search_result_item(
    article: KnowledgeBaseArticle,
    similarity_score: Optional[float],
    *,
    is_sibling: bool = False,
) -> KnowledgeBaseSearchResultItem:
    """Serialize a KnowledgeBaseArticle into a canonical search result item."""
    return KnowledgeBaseSearchResultItem(
        id=article.id,
        document_id=article.document_id,
        chunk_index=article.chunk_index,
        title=article.title,
        content=article.content,
        access_level=article.access_level,
        similarity_score=similarity_score,
        is_sibling=is_sibling,
    )


async def _expand_sibling_chunks(
    db: AsyncSession,
    primary_hits: list[tuple[KnowledgeBaseArticle, Optional[float]]],
    org_id: uuid.UUID,
    allowed_tiers: list[str],
    sibling_window: int,
) -> list[KnowledgeBaseSearchResultItem]:
    """
    Optionally expand primary search hits with adjacent chunks [chunk_index - w, chunk_index + w]
    from the same document while strictly preserving tenant and access-tier authorization.
    """
    if sibling_window <= 0 or not primary_hits:
        return [_to_search_result_item(article, score) for article, score in primary_hits]

    range_conditions = [
        and_(
            KnowledgeBaseArticle.document_id == article.document_id,
            KnowledgeBaseArticle.chunk_index >= max(0, article.chunk_index - sibling_window),
            KnowledgeBaseArticle.chunk_index <= article.chunk_index + sibling_window,
        )
        for article, _ in primary_hits
    ]

    sibling_stmt = (
        select(KnowledgeBaseArticle)
        .where(
            KnowledgeBaseArticle.org_id == org_id,
            KnowledgeBaseArticle.access_level.in_(allowed_tiers),
            or_(*range_conditions),
        )
        .order_by(KnowledgeBaseArticle.document_id.asc(), KnowledgeBaseArticle.chunk_index.asc())
    )
    sibling_rows = list((await db.execute(sibling_stmt)).scalars().all())

    primary_scores: dict[uuid.UUID, Optional[float]] = {
        article.id: score for article, score in primary_hits
    }
    by_doc: dict[uuid.UUID, list[KnowledgeBaseArticle]] = {}
    for row in sibling_rows:
        by_doc.setdefault(row.document_id, []).append(row)

    ordered_items: list[KnowledgeBaseSearchResultItem] = []
    emitted_ids: set[uuid.UUID] = set()

    for hit_article, _ in primary_hits:
        min_idx = max(0, hit_article.chunk_index - sibling_window)
        max_idx = hit_article.chunk_index + sibling_window
        for candidate in by_doc.get(hit_article.document_id, []):
            if candidate.id in emitted_ids:
                continue
            if min_idx <= candidate.chunk_index <= max_idx:
                emitted_ids.add(candidate.id)
                is_primary = candidate.id in primary_scores
                ordered_items.append(
                    _to_search_result_item(
                        candidate,
                        primary_scores.get(candidate.id),
                        is_sibling=not is_primary,
                    )
                )

    return ordered_items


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
    """
    Semantic pgvector search (or keyword fallback) matching CONTRACTS.md Section 5 (retrieve_kb).
    Enforces WHERE org_id = caller.org_id AND access_level IN authorized_kb_tiers.
    Supports optional min_similarity filtering and tenant/tier-safe sibling_window expansion.
    """
    allowed_tiers = _resolve_allowed_tiers(current_user, payload.access_level)
    if not allowed_tiers:
        return KnowledgeBaseSearchResponse(results=[])

    filters = [
        KnowledgeBaseArticle.org_id == current_user.org_id,
        KnowledgeBaseArticle.access_level.in_(allowed_tiers),
    ]

    if payload.query and payload.query.strip():
        pattern = f"%{payload.query.strip()}%"
        filters.append(
            or_(
                KnowledgeBaseArticle.title.ilike(pattern),
                KnowledgeBaseArticle.content.ilike(pattern),
            )
        )

    if payload.query_embedding is not None:
        filters.append(KnowledgeBaseArticle.embedding.is_not(None))
        distance_expr = KnowledgeBaseArticle.embedding.cosine_distance(payload.query_embedding)
        similarity_expr = (1.0 - distance_expr).label("similarity_score")
        if payload.min_similarity is not None:
            filters.append((1.0 - distance_expr) >= payload.min_similarity)

        stmt = (
            select(KnowledgeBaseArticle, similarity_expr)
            .where(*filters)
            .order_by(distance_expr.asc())
            .limit(payload.limit)
        )
        rows = (await db.execute(stmt)).all()
        primary_hits: list[tuple[KnowledgeBaseArticle, Optional[float]]] = [
            (article, round(float(score), 6)) for article, score in rows
        ]
    else:
        stmt = (
            select(KnowledgeBaseArticle)
            .where(*filters)
            .order_by(KnowledgeBaseArticle.created_at.desc(), KnowledgeBaseArticle.chunk_index.asc())
            .limit(payload.limit)
        )
        articles = (await db.execute(stmt)).scalars().all()
        primary_hits = [(article, None) for article in articles]

    items = await _expand_sibling_chunks(
        db=db,
        primary_hits=primary_hits,
        org_id=current_user.org_id,
        allowed_tiers=allowed_tiers,
        sibling_window=payload.sibling_window,
    )
    return KnowledgeBaseSearchResponse(results=items)


# ── Knowledge Base Article Administration & Detail ───────────────────────────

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
    """
    Ingest a new Knowledge Base article chunk into the caller's organization.
    Guarded by administrative privileges ('role.manage' or '*').
    """
    article = KnowledgeBaseArticle(
        id=uuid.uuid4(),
        org_id=current_user.org_id,
        document_id=payload.document_id or uuid.uuid4(),
        chunk_index=payload.chunk_index,
        title=payload.title.strip(),
        content=payload.content.strip(),
        access_level=payload.access_level,
        embedding=payload.embedding,
    )
    db.add(article)
    record_audit_log(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        action="kb.create",
        resource_type="knowledge_base_articles",
        resource_id=article.id,
        details={
            "document_id": str(article.document_id),
            "chunk_index": article.chunk_index,
            "access_level": article.access_level,
            "title": article.title,
        },
    )
    await db.commit()
    await db.refresh(article)
    return article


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
    """
    Retrieve a single Knowledge Base article chunk.
    Returns 404 for cross-tenant lookups and 403 if the article tier exceeds caller permissions.
    """
    stmt = select(KnowledgeBaseArticle).where(
        KnowledgeBaseArticle.id == article_id,
        KnowledgeBaseArticle.org_id == current_user.org_id,
    )
    article = (await db.execute(stmt)).scalar_one_or_none()

    if not article:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge base article not found in this organization",
        )

    if article.access_level not in current_user.authorized_kb_tiers:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permission denied: caller lacks access to '{article.access_level}' KB tier",
        )

    return article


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
    """
    Update title, content, visibility tier, or vector embedding of a Knowledge Base chunk.
    Guarded by administrative privileges ('role.manage' or '*').
    """
    stmt = select(KnowledgeBaseArticle).where(
        KnowledgeBaseArticle.id == article_id,
        KnowledgeBaseArticle.org_id == current_user.org_id,
    )
    article = (await db.execute(stmt)).scalar_one_or_none()

    if not article:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge base article not found in this organization",
        )

    if payload.title is not None:
        article.title = payload.title.strip()
    if payload.content is not None:
        article.content = payload.content.strip()
    if payload.access_level is not None:
        article.access_level = payload.access_level
    if payload.embedding is not None:
        article.embedding = payload.embedding

    record_audit_log(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        action="kb.update",
        resource_type="knowledge_base_articles",
        resource_id=article.id,
        details={
            "document_id": str(article.document_id),
            "access_level": article.access_level,
            "updated_fields": sorted(payload.model_fields_set),
        },
    )
    await db.commit()
    await db.refresh(article)
    return article


@router.delete(
    "/documents/{document_id}",
    status_code=status.HTTP_200_OK,
)
async def delete_kb_document(
    document_id: uuid.UUID,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """
    Delete all chunks belonging to a source Knowledge Base document within the caller's org.
    Guarded by administrative privileges ('role.manage' or '*').
    """
    stmt = delete(KnowledgeBaseArticle).where(
        KnowledgeBaseArticle.document_id == document_id,
        KnowledgeBaseArticle.org_id == current_user.org_id,
    )
    result = await db.execute(stmt)
    deleted_count = result.rowcount or 0
    if deleted_count == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge base document not found in this organization",
        )
    record_audit_log(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        action="kb.document_delete",
        resource_type="knowledge_base_articles",
        resource_id=document_id,
        details={"document_id": str(document_id), "chunks_deleted": deleted_count},
    )
    await db.commit()
    return {
        "status": "deleted",
        "document_id": str(document_id),
        "chunks_deleted": deleted_count,
    }


@router.delete(
    "/{article_id}",
    status_code=status.HTTP_200_OK,
)
async def delete_kb_article(
    article_id: uuid.UUID,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """
    Delete a single Knowledge Base article chunk within the caller's organization.
    Guarded by administrative privileges ('role.manage' or '*').
    """
    stmt = select(KnowledgeBaseArticle).where(
        KnowledgeBaseArticle.id == article_id,
        KnowledgeBaseArticle.org_id == current_user.org_id,
    )
    article = (await db.execute(stmt)).scalar_one_or_none()

    if not article:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge base article not found in this organization",
        )

    doc_id = article.document_id
    await db.delete(article)
    record_audit_log(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        action="kb.delete",
        resource_type="knowledge_base_articles",
        resource_id=article_id,
        details={"document_id": str(doc_id)},
    )
    await db.commit()
    return {
        "status": "deleted",
        "article_id": str(article_id),
    }
