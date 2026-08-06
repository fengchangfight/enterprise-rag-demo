"""
Pydantic models for Query API.
"""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: str = "healthy"
    service: str = "query-api"


class QueryFilters(BaseModel):
    classification: list[str] | None = None
    source_type: list[str] | None = None
    date_range: dict[str, str] | None = None


class QueryRequest(BaseModel):
    tenant_id: UUID
    query: str
    pipeline_id: UUID | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    filters: QueryFilters = Field(default_factory=QueryFilters)
    stream: bool = False
    # POC: caller may pass group membership directly; production should
    # derive it from Keycloak JWT claims.
    user_groups: list[str] | None = None


class SourceDocument(BaseModel):
    chunk_id: UUID
    doc_id: UUID
    title: str
    content_snippet: str
    relevance_score: float
    page_number: int | None = None
    source_type: str | None = None
    source_ref: str | None = None


class Citation(BaseModel):
    """A cited source referenced by [Source N] markers in the generated answer."""

    index: int
    chunk_id: UUID
    doc_id: UUID
    title: str
    content_snippet: str
    relevance_score: float
    page_number: int | None = None
    source_type: str | None = None
    source_ref: str | None = None


class QueryResponse(BaseModel):
    query_id: UUID = Field(default_factory=uuid4)
    answer: str
    sources: list[SourceDocument] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class RetrievedChunk(BaseModel):
    chunk_id: UUID
    doc_id: UUID
    content: str
    title: str = ""
    page_number: int | None = None
    classification: str = "internal"
    acl_tags: list[str] = Field(default_factory=list)
    score: float = 0.0


class EvalRequest(BaseModel):
    tenant_id: UUID
    dataset_id: UUID
    pipeline_id: UUID
    description: str = ""
