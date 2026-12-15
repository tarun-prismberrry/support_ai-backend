"""
Knowledge Base & Semantic RAG Service Layer.
Encapsulates tenant-isolated chunk ingestion, batch writes, pgvector search,
sibling-chunk expansion, and immutable audit logging independently of FastAPI HTTP transport.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_log
from app.models.rag import KnowledgeBaseArticle
from app.schemas.rag import (
    AccessLevel,
    KnowledgeBaseArticleCreate,
    KnowledgeBaseArticleUpdate,
    KnowledgeBaseBatchCreate,
    KnowledgeBaseSearchRequest,
    KnowledgeBaseSearchResponse,
    KnowledgeBaseSearchResultItem,
    RagDocumentStatusResponse,
)


def resolve_allowed_tiers(
    authorized_kb_tiers: list[str],
    requested_tier: Optional[AccessLevel],
) -> list[str]:
    """
    Validate optional tier filter against caller's authorized_kb_tiers.
    Raises PermissionError if caller explicitly requests an unauthorized tier.
    """
    if requested_tier is not None:
        if requested_tier not in authorized_kb_tiers:
            raise PermissionError(f"Permission denied: caller lacks access to '{requested_tier}' KB tier")
        return [requested_tier]
    return list(authorized_kb_tiers)


def _build_article(
    *,
    org_id: uuid.UUID,
    payload: KnowledgeBaseArticleCreate,
    default_document_id: Optional[uuid.UUID] = None,
) -> KnowledgeBaseArticle:
    """Construct a KnowledgeBaseArticle ORM instance from a validated create payload."""
    return KnowledgeBaseArticle(
        id=uuid.uuid4(),
        org_id=org_id,
        document_id=payload.document_id or default_document_id or uuid.uuid4(),
        chunk_index=payload.chunk_index,
        title=payload.title.strip(),
        content=payload.content.strip(),
        access_level=payload.access_level,
        embedding=payload.embedding,
    )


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


async def list_articles(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    authorized_kb_tiers: list[str],
    query: Optional[str] = None,
    access_level: Optional[AccessLevel] = None,
    document_id: Optional[uuid.UUID] = None,
    limit: int = 20,
    offset: int = 0,
) -> list[KnowledgeBaseArticle]:
    """List Knowledge Base article chunks scoped to org_id and authorized_kb_tiers."""
    allowed_tiers = resolve_allowed_tiers(authorized_kb_tiers, access_level)
    if not allowed_tiers:
        return []

    stmt = select(KnowledgeBaseArticle).where(
        KnowledgeBaseArticle.org_id == org_id,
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
    return list((await db.execute(stmt)).scalars().all())


async def list_documents(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    authorized_kb_tiers: list[str],
    access_level: Optional[AccessLevel] = None,
    limit: int = 50,
    offset: int = 0,
) -> list[RagDocumentStatusResponse]:
    """Summarize Knowledge Base parent documents stored locally in support_ai_db."""
    allowed_tiers = resolve_allowed_tiers(authorized_kb_tiers, access_level)
    if not allowed_tiers:
        return []

    stmt = (
        select(
            KnowledgeBaseArticle.document_id,
            KnowledgeBaseArticle.org_id,
            func.min(KnowledgeBaseArticle.title).label("title"),
            func.min(KnowledgeBaseArticle.access_level).label("access_level"),
            func.count(KnowledgeBaseArticle.id).label("chunk_count"),
            func.min(KnowledgeBaseArticle.created_at).label("created_at"),
            func.max(KnowledgeBaseArticle.created_at).label("updated_at"),
        )
        .where(
            KnowledgeBaseArticle.org_id == org_id,
            KnowledgeBaseArticle.access_level.in_(allowed_tiers),
        )
        .group_by(KnowledgeBaseArticle.document_id, KnowledgeBaseArticle.org_id)
        .order_by(func.max(KnowledgeBaseArticle.created_at).desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await db.execute(stmt)).all()
    return [
        RagDocumentStatusResponse(
            document_id=r.document_id,
            org_id=r.org_id,
            title=r.title,
            access_level=r.access_level,
            status="completed",
            chunk_count=int(r.chunk_count),
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in rows
    ]


async def get_document(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    authorized_kb_tiers: list[str],
    document_id: uuid.UUID,
) -> RagDocumentStatusResponse:
    """Summarize one Knowledge Base document in support_ai_db enforcing tier access."""
    stmt = (
        select(
            KnowledgeBaseArticle.document_id,
            KnowledgeBaseArticle.org_id,
            func.min(KnowledgeBaseArticle.title).label("title"),
            func.min(KnowledgeBaseArticle.access_level).label("access_level"),
            func.count(KnowledgeBaseArticle.id).label("chunk_count"),
            func.min(KnowledgeBaseArticle.created_at).label("created_at"),
            func.max(KnowledgeBaseArticle.created_at).label("updated_at"),
        )
        .where(
            KnowledgeBaseArticle.org_id == org_id,
            KnowledgeBaseArticle.document_id == document_id,
        )
        .group_by(KnowledgeBaseArticle.document_id, KnowledgeBaseArticle.org_id)
    )
    row = (await db.execute(stmt)).one_or_none()
    if row is None:
        raise LookupError("Knowledge base document not found in this organization")
    if row.access_level not in authorized_kb_tiers:
        raise PermissionError(f"Permission denied: caller lacks access to '{row.access_level}' KB tier")
    return RagDocumentStatusResponse(
        document_id=row.document_id,
        org_id=row.org_id,
        title=row.title,
        access_level=row.access_level,
        status="completed",
        chunk_count=int(row.chunk_count),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def search_articles(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    authorized_kb_tiers: list[str],
    payload: KnowledgeBaseSearchRequest,
) -> KnowledgeBaseSearchResponse:
    """Execute exact cosine pgvector search (or keyword fallback) with optional min_similarity & sibling expansion."""
    allowed_tiers = resolve_allowed_tiers(authorized_kb_tiers, payload.access_level)
    if not allowed_tiers:
        return KnowledgeBaseSearchResponse(results=[])

    filters = [
        KnowledgeBaseArticle.org_id == org_id,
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
        org_id=org_id,
        allowed_tiers=allowed_tiers,
        sibling_window=payload.sibling_window,
    )
    return KnowledgeBaseSearchResponse(results=items)


async def create_article(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: Optional[uuid.UUID],
    payload: KnowledgeBaseArticleCreate,
) -> KnowledgeBaseArticle:
    """Ingest a single Knowledge Base chunk and record an immutable audit log."""
    article = _build_article(org_id=org_id, payload=payload)
    db.add(article)
    record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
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


async def create_articles_batch(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: Optional[uuid.UUID],
    payload: KnowledgeBaseBatchCreate,
) -> tuple[uuid.UUID, list[KnowledgeBaseArticle]]:
    """Atomically ingest a batch of Knowledge Base chunks and emit a single audit entry."""
    shared_document_id = payload.document_id or uuid.uuid4()
    articles = [
        _build_article(
            org_id=org_id,
            payload=chunk_payload,
            default_document_id=shared_document_id,
        )
        for chunk_payload in payload.chunks
    ]
    db.add_all(articles)
    record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
        action="kb.batch_create",
        resource_type="knowledge_base_articles",
        resource_id=shared_document_id,
        details={
            "document_id": str(shared_document_id),
            "chunks_created": len(articles),
            "access_levels": sorted({a.access_level for a in articles}),
        },
    )
    await db.commit()
    for article in articles:
        await db.refresh(article)
    return shared_document_id, articles


async def get_article(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    authorized_kb_tiers: list[str],
    article_id: uuid.UUID,
) -> KnowledgeBaseArticle:
    """Fetch a single KB chunk, enforcing tenant barrier (LookupError) and tier access (PermissionError)."""
    stmt = select(KnowledgeBaseArticle).where(
        KnowledgeBaseArticle.id == article_id,
        KnowledgeBaseArticle.org_id == org_id,
    )
    article = (await db.execute(stmt)).scalar_one_or_none()
    if not article:
        raise LookupError("Knowledge base article not found in this organization")
    if article.access_level not in authorized_kb_tiers:
        raise PermissionError(f"Permission denied: caller lacks access to '{article.access_level}' KB tier")
    return article


async def update_article(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: Optional[uuid.UUID],
    article_id: uuid.UUID,
    payload: KnowledgeBaseArticleUpdate,
) -> KnowledgeBaseArticle:
    """Update a Knowledge Base chunk and record an audit log entry."""
    stmt = select(KnowledgeBaseArticle).where(
        KnowledgeBaseArticle.id == article_id,
        KnowledgeBaseArticle.org_id == org_id,
    )
    article = (await db.execute(stmt)).scalar_one_or_none()
    if not article:
        raise LookupError("Knowledge base article not found in this organization")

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
        org_id=org_id,
        actor_id=actor_id,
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


async def delete_document(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: Optional[uuid.UUID],
    document_id: uuid.UUID,
) -> dict[str, Any]:
    """Delete all chunks of a parent document within org_id and log the deletion."""
    stmt = delete(KnowledgeBaseArticle).where(
        KnowledgeBaseArticle.document_id == document_id,
        KnowledgeBaseArticle.org_id == org_id,
    )
    result = await db.execute(stmt)
    deleted_count = result.rowcount or 0
    if deleted_count == 0:
        raise LookupError("Knowledge base document not found in this organization")

    record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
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


async def delete_article(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: Optional[uuid.UUID],
    article_id: uuid.UUID,
) -> dict[str, Any]:
    """Delete a single Knowledge Base chunk within org_id and log the deletion."""
    stmt = select(KnowledgeBaseArticle).where(
        KnowledgeBaseArticle.id == article_id,
        KnowledgeBaseArticle.org_id == org_id,
    )
    article = (await db.execute(stmt)).scalar_one_or_none()
    if not article:
        raise LookupError("Knowledge base article not found in this organization")

    doc_id = article.document_id
    await db.delete(article)
    record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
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
