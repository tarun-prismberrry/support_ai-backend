"""
Knowledge Base & RAG Pydantic Schemas.
Defines request/response contracts for multi-chunk articles and pgvector search.
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AccessLevel = Literal["public", "internal_staff", "admin_only"]
EMBEDDING_DIM = 384


def _validate_vector_embedding(vec: Optional[list[float]]) -> Optional[list[float]]:
    """Ensure embedding contains finite floats and is non-zero for cosine distance."""
    if vec is None:
        return None
    if len(vec) != EMBEDDING_DIM:
        raise ValueError(f"Embedding must have exactly {EMBEDDING_DIM} dimensions")
    if not all(math.isfinite(x) for x in vec):
        raise ValueError("Embedding must contain only finite float values")
    if not any(x != 0.0 for x in vec):
        raise ValueError("Embedding cannot be an all-zero vector")
    return vec


class KnowledgeBaseArticleCreate(BaseModel):
    """Payload for ingesting a Knowledge Base article chunk."""

    title: str = Field(..., min_length=2, max_length=255, description="Article title")
    content: str = Field(..., min_length=1, description="Markdown or plain-text chunk content")
    access_level: AccessLevel = Field(
        default="public",
        description="RBAC visibility tier: public, internal_staff, or admin_only",
    )
    document_id: Optional[uuid.UUID] = Field(
        None,
        description="Parent document UUID grouping multi-chunk articles (auto-generated if omitted)",
    )
    chunk_index: int = Field(default=0, ge=0, description="Zero-based chunk offset within document")
    embedding: Optional[list[float]] = Field(
        None,
        description=f"Optional {EMBEDDING_DIM}-dimensional dense vector (all-MiniLM-L6-v2)",
    )

    @field_validator("embedding")
    @classmethod
    def check_embedding(cls, v: Optional[list[float]]) -> Optional[list[float]]:
        return _validate_vector_embedding(v)


class KnowledgeBaseBatchCreate(BaseModel):
    """Payload for atomically ingesting multiple chunks of a Knowledge Base document."""

    document_id: Optional[uuid.UUID] = Field(
        None,
        description="Shared parent document UUID for chunks omitting document_id (auto-generated if omitted)",
    )
    chunks: list[KnowledgeBaseArticleCreate] = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Ordered list of article chunks to ingest atomically (1 to 100 per request)",
    )

    @model_validator(mode="after")
    def validate_unique_chunk_indices(self) -> KnowledgeBaseBatchCreate:
        fallback_doc_id = self.document_id or uuid.UUID(int=0)
        seen: set[tuple[uuid.UUID, int]] = set()
        for chunk in self.chunks:
            key = (chunk.document_id or fallback_doc_id, chunk.chunk_index)
            if key in seen:
                raise ValueError(f"Duplicate chunk_index {chunk.chunk_index} for document in batch")
            seen.add(key)
        return self


class KnowledgeBaseBatchResponse(BaseModel):
    """Result of atomic multi-chunk Knowledge Base ingestion."""

    document_id: uuid.UUID
    chunks_created: int
    articles: list[KnowledgeBaseArticleResponse]


class KnowledgeBaseArticleUpdate(BaseModel):
    """Payload for updating an existing Knowledge Base chunk."""

    title: Optional[str] = Field(None, min_length=2, max_length=255)
    content: Optional[str] = Field(None, min_length=1)
    access_level: Optional[AccessLevel] = None
    embedding: Optional[list[float]] = None

    @field_validator("embedding")
    @classmethod
    def check_embedding(cls, v: Optional[list[float]]) -> Optional[list[float]]:
        return _validate_vector_embedding(v)


class KnowledgeBaseArticleResponse(BaseModel):
    """Serialized Knowledge Base article chunk representation."""

    id: uuid.UUID
    org_id: uuid.UUID
    document_id: uuid.UUID
    chunk_index: int
    title: str
    content: str
    access_level: str
    has_embedding: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="before")
    @classmethod
    def resolve_orm_fields(cls, data: Any) -> Any:
        """Compute has_embedding without exposing raw 384-dim float arrays on list/detail views."""
        if hasattr(data, "__table__"):
            return {
                "id": data.id,
                "org_id": data.org_id,
                "document_id": data.document_id,
                "chunk_index": data.chunk_index,
                "title": data.title,
                "content": data.content,
                "access_level": data.access_level,
                "has_embedding": data.embedding is not None,
                "created_at": data.created_at,
            }
        return data


class KnowledgeBaseSearchRequest(BaseModel):
    """Semantic vector and/or keyword search query for Knowledge Base retrieval."""

    query: Optional[str] = Field(
        None,
        min_length=1,
        max_length=500,
        description="Optional keyword query for text matching or hybrid filtering",
    )
    query_embedding: Optional[list[float]] = Field(
        None,
        description=f"Optional {EMBEDDING_DIM}-dimensional query vector for cosine similarity ranking",
    )
    access_level: Optional[AccessLevel] = Field(
        None,
        description="Optional tier filter (must still fall within caller's authorized_kb_tiers)",
    )
    limit: int = Field(default=5, ge=1, le=50, description="Maximum number of primary chunks to return")
    min_similarity: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Optional minimum cosine similarity threshold in [0.0, 1.0] (disabled by default)",
    )
    sibling_window: int = Field(
        default=0,
        ge=0,
        le=3,
        description="Optional prev/next chunk expansion window around matched hits (0 disables expansion)",
    )

    @field_validator("query_embedding")
    @classmethod
    def check_query_embedding(cls, v: Optional[list[float]]) -> Optional[list[float]]:
        return _validate_vector_embedding(v)

    @model_validator(mode="after")
    def require_query_or_embedding(self) -> KnowledgeBaseSearchRequest:
        has_text = bool(self.query and self.query.strip())
        if not has_text and self.query_embedding is None:
            raise ValueError("Provide at least one of 'query' or 'query_embedding'")
        if self.min_similarity is not None and self.query_embedding is None:
            raise ValueError("'min_similarity' requires 'query_embedding'")
        return self


class KnowledgeBaseSearchResultItem(BaseModel):
    """Canonical retrieve_kb search result chunk (CONTRACTS.md Section 5)."""

    id: uuid.UUID
    document_id: uuid.UUID
    chunk_index: int
    title: str
    content: str
    access_level: str
    similarity_score: Optional[float] = Field(
        None,
        description="Cosine similarity score in [-1, 1] when query_embedding is provided",
    )
    is_sibling: bool = Field(
        default=False,
        description="True when chunk was included via sibling_window expansion rather than primary match",
    )


class KnowledgeBaseSearchResponse(BaseModel):
    """Top-level retrieve_kb search response envelope."""

    results: list[KnowledgeBaseSearchResultItem]


class RagIngestionJobResponse(BaseModel):
    """Response returned when enqueuing or polling a RAG PDF ingestion job."""

    job_id: uuid.UUID
    document_id: Optional[uuid.UUID] = None
    org_id: uuid.UUID
    status: str
    access_level: Optional[AccessLevel] = None
    title: Optional[str] = None
    chunks_created: Optional[int] = None
    error_message: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class RagJobStatusResponse(RagIngestionJobResponse):
    """Polling response for an asynchronous RAG PDF ingestion job."""


class RagDocumentStatusResponse(BaseModel):
    """Metadata and ingestion status for a RAG-managed document."""

    document_id: uuid.UUID
    org_id: uuid.UUID
    title: str
    access_level: AccessLevel
    status: str
    chunk_count: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class RagDeleteDocumentResponse(BaseModel):
    """Response returned after delegating KB document deletion to RAG."""

    status: str
    document_id: uuid.UUID
    chunks_deleted: int = 0


class RagServiceHealthResponse(BaseModel):
    """Status of Backend's connection to the external RAG microservice."""

    configured: bool
    mode: Literal["external_rag", "local_db"]
    healthy: bool
    status: Literal["ready", "unavailable", "local_only"]
    latency_ms: Optional[float] = None
    detail: Optional[str] = None
