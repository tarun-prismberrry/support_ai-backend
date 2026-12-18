"""
Pydantic Schemas Package.
Exports all request/response models.
"""

from app.schemas.audit import AuditLogResponse
from app.schemas.auth import LoginRequest, TokenResponse
from app.schemas.billing import (
    ApproveRefundRequest,
    ApproveRefundResponse,
    InternalRefundRequest,
    InvoiceResponse,
    RefundHistoryItemResponse,
    RefundRequest,
    RefundResponse,
    RejectRefundRequest,
    RejectRefundResponse,
)
from app.schemas.chat import ChatAcceptedResponse, ChatJobStatusResponse, ChatRequest
from app.schemas.pagination import PaginatedResponse
from app.schemas.customer import (
    CustomerCreate,
    CustomerResponse,
    CustomerUpdate,
    CustomerUpdateSelf,
)
from app.schemas.rag import (
    KnowledgeBaseArticleCreate,
    KnowledgeBaseArticleResponse,
    KnowledgeBaseArticleUpdate,
    KnowledgeBaseBatchCreate,
    KnowledgeBaseBatchResponse,
    KnowledgeBaseSearchRequest,
    KnowledgeBaseSearchResponse,
    KnowledgeBaseSearchResultItem,
)
from app.schemas.role import (
    PermissionResponse,
    RoleCreate,
    RoleResponse,
    RoleUpdate,
)
from app.schemas.ticket import (
    TicketCountResponse,
    TicketCreate,
    TicketMessageCreate,
    TicketMessageResponse,
    TicketNoteCreate,
    TicketNoteResponse,
    TicketResponse,
    TicketStatusUpdate,
    TicketSummaryResponse,
)
from app.schemas.user import UserCreate, UserResponse, UserUpdate

__all__ = [
    "AuditLogResponse",
    "PaginatedResponse",
    "LoginRequest",
    "TokenResponse",
    "UserCreate",
    "UserUpdate",
    "UserResponse",
    "CustomerCreate",
    "CustomerUpdate",
    "CustomerUpdateSelf",
    "CustomerResponse",
    "KnowledgeBaseArticleCreate",
    "KnowledgeBaseArticleUpdate",
    "KnowledgeBaseArticleResponse",
    "KnowledgeBaseBatchCreate",
    "KnowledgeBaseBatchResponse",
    "KnowledgeBaseSearchRequest",
    "KnowledgeBaseSearchResultItem",
    "KnowledgeBaseSearchResponse",
    "PermissionResponse",
    "RoleCreate",
    "RoleUpdate",
    "RoleResponse",
    "InvoiceResponse",
    "RefundHistoryItemResponse",
    "ApproveRefundRequest",
    "ApproveRefundResponse",
    "RejectRefundRequest",
    "RejectRefundResponse",
    "RefundRequest",
    "InternalRefundRequest",
    "RefundResponse",
    "TicketCreate",
    "TicketStatusUpdate",
    "TicketResponse",
    "TicketCountResponse",
    "TicketSummaryResponse",
    "TicketMessageCreate",
    "TicketMessageResponse",
    "TicketNoteCreate",
    "TicketNoteResponse",
    "ChatRequest",
    "ChatAcceptedResponse",
    "ChatJobStatusResponse",
]
