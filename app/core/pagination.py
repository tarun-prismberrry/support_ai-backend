"""
Reusable Cursor-Based Keyset Pagination & Integrity-Protected Cursor Utilities.

Provides:
- Opaque HMAC-SHA256 signed cursor encoding and validation scoped to resource,
  tenant (`org_id`), authenticated user (`user_id`), RBAC scope hash, filters, and sort.
- Configurable default/max page sizing (`DEFAULT_PAGE_SIZE=10`, `MAX_PAGE_SIZE=50`).
- Short-TTL Redis exact count caching + bounded PostgreSQL `statement_timeout`
  savepoint protection so slow counts gracefully yield `total_count=None`.
- Generic keyset tuple (`(created_at, id)` / composite key) pagination for SQLAlchemy 2.0.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional, Sequence, TypeVar

import sqlalchemy as sa
from fastapi import HTTPException, status
from sqlalchemy import Select, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import UserContext
from app.core.redis import get_redis_client
from app.schemas.pagination import PaginatedResponse

logger = logging.getLogger(__name__)

RowT = TypeVar("RowT")


@dataclass(frozen=True)
class SortColumnSpec:
    """Single deterministic sort column definition."""

    column: Any
    descending: bool = True
    kind: str = "datetime"  # datetime | uuid | int | float | decimal | str


class CursorValidationError(Exception):
    """Raised when a pagination cursor fails integrity, expiration, filter, or scope checks."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    def to_http_exception(self) -> HTTPException:
        return HTTPException(
            status_code=self.status_code,
            detail={"code": self.code, "message": self.message},
        )


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))


def _get_cursor_signing_key() -> bytes:
    settings = get_settings()
    secret = (settings.INTERNAL_SERVICE_KEY or "").strip()
    if not secret:
        if settings.ENVIRONMENT == "production":
            raise RuntimeError("INTERNAL_SERVICE_KEY must be configured in production")
        secret = "dev-internal-service-key-change-in-production"
    return hashlib.sha256(f"pagination-cursor-v1:{secret}".encode("utf-8")).digest()


def resolve_page_size(
    page_size: Optional[int] = None,
    *,
    limit: Optional[int] = None,
    default_size: Optional[int] = None,
    max_size: Optional[int] = None,
) -> int:
    """
    Resolve effective page size (`page_size` or legacy `limit` alias) and enforce configured bounds.
    """
    settings = get_settings()
    effective_default = default_size or settings.DEFAULT_PAGE_SIZE
    effective_max = max_size or settings.MAX_PAGE_SIZE

    if page_size is not None and limit is not None and page_size != limit:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "VALIDATION_ERROR",
                "message": "Provide either 'page_size' or 'limit', or matching values for both.",
            },
        )

    chosen = page_size if page_size is not None else limit
    if chosen is None:
        chosen = effective_default

    if chosen < 1 or chosen > effective_max:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "VALIDATION_ERROR",
                "message": f"page_size must be between 1 and {effective_max}.",
            },
        )
    return int(chosen)


def validate_sort_order(sort_order: str, allowed_sorts: dict[str, list[SortColumnSpec]]) -> str:
    """Validate requested sort_order against explicit per-resource allowlist."""
    normalized = (sort_order or "").strip()
    if normalized not in allowed_sorts:
        allowed = ", ".join(sorted(allowed_sorts.keys()))
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "VALIDATION_ERROR",
                "message": f"Unsupported sort_order '{normalized}'. Allowed values: {allowed}",
            },
        )
    return normalized


def _normalize_filter_value(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (list, tuple, set)):
        return sorted(str(v) for v in value if v is not None)
    if isinstance(value, str):
        return value.strip()
    return value


def canonicalize_filters(raw_filters: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Produce sorted JSON-safe filter dict omitting None or blank string values."""
    if not raw_filters:
        return {}
    cleaned: dict[str, Any] = {}
    for key in sorted(raw_filters.keys()):
        val = raw_filters[key]
        if val is None:
            continue
        if isinstance(val, str) and not val.strip():
            continue
        if isinstance(val, (list, tuple, set)) and len(val) == 0:
            continue
        cleaned[key] = _normalize_filter_value(val)
    return cleaned


def compute_filter_hash(applied_filters: dict[str, Any]) -> str:
    """Compute canonical 16-hex SHA-256 fingerprint of active filters."""
    canonical_json = json.dumps(
        canonicalize_filters(applied_filters),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()[:16]


def compute_scope_hash(
    *,
    org_id: uuid.UUID | str,
    user_id: uuid.UUID | str,
    customer_id: Optional[uuid.UUID | str] = None,
    permissions: Sequence[str] = (),
    scope_tags: Sequence[str] = (),
) -> str:
    """
    Compute canonical authorization scope hash for cursor & count cache isolation.

    Binds caller tenant, identity, customer binding, sorted effective permissions,
    and any resource-specific scope modifiers (such as authorized KB tiers).
    Any role revocation or scope downgrade changes this hash and invalidates prior cursors.
    """
    payload = {
        "o": str(org_id),
        "u": str(user_id),
        "c": str(customer_id) if customer_id else "",
        "p": sorted({str(p) for p in permissions if p}),
        "x": sorted({str(tag) for tag in scope_tags if tag}),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def build_user_scope_hash(
    current_user: UserContext,
    *,
    relevant_permissions: Optional[Sequence[str]] = None,
    extra_tags: Sequence[str] = (),
) -> str:
    """Build scope hash from live UserContext permissions/customer/KB-tier claims."""
    if "*" in current_user.permissions:
        perms = ["*"]
    elif relevant_permissions is not None:
        perms = [p for p in relevant_permissions if p in current_user.permissions]
    else:
        perms = list(current_user.permissions)
    return compute_scope_hash(
        org_id=current_user.org_id,
        user_id=current_user.user_id,
        customer_id=current_user.customer_id,
        permissions=perms,
        scope_tags=extra_tags,
    )


def _serialize_cursor_key(value: Any, kind: str) -> Any:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if kind in {"int", "float"} and value is not None:
        return int(value) if kind == "int" else float(value)
    return str(value) if value is not None else ""


def _deserialize_cursor_key(raw: Any, kind: str) -> Any:
    try:
        if kind == "datetime":
            dt = datetime.fromisoformat(str(raw))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        if kind == "uuid":
            return uuid.UUID(str(raw))
        if kind == "decimal":
            return Decimal(str(raw))
        if kind == "int":
            return int(raw)
        if kind == "float":
            return float(raw)
        return str(raw)
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Malformed cursor key value.",
        ) from exc


def encode_cursor(
    *,
    resource: str,
    org_id: uuid.UUID | str,
    user_id: uuid.UUID | str,
    scope_hash: str,
    direction: str,
    keys: Sequence[Any],
    specs: Sequence[SortColumnSpec],
    sort_order: str,
    filter_hash: str,
    total_count: Optional[int] = None,
    ttl_seconds: Optional[int] = None,
) -> str:
    """Create an opaque HMAC-SHA256 signed pagination cursor."""
    settings = get_settings()
    ttl = ttl_seconds if ttl_seconds is not None else settings.PAGINATION_CURSOR_TTL_SECONDS
    payload = {
        "v": 1,
        "res": resource,
        "org": str(org_id),
        "usr": str(user_id),
        "scp": scope_hash,
        "dir": direction,
        "k": [_serialize_cursor_key(val, spec.kind) for val, spec in zip(keys, specs)],
        "ord": sort_order,
        "fhash": filter_hash,
        "tc": total_count,
        "exp": int(time.time()) + int(ttl),
    }
    raw_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = hmac.new(_get_cursor_signing_key(), raw_bytes, hashlib.sha256).digest()
    return f"{_b64url_encode(raw_bytes)}.{_b64url_encode(sig)}"


def decode_and_verify_cursor(
    token: str,
    *,
    expected_resource: str,
    org_id: uuid.UUID | str,
    user_id: uuid.UUID | str,
    expected_scope_hash: str,
    expected_sort_order: str,
    expected_filter_hash: str,
    specs: Sequence[SortColumnSpec],
) -> tuple[str, list[Any], Optional[int]]:
    """
    Verify cursor HMAC signature, expiration, tenant/user/RBAC scope, resource, sort, and filters.
    Returns `(direction, deserialized_key_values, cached_total_count)`.
    """
    raw_token = (token or "").strip()
    if "." not in raw_token or len(raw_token) > 4096:
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Malformed pagination cursor.",
        )

    payload_b64, sig_b64 = raw_token.split(".", 1)
    try:
        raw_bytes = _b64url_decode(payload_b64)
        provided_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Malformed pagination cursor encoding.",
        ) from exc

    expected_sig = hmac.new(_get_cursor_signing_key(), raw_bytes, hashlib.sha256).digest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Invalid pagination cursor signature.",
        )

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Corrupted pagination cursor payload.",
        ) from exc

    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Unsupported pagination cursor version.",
        )

    exp = payload.get("exp")
    if not isinstance(exp, int) or exp < int(time.time()):
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "EXPIRED_CURSOR",
            "Pagination cursor has expired. Please refresh from page 1.",
        )

    if str(payload.get("org", "")) != str(org_id):
        raise CursorValidationError(
            status.HTTP_403_FORBIDDEN,
            "FORBIDDEN",
            "Pagination cursor does not belong to your organization.",
        )

    if str(payload.get("usr", "")) != str(user_id):
        raise CursorValidationError(
            status.HTTP_403_FORBIDDEN,
            "FORBIDDEN",
            "Pagination cursor does not belong to your authenticated user session.",
        )

    if str(payload.get("scp", "")) != str(expected_scope_hash):
        raise CursorValidationError(
            status.HTTP_403_FORBIDDEN,
            "FORBIDDEN",
            "Permissions or access scope changed since cursor creation. Please refresh.",
        )

    if str(payload.get("res", "")) != str(expected_resource):
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Pagination cursor cannot be used for this resource.",
        )

    if str(payload.get("ord", "")) != str(expected_sort_order):
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Sort order changed; reset pagination when changing sort order.",
        )

    if str(payload.get("fhash", "")) != str(expected_filter_hash):
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Filters changed; reset pagination when changing search filters.",
        )

    direction = payload.get("dir")
    if direction not in ("next", "prev"):
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Invalid pagination cursor direction.",
        )

    raw_keys = payload.get("k")
    if not isinstance(raw_keys, list) or len(raw_keys) != len(specs):
        raise CursorValidationError(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_CURSOR",
            "Invalid pagination cursor key structure.",
        )

    deserialized_keys = [
        _deserialize_cursor_key(raw_val, spec.kind)
        for raw_val, spec in zip(raw_keys, specs)
    ]
    cached_total = payload.get("tc")
    if cached_total is not None and not isinstance(cached_total, int):
        cached_total = None
    return direction, deserialized_keys, cached_total


def _build_keyset_predicate(
    specs: Sequence[SortColumnSpec],
    key_values: Sequence[Any],
    *,
    reverse: bool = False,
) -> Any:
    """
    Build deterministic keyset comparison predicate.

    Uses PostgreSQL tuple comparison (`ROW(col1, col2) < ROW(v1, v2)`) whenever all
    sort columns share the same direction so B-tree composite indexes use an optimal
    single Index Cond, falling back to lexicographic OR predicates for mixed sorts.
    """
    effective_desc = [not spec.descending if reverse else spec.descending for spec in specs]
    if len(set(effective_desc)) == 1:
        cols = [spec.column for spec in specs]
        vals = list(key_values)
        if effective_desc[0]:
            return sa.tuple_(*cols) < sa.tuple_(*vals)
        return sa.tuple_(*cols) > sa.tuple_(*vals)

    disjuncts = []
    for idx, spec in enumerate(specs):
        conjuncts = [specs[j].column == key_values[j] for j in range(idx)]
        cmp = (
            spec.column < key_values[idx]
            if effective_desc[idx]
            else spec.column > key_values[idx]
        )
        conjuncts.append(cmp)
        disjuncts.append(sa.and_(*conjuncts))
    return sa.or_(*disjuncts)


async def _get_cached_count(cache_key: str) -> Optional[int]:
    try:
        redis_client = get_redis_client()
        raw = await redis_client.get(cache_key)
        if raw is None:
            return None
        decoded = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        if decoded == "unavailable":
            return None
        return int(decoded)
    except Exception:
        return None


async def _set_cached_count(cache_key: str, total_count: Optional[int], ttl_seconds: int) -> None:
    try:
        redis_client = get_redis_client()
        value = str(total_count) if total_count is not None else "unavailable"
        await redis_client.set(cache_key, value, ex=ttl_seconds)
    except Exception:
        return


async def execute_bounded_count(
    db: AsyncSession,
    count_stmt: Select[Any],
    *,
    timeout_ms: Optional[int] = None,
) -> Optional[int]:
    """
    Run COUNT(*) inside an isolated SAVEPOINT with PostgreSQL statement_timeout.

    Returns integer exact count when completed within timeout, or `None` if the
    statement times out without poisoning the outer transaction.
    """
    settings = get_settings()
    effective_timeout = int(
        timeout_ms if timeout_ms is not None else settings.PAGINATION_COUNT_STATEMENT_TIMEOUT_MS
    )
    try:
        bind = db.get_bind()
        dialect_name = bind.dialect.name if bind is not None else "postgresql"
    except Exception:
        dialect_name = "postgresql"

    try:
        async with db.begin_nested():
            if dialect_name == "postgresql" and effective_timeout > 0:
                await db.execute(
                    text(f"SET LOCAL statement_timeout = {effective_timeout}")
                )
            total = await db.scalar(count_stmt)
            if dialect_name == "postgresql" and effective_timeout > 0:
                await db.execute(text("RESET statement_timeout"))
        return int(total) if total is not None else 0
    except DBAPIError as exc:
        logger.warning("Bounded total_count timed out or failed safely: %s", type(exc).__name__)
        return None


async def _row_exists_with_predicate(
    db: AsyncSession,
    base_stmt: Select[Any],
    predicate: Any,
) -> bool:
    """Fast 1-row indexed existence check for boundary navigation state."""
    probe = (
        base_stmt.where(predicate)
        .with_only_columns(sa.literal(1))
        .order_by(None)
        .limit(1)
    )
    found = await db.scalar(probe)
    return found is not None


async def paginate_keyset_query(
    *,
    db: AsyncSession,
    base_stmt: Select[Any],
    resource: str,
    org_id: uuid.UUID | str,
    user_id: uuid.UUID | str,
    scope_hash: str,
    sort_order: str,
    sort_specs: list[SortColumnSpec],
    applied_filters: dict[str, Any],
    page_size: int,
    cursor: Optional[str] = None,
    include_total: bool = True,
    force_recount: bool = False,
    count_stmt: Optional[Select[Any]] = None,
    key_extractor: Callable[[Any], list[Any]],
    item_serializer: Callable[[Any], Any],
    tuple_rows: bool = False,
) -> PaginatedResponse[Any]:
    """
    Execute cursor-based keyset pagination over any SQLAlchemy 2.0 `Select` query.

    Args:
        db: Active tenant-scoped AsyncSession.
        base_stmt: Base SQLAlchemy `Select` containing tenant, RBAC, and filter WHERE clauses,
            without ORDER BY, LIMIT, or OFFSET.
        resource: Stable resource name bound into cursor HMAC (e.g., `"tickets"`).
        org_id: Authenticated organization UUID.
        user_id: Authenticated user UUID.
        scope_hash: Live authorization scope fingerprint.
        sort_order: Validated sort key name.
        sort_specs: Deterministic column list ending with a unique tie-breaker column (`id`).
        applied_filters: Normalized dict of active filters for metadata + hash binding.
        page_size: Validated target page size (`1..MAX_PAGE_SIZE`).
        cursor: Optional opaque cursor returned by a previous page.
        include_total: When True, populate `total_count` using page-1 exact count / cursor cache.
        force_recount: Force fresh bounded count query instead of reusing cursor/Redis cache.
        count_stmt: Optional explicit `SELECT COUNT(*)` override when `base_stmt` includes joins.
        key_extractor: Extracts key values matching `sort_specs` from a returned row/ORM entity.
        item_serializer: Converts a fetched row/ORM entity into its Pydantic response item.
        tuple_rows: Set True if `base_stmt` selects multiple columns/entities instead of 1 entity.
    """
    settings = get_settings()
    normalized_filters = canonicalize_filters(applied_filters)
    filter_hash = compute_filter_hash(normalized_filters)

    cursor_dir: Optional[str] = None
    cursor_keys: Optional[list[Any]] = None
    cursor_total: Optional[int] = None

    if cursor is not None and cursor.strip():
        try:
            cursor_dir, cursor_keys, cursor_total = decode_and_verify_cursor(
                cursor,
                expected_resource=resource,
                org_id=org_id,
                user_id=user_id,
                expected_scope_hash=scope_hash,
                expected_sort_order=sort_order,
                expected_filter_hash=filter_hash,
                specs=sort_specs,
            )
        except CursorValidationError as exc:
            raise exc.to_http_exception() from exc

    total_count: Optional[int] = None
    cache_key = f"pgcnt:{resource}:{org_id}:{scope_hash}:{filter_hash}"
    if include_total:
        if cursor_keys is not None and not force_recount:
            cached = await _get_cached_count(cache_key)
            total_count = cached if cached is not None else cursor_total
        else:
            effective_count_stmt = (
                count_stmt
                if count_stmt is not None
                else select(func.count()).select_from(base_stmt.order_by(None).subquery())
            )
            total_count = await execute_bounded_count(db, effective_count_stmt)
            await _set_cached_count(
                cache_key,
                total_count,
                settings.PAGINATION_COUNT_CACHE_TTL_SECONDS,
            )

    going_prev = cursor_dir == "prev"
    data_stmt = base_stmt
    if cursor_keys is not None:
        predicate = _build_keyset_predicate(sort_specs, cursor_keys, reverse=going_prev)
        data_stmt = data_stmt.where(predicate)

    order_clauses = []
    for spec in sort_specs:
        want_desc = not spec.descending if going_prev else spec.descending
        order_clauses.append(sa.desc(spec.column) if want_desc else sa.asc(spec.column))

    data_stmt = data_stmt.order_by(*order_clauses).limit(page_size + 1)
    result = await db.execute(data_stmt)
    fetched: list[Any] = list(result.all() if tuple_rows else result.scalars().all())

    has_more_in_dir = len(fetched) > page_size
    page_rows = fetched[:page_size]
    if going_prev:
        page_rows.reverse()

    if not page_rows:
        return PaginatedResponse(
            items=[],
            total_count=total_count,
            page_size=page_size,
            returned_count=0,
            has_next=False,
            has_previous=False,
            next_cursor=None,
            previous_cursor=None,
            applied_filters=normalized_filters,
            sort_order=sort_order,
        )

    first_keys = key_extractor(page_rows[0])
    last_keys = key_extractor(page_rows[-1])

    if cursor_keys is None:
        has_previous = False
        has_next = has_more_in_dir
    elif going_prev:
        has_previous = has_more_in_dir
        has_next = await _row_exists_with_predicate(
            db,
            base_stmt,
            _build_keyset_predicate(sort_specs, last_keys, reverse=False),
        )
    else:
        has_next = has_more_in_dir
        has_previous = await _row_exists_with_predicate(
            db,
            base_stmt,
            _build_keyset_predicate(sort_specs, first_keys, reverse=True),
        )

    next_cursor = (
        encode_cursor(
            resource=resource,
            org_id=org_id,
            user_id=user_id,
            scope_hash=scope_hash,
            direction="next",
            keys=last_keys,
            specs=sort_specs,
            sort_order=sort_order,
            filter_hash=filter_hash,
            total_count=total_count,
        )
        if has_next
        else None
    )
    previous_cursor = (
        encode_cursor(
            resource=resource,
            org_id=org_id,
            user_id=user_id,
            scope_hash=scope_hash,
            direction="prev",
            keys=first_keys,
            specs=sort_specs,
            sort_order=sort_order,
            filter_hash=filter_hash,
            total_count=total_count,
        )
        if has_previous
        else None
    )

    return PaginatedResponse(
        items=[item_serializer(row) for row in page_rows],
        total_count=total_count,
        page_size=page_size,
        returned_count=len(page_rows),
        has_next=has_next,
        has_previous=has_previous,
        next_cursor=next_cursor,
        previous_cursor=previous_cursor,
        applied_filters=normalized_filters,
        sort_order=sort_order,
    )
