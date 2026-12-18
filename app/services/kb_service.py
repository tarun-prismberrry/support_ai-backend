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
from app.core.pagination import (
    CursorValidationError,
    SortColumnSpec,
    canonicalize_filters,
    compute_filter_hash,
    compute_scope_hash,
    decode_and_verify_cursor,
    paginate_keyset_query,
    resolve_page_size,
    validate_sort_order,
)
from app.models.rag import KnowledgeBaseArticle
from app.schemas.pagination import PaginatedResponse
from app.schemas.rag import (
    AccessLevel,
    KnowledgeBaseArticleCreate,
    KnowledgeBaseArticleResponse,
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


KB_ARTICLE_SORT_SPECS: dict[str, list[SortColumnSpec]] = {
    "chunk_index_asc": [
        SortColumnSpec(KnowledgeBaseArticle.document_id, descending=False, kind="uuid"),
        SortColumnSpec(KnowledgeBaseArticle.chunk_index, descending=False, kind="int"),
        SortColumnSpec(KnowledgeBaseArticle.id, descending=False, kind="uuid"),
    ],
    "created_at_desc": [
        SortColumnSpec(KnowledgeBaseArticle.created_at, descending=True, kind="datetime"),
        SortColumnSpec(KnowledgeBaseArticle.id, descending=True, kind="uuid"),
    ],
    "created_at_asc": [
        SortColumnSpec(KnowledgeBaseArticle.created_at, descending=False, kind="datetime"),
        SortColumnSpec(KnowledgeBaseArticle.id, descending=False, kind="uuid"),
    ],
}


async def list_articles(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    authorized_kb_tiers: list[str],
    query: Optional[str] = None,
    access_level: Optional[AccessLevel] = None,
    document_id: Optional[uuid.UUID] = None,
    sort_order: str = "chunk_index_asc",
    cursor: Optional[str] = None,
    page_size: Optional[int] = None,
    limit: Optional[int] = None,
    include_total: bool = True,
) -> PaginatedResponse[KnowledgeBaseArticleResponse]:
    """List Knowledge Base article chunks with cursor-based keyset pagination."""
    effective_page_size = resolve_page_size(page_size, limit=limit)
    validated_sort = validate_sort_order(sort_order, KB_ARTICLE_SORT_SPECS)
    sort_specs = KB_ARTICLE_SORT_SPECS[validated_sort]

    allowed_tiers = resolve_allowed_tiers(authorized_kb_tiers, access_level)
    applied_filters = canonicalize_filters(
        {
            "query": query,
            "access_level": access_level,
            "document_id": document_id,
        }
    )
    scope_hash = compute_scope_hash(
        org_id=org_id,
        user_id=user_id,
        scope_tags=authorized_kb_tiers,
    )
    if not allowed_tiers:
        if cursor:
            try:
                decode_and_verify_cursor(
                    cursor,
                    expected_resource="kb_articles",
                    org_id=org_id,
                    user_id=user_id,
                    expected_scope_hash=scope_hash,
                    expected_sort_order=validated_sort,
                    expected_filter_hash=compute_filter_hash(applied_filters),
                    specs=sort_specs,
                )
            except CursorValidationError as exc:
                raise exc.to_http_exception() from exc
        return PaginatedResponse(
            items=[],
            total_count=0,
            page_size=effective_page_size,
            returned_count=0,
            has_next=False,
            has_previous=False,
            next_cursor=None,
            previous_cursor=None,
            applied_filters=applied_filters,
            sort_order=validated_sort,
        )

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

    def _extract_keys(row: KnowledgeBaseArticle) -> list[Any]:
        if validated_sort == "chunk_index_asc":
            return [row.document_id, row.chunk_index, row.id]
        return [row.created_at, row.id]

    return await paginate_keyset_query(
        db=db,
        base_stmt=stmt,
        resource="kb_articles",
        org_id=org_id,
        user_id=user_id,
        scope_hash=scope_hash,
        sort_order=validated_sort,
        sort_specs=sort_specs,
        applied_filters=applied_filters,
        page_size=effective_page_size,
        cursor=cursor,
        include_total=include_total,
        key_extractor=_extract_keys,
        item_serializer=lambda row: KnowledgeBaseArticleResponse.model_validate(row),
    )


async def list_documents(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    authorized_kb_tiers: list[str],
    access_level: Optional[AccessLevel] = None,
    query: Optional[str] = None,
    sort_order: str = "updated_at_desc",
    cursor: Optional[str] = None,
    page_size: Optional[int] = None,
    limit: Optional[int] = None,
    include_total: bool = True,
) -> PaginatedResponse[RagDocumentStatusResponse]:
    """Summarize and paginate Knowledge Base parent documents stored locally in support_ai_db."""
    effective_page_size = resolve_page_size(page_size, limit=limit)
    allowed_tiers = resolve_allowed_tiers(authorized_kb_tiers, access_level)
    applied_filters = canonicalize_filters({"access_level": access_level, "query": query})

    base_group = select(
        KnowledgeBaseArticle.document_id.label("document_id"),
        KnowledgeBaseArticle.org_id.label("org_id"),
        func.min(KnowledgeBaseArticle.title).label("title"),
        func.min(KnowledgeBaseArticle.access_level).label("access_level"),
        func.count(KnowledgeBaseArticle.id).label("chunk_count"),
        func.min(KnowledgeBaseArticle.created_at).label("created_at"),
        func.max(KnowledgeBaseArticle.created_at).label("updated_at"),
    ).where(
        KnowledgeBaseArticle.org_id == org_id,
        KnowledgeBaseArticle.access_level.in_(allowed_tiers or ["__none__"]),
    )
    if query and query.strip():
        pattern = f"%{query.strip()}%"
        base_group = base_group.where(KnowledgeBaseArticle.title.ilike(pattern))

    doc_sub = base_group.group_by(
        KnowledgeBaseArticle.document_id, KnowledgeBaseArticle.org_id
    ).subquery()

    sort_specs_map: dict[str, list[SortColumnSpec]] = {
        "updated_at_desc": [
            SortColumnSpec(doc_sub.c.updated_at, descending=True, kind="datetime"),
            SortColumnSpec(doc_sub.c.document_id, descending=True, kind="uuid"),
        ],
        "updated_at_asc": [
            SortColumnSpec(doc_sub.c.updated_at, descending=False, kind="datetime"),
            SortColumnSpec(doc_sub.c.document_id, descending=False, kind="uuid"),
        ],
        "title_asc": [
            SortColumnSpec(doc_sub.c.title, descending=False, kind="str"),
            SortColumnSpec(doc_sub.c.document_id, descending=False, kind="uuid"),
        ],
    }
    validated_sort = validate_sort_order(sort_order, sort_specs_map)
    sort_specs = sort_specs_map[validated_sort]

    scope_hash = compute_scope_hash(
        org_id=org_id,
        user_id=user_id,
        scope_tags=authorized_kb_tiers,
    )
    if not allowed_tiers:
        if cursor:
            try:
                decode_and_verify_cursor(
                    cursor,
                    expected_resource="kb_documents",
                    org_id=org_id,
                    user_id=user_id,
                    expected_scope_hash=scope_hash,
                    expected_sort_order=validated_sort,
                    expected_filter_hash=compute_filter_hash(applied_filters),
                    specs=sort_specs,
                )
            except CursorValidationError as exc:
                raise exc.to_http_exception() from exc
        return PaginatedResponse(
            items=[],
            total_count=0,
            page_size=effective_page_size,
            returned_count=0,
            has_next=False,
            has_previous=False,
            next_cursor=None,
            previous_cursor=None,
            applied_filters=applied_filters,
            sort_order=validated_sort,
        )

    stmt = select(doc_sub)

    def _extract_doc_keys(row: Any) -> list[Any]:
        if validated_sort == "title_asc":
            return [row.title, row.document_id]
        return [row.updated_at, row.document_id]

    return await paginate_keyset_query(
        db=db,
        base_stmt=stmt,
        count_stmt=select(func.count()).select_from(doc_sub),
        resource="kb_documents",
        org_id=org_id,
        user_id=user_id,
        scope_hash=scope_hash,
        sort_order=validated_sort,
        sort_specs=sort_specs,
        applied_filters=applied_filters,
        page_size=effective_page_size,
        cursor=cursor,
        include_total=include_total,
        key_extractor=_extract_doc_keys,
        item_serializer=lambda r: RagDocumentStatusResponse(
            document_id=r.document_id,
            org_id=r.org_id,
            title=r.title,
            access_level=r.access_level,
            status="completed",
            chunk_count=int(r.chunk_count),
            created_at=r.created_at,
            updated_at=r.updated_at,
        ),
        tuple_rows=True,
    )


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
