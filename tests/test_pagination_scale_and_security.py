"""Comprehensive scale, correctness, concurrency, export, and security tests for pagination."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.dependencies import invalidate_user_cache
from app.core.pagination import (
    SortColumnSpec,
    canonicalize_filters,
    compute_filter_hash,
    encode_cursor,
    execute_bounded_count,
)
from app.core.security import create_access_token, hash_password
from app.models.tenant import Organization, Permission, Role, RolePermission
from app.models.ticket import Ticket
from app.models.user import Customer, User


async def _get_admin_session_factory() -> tuple[async_sessionmaker[AsyncSession], Any]:
    settings = get_settings()
    engine = create_async_engine(settings.migration_database_url, echo=False)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    return factory, engine


async def _create_isolated_tenant(
    num_tickets: int,
    *,
    identical_timestamp: bool = False,
) -> dict[str, Any]:
    """Seed an isolated synthetic organization with `num_tickets` rows using admin connection."""
    factory, engine = await _get_admin_session_factory()
    org_id = uuid.uuid4()
    other_org_id = uuid.uuid4()
    staff_role_id = uuid.uuid4()
    cust_role_id = uuid.uuid4()
    other_role_id = uuid.uuid4()
    staff_user_id = uuid.uuid4()
    cust_user_id = uuid.uuid4()
    other_user_id = uuid.uuid4()
    cust_id = uuid.uuid4()
    other_cust_id = uuid.uuid4()

    now = datetime.now(timezone.utc)
    pw_hash = hash_password("SyntheticPass123!")

    async with factory() as db:
        perm_rows = (await db.execute(select(Permission))).scalars().all()
        perm_by_slug = {p.slug: p.id for p in perm_rows}

        db.add_all(
            [
                Organization(id=org_id, name=f"Synth Org {org_id.hex[:6]}", slug=f"synth-{org_id.hex[:10]}"),
                Organization(id=other_org_id, name=f"Other Org {other_org_id.hex[:6]}", slug=f"other-{other_org_id.hex[:10]}"),
                Role(id=staff_role_id, org_id=org_id, name="Synth_Staff", description="Staff", is_system=False),
                Role(id=cust_role_id, org_id=org_id, name="Synth_Customer", description="Cust", is_system=False),
                Role(id=other_role_id, org_id=other_org_id, name="Other_Staff", description="Staff", is_system=False),
            ]
        )
        await db.flush()

        for slug in ("ticket.read:org", "ticket.write:org", "ticket.status:update", "ticket.note:read"):
            db.add(RolePermission(role_id=staff_role_id, permission_id=perm_by_slug[slug]))
            db.add(RolePermission(role_id=other_role_id, permission_id=perm_by_slug[slug]))
        for slug in ("ticket.read:own", "ticket.write:own"):
            db.add(RolePermission(role_id=cust_role_id, permission_id=perm_by_slug[slug]))

        db.add_all(
            [
                User(
                    id=staff_user_id,
                    org_id=org_id,
                    role_id=staff_role_id,
                    email=f"staff-{org_id.hex[:8]}@synth.test",
                    full_name="Synth Staff",
                    hashed_password=pw_hash,
                    is_active=True,
                ),
                User(
                    id=cust_user_id,
                    org_id=org_id,
                    role_id=cust_role_id,
                    email=f"cust-{org_id.hex[:8]}@synth.test",
                    full_name="Synth Customer",
                    hashed_password=pw_hash,
                    is_active=True,
                ),
                User(
                    id=other_user_id,
                    org_id=other_org_id,
                    role_id=other_role_id,
                    email=f"other-{other_org_id.hex[:8]}@synth.test",
                    full_name="Other Org Staff",
                    hashed_password=pw_hash,
                    is_active=True,
                ),
            ]
        )
        await db.flush()

        db.add_all(
            [
                Customer(
                    id=cust_id,
                    org_id=org_id,
                    user_id=cust_user_id,
                    full_name="Synth Customer One",
                    email=f"cust-{org_id.hex[:8]}@synth.test",
                ),
                Customer(
                    id=other_cust_id,
                    org_id=org_id,
                    user_id=None,
                    full_name="Synth Customer Two",
                    email=f"cust2-{org_id.hex[:8]}@synth.test",
                ),
            ]
        )
        await db.flush()

        statuses = ("open", "in_progress", "resolved", "closed")
        priorities = ("low", "medium", "high", "urgent")
        categories = ("billing", "technical", "account", "product")
        channels = ("web", "chat", "email", "phone")

        ticket_rows: list[dict[str, Any]] = []
        created_ids: list[str] = []
        for idx in range(num_tickets):
            tid = uuid.uuid4()
            created_ids.append(str(tid))
            ts = now if identical_timestamp else now - timedelta(seconds=num_tickets - idx)
            ticket_rows.append(
                {
                    "id": tid,
                    "org_id": org_id,
                    "customer_id": cust_id if idx % 3 == 0 else other_cust_id,
                    "assigned_agent_id": staff_user_id if idx % 2 == 0 else None,
                    "title": f"Synthetic Ticket {idx:05d}",
                    "description": f"Automated dataset item {idx}",
                    "status": statuses[idx % len(statuses)],
                    "priority": priorities[idx % len(priorities)],
                    "category": categories[idx % len(categories)],
                    "channel": channels[idx % len(channels)],
                    "product_name": "Enterprise Cloud Suite",
                    "created_at": ts,
                    "updated_at": ts,
                }
            )

        for start in range(0, len(ticket_rows), 500):
            await db.execute(insert(Ticket), ticket_rows[start : start + 500])
        await db.commit()

    await engine.dispose()
    return {
        "org_id": org_id,
        "other_org_id": other_org_id,
        "staff_role_id": staff_role_id,
        "cust_role_id": cust_role_id,
        "staff_user_id": staff_user_id,
        "cust_user_id": cust_user_id,
        "other_user_id": other_user_id,
        "cust_id": cust_id,
        "other_cust_id": other_cust_id,
        "ticket_ids": set(created_ids),
        "staff_headers": {"Authorization": f"Bearer {create_access_token(user_id=staff_user_id)}"},
        "cust_headers": {"Authorization": f"Bearer {create_access_token(user_id=cust_user_id)}"},
        "other_headers": {"Authorization": f"Bearer {create_access_token(user_id=other_user_id)}"},
    }


async def _cleanup_isolated_tenant(env: dict[str, Any]) -> None:
    factory, engine = await _get_admin_session_factory()
    async with factory() as db:
        await db.execute(
            delete(Organization).where(Organization.id.in_([env["org_id"], env["other_org_id"]]))
        )
        await db.commit()
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("dataset_size", [0, 1, 9, 10, 11, 100, 1000])
async def test_keyset_pagination_completeness_forward_and_backward(
    client: AsyncClient,
    dataset_size: int,
) -> None:
    """Walk 0, 1, 9, 10, 11, 100, and 1000 records proving zero skips and zero duplicates."""
    env = await _create_isolated_tenant(dataset_size)
    page_size = 50 if dataset_size >= 100 else 10
    try:
        collected_forward: list[str] = []
        cursor: str | None = None
        last_prev_cursor: str | None = None
        pages_seen = 0

        while True:
            params: dict[str, Any] = {"page_size": page_size}
            if cursor is not None:
                params["cursor"] = cursor
            resp = await client.get("/tickets", params=params, headers=env["staff_headers"])
            assert resp.status_code == 200
            data = resp.json()
            assert data["total_count"] == dataset_size
            assert data["page_size"] == page_size
            assert data["returned_count"] == len(data["items"])
            if pages_seen == 0:
                assert data["has_previous"] is False
                assert data["previous_cursor"] is None
            else:
                assert data["has_previous"] is True
                assert data["previous_cursor"] is not None

            for row in data["items"]:
                collected_forward.append(row["id"])
            pages_seen += 1
            if not data["has_next"]:
                assert data["next_cursor"] is None
                last_prev_cursor = data["previous_cursor"]
                break
            assert data["next_cursor"] is not None
            cursor = data["next_cursor"]
            assert pages_seen <= (dataset_size // page_size) + 5

        assert len(collected_forward) == dataset_size
        assert len(set(collected_forward)) == dataset_size
        assert set(collected_forward) == env["ticket_ids"]

        # Verify backward walk reproduces pages cleanly in reverse order without skips/duplicates
        if dataset_size > page_size:
            assert last_prev_cursor is not None
            collected_backward_pages: list[list[str]] = []
            prev_cur: str | None = last_prev_cursor
            while prev_cur is not None:
                resp = await client.get(
                    "/tickets",
                    params={"page_size": page_size, "cursor": prev_cur},
                    headers=env["staff_headers"],
                )
                assert resp.status_code == 200
                data = resp.json()
                collected_backward_pages.append([r["id"] for r in data["items"]])
                prev_cur = data["previous_cursor"] if data["has_previous"] else None

            expected_earlier = collected_forward[: len(collected_forward) - (len(collected_forward) % page_size or page_size)]
            reconstructed = [tid for page in reversed(collected_backward_pages) for tid in page]
            assert reconstructed == expected_earlier
    finally:
        await _cleanup_isolated_tenant(env)


@pytest.mark.asyncio
async def test_identical_timestamp_tiebreaker_stability(client: AsyncClient) -> None:
    """Identical created_at timestamps must paginate deterministically via (created_at, id) tie-breaker."""
    env = await _create_isolated_tenant(25, identical_timestamp=True)
    try:
        seen: list[str] = []
        cursor = None
        while True:
            params = {"page_size": 7}
            if cursor:
                params["cursor"] = cursor
            r = await client.get("/tickets", params=params, headers=env["staff_headers"])
            assert r.status_code == 200
            body = r.json()
            seen.extend(item["id"] for item in body["items"])
            if not body["has_next"]:
                break
            cursor = body["next_cursor"]
        assert len(seen) == 25
        assert set(seen) == env["ticket_ids"]
    finally:
        await _cleanup_isolated_tenant(env)


@pytest.mark.asyncio
async def test_live_insert_during_pagination_causes_no_duplicate_or_skip(client: AsyncClient) -> None:
    """Keyset cursor must not shift onto already-seen items when a newer ticket is inserted."""
    env = await _create_isolated_tenant(15)
    try:
        p1 = (await client.get("/tickets", params={"page_size": 10}, headers=env["staff_headers"])).json()
        p1_ids = [r["id"] for r in p1["items"]]
        assert len(p1_ids) == 10
        assert p1["has_next"] is True

        # Insert brand new ticket while staff user is mid-pagination
        create_resp = await client.post(
            "/tickets",
            json={
                "title": "Brand New Interrupting Ticket",
                "description": "Created while paginating created_at_desc",
                "category": "technical",
                "priority": "urgent",
                "channel": "web",
                "customer_id": str(env["cust_id"]),
            },
            headers=env["staff_headers"],
        )
        assert create_resp.status_code == 201
        new_id = create_resp.json()["id"]

        p2 = (
            await client.get(
                "/tickets",
                params={"page_size": 10, "cursor": p1["next_cursor"]},
                headers=env["staff_headers"],
            )
        ).json()
        p2_ids = [r["id"] for r in p2["items"]]
        assert len(p2_ids) == 5
        assert set(p1_ids).isdisjoint(set(p2_ids))
        assert new_id not in p2_ids
        assert set(p1_ids) | set(p2_ids) == env["ticket_ids"]
    finally:
        await _cleanup_isolated_tenant(env)


@pytest.mark.asyncio
async def test_security_tampered_expired_filter_mismatch_cross_tenant_and_role_revocation(
    client: AsyncClient,
) -> None:
    """Verify strict HMAC cursor checks, cross-tenant isolation, and live role revocation."""
    env = await _create_isolated_tenant(15)
    try:
        page1 = (
            await client.get(
                "/tickets",
                params={"status": "open", "page_size": 2},
                headers=env["staff_headers"],
            )
        ).json()
        cur = page1["next_cursor"]
        assert cur is not None

        # 1. Invalid / tampered cursor -> 400
        assert (
            await client.get("/tickets", params={"cursor": "bad.cursor"}, headers=env["staff_headers"])
        ).status_code == 400
        assert (
            await client.get("/tickets", params={"cursor": cur[:-4] + "XXXX"}, headers=env["staff_headers"])
        ).status_code == 400

        # 2. Filter change or sort change against existing cursor -> 400
        assert (
            await client.get(
                "/tickets",
                params={"status": "closed", "cursor": cur, "page_size": 2},
                headers=env["staff_headers"],
            )
        ).status_code == 400
        assert (
            await client.get(
                "/tickets",
                params={"status": "open", "sort_order": "created_at_asc", "cursor": cur, "page_size": 2},
                headers=env["staff_headers"],
            )
        ).status_code == 400

        # 3. Expired cursor -> 400 EXPIRED_CURSOR
        expired = encode_cursor(
            resource="tickets",
            org_id=env["org_id"],
            user_id=env["staff_user_id"],
            scope_hash=page1["next_cursor"] and "",  # checked after exp anyway; let's check exp or scope
            direction="next",
            keys=[datetime.now(timezone.utc), uuid.uuid4()],
            specs=[
                SortColumnSpec(Ticket.created_at, descending=True, kind="datetime"),
                SortColumnSpec(Ticket.id, descending=True, kind="uuid"),
            ],
            sort_order="created_at_desc",
            filter_hash=compute_filter_hash(canonicalize_filters({"status": "open"})),
            ttl_seconds=-10,
        )
        r_exp = await client.get(
            "/tickets",
            params={"status": "open", "cursor": expired, "page_size": 2},
            headers=env["staff_headers"],
        )
        assert r_exp.status_code == 400
        assert r_exp.json()["error"]["code"] == "EXPIRED_CURSOR"

        # 4. Cross-tenant cursor reuse -> 403 FORBIDDEN
        r_cross = await client.get(
            "/tickets",
            params={"status": "open", "cursor": cur, "page_size": 2},
            headers=env["other_headers"],
        )
        assert r_cross.status_code == 403

        # 5. Role revocation between page 1 and page 2 -> 403 FORBIDDEN immediately
        factory, engine = await _get_admin_session_factory()
        try:
            async with factory() as db:
                await db.execute(
                    text("UPDATE users SET role_id = :cust_role WHERE id = :uid"),
                    {"cust_role": env["cust_role_id"], "uid": env["staff_user_id"]},
                )
                await db.commit()
        finally:
            await engine.dispose()
        await invalidate_user_cache(env["staff_user_id"])

        r_revoked = await client.get(
            "/tickets",
            params={"status": "open", "cursor": cur, "page_size": 2},
            headers=env["staff_headers"],
        )
        assert r_revoked.status_code == 403
    finally:
        await _cleanup_isolated_tenant(env)


@pytest.mark.asyncio
async def test_concurrent_requests_count_summary_timeout_fallback_and_export(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify concurrency, exact counts/summaries, statement_timeout total_count=None, and CSV export."""
    env = await _create_isolated_tenant(25)
    try:
        # 1. Concurrent page fetches across staff & customer scopes
        results = await asyncio.gather(
            client.get("/tickets", params={"page_size": 10}, headers=env["staff_headers"]),
            client.get("/tickets", params={"page_size": 10}, headers=env["cust_headers"]),
            client.get("/tickets/count", params={"status": "open"}, headers=env["staff_headers"]),
            client.get("/tickets/count", params={"status": "open"}, headers=env["cust_headers"]),
            client.get("/tickets/summary", headers=env["staff_headers"]),
            client.get("/tickets/summary", headers=env["cust_headers"]),
        )
        assert results[0].status_code == 200 and results[0].json()["total_count"] == 25
        assert results[1].status_code == 200 and results[1].json()["total_count"] == 9
        assert results[2].status_code == 200 and results[2].json()["total_count"] == 7
        assert results[3].status_code == 200 and results[3].json()["total_count"] == 3
        assert results[4].status_code == 200 and results[4].json()["total_count"] == 25
        assert results[5].status_code == 403  # Customer blocked from staff queue metrics

        # 2. Statement timeout fallback returns total_count=None without crashing or fabricating
        from app.core import pagination as pg_mod

        async def _simulated_timeout(*_args, **_kwargs) -> None:
            return None

        monkeypatch.setattr(pg_mod, "execute_bounded_count", _simulated_timeout)
        timeout_resp = await client.get(
            "/tickets",
            params={"page_size": 10, "force_recount": "true"},
            headers=env["staff_headers"],
        )
        assert timeout_resp.status_code == 200
        t_body = timeout_resp.json()
        assert t_body["total_count"] is None
        assert t_body["returned_count"] == 10
        assert t_body["has_next"] is True

        # 3. Export CSV formula injection protection & customer scoping
        formula_ticket = await client.post(
            "/tickets",
            json={
                "title": "=CMD|' /C calc'!A0",
                "description": "+1234",
                "category": "billing",
                "priority": "high",
                "channel": "web",
                "customer_id": str(env["cust_id"]),
            },
            headers=env["staff_headers"],
        )
        assert formula_ticket.status_code == 201

        exp_cust = await client.get(
            "/tickets/export",
            params={"format": "csv"},
            headers=env["cust_headers"],
        )
        assert exp_cust.status_code == 200
        csv_text = exp_cust.text
        lines = [ln for ln in csv_text.strip().splitlines() if ln]
        assert len(lines) == 11  # header + 10 customer tickets (never sees other_cust_id!)
        assert "'=CMD" in csv_text  # sanitized formula prefix
        assert "customer_email" not in lines[0]  # customer export omits internal customer PII column
    finally:
        await _cleanup_isolated_tenant(env)
