"""Unit tests for Backend chat conversation list & message history ticket_id validation."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1.chat import get_chat_conversation_messages, list_chat_conversations
from app.core.dependencies import UserContext
from app.services import chat_service


class _FakeScalarResult:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _FakeAsyncSession:
    def __init__(self, scalar_value: object) -> None:
        self._scalar_value = scalar_value
        self.executed = 0

    async def execute(self, _stmt: object) -> _FakeScalarResult:
        self.executed += 1
        return _FakeScalarResult(self._scalar_value)


def _staff_user() -> UserContext:
    uid = uuid.uuid4()
    return UserContext(
        id=uid,
        user_id=uid,
        email="bob@orga.com",
        full_name="Bob Agent",
        org_id=uuid.uuid4(),
        customer_id=None,
        role="support_agent",
        permissions=["ticket.read:org", "ticket.write:org"],
        authorized_kb_tiers=["public", "internal"],
    )


@pytest.mark.asyncio
async def test_list_chat_conversations_validates_ticket_with_real_db_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id = uuid.uuid4()
    staff_user = _staff_user()
    fake_db = _FakeAsyncSession(scalar_value=ticket_id)
    call_mock = AsyncMock(
        return_value={
            "items": [
                {
                    "conversation_id": "copilot:thr-1",
                    "thread_id": str(uuid.uuid4()),
                    "mode": "copilot",
                    "ticket_id": str(ticket_id),
                    "title": "Ticket A",
                    "message_count": 2,
                    "last_message": "Summary ready.",
                    "last_message_role": "ai",
                    "created_at": "2026-12-17T08:00:00Z",
                    "updated_at": "2026-12-17T09:00:00Z",
                }
            ],
            "total": 1,
            "limit": 20,
            "offset": 0,
        }
    )
    monkeypatch.setattr(chat_service, "_call_orchestrator_internal", call_mock)

    result = await list_chat_conversations(
        mode="copilot",
        ticket_id=ticket_id,
        limit=20,
        offset=0,
        current_user=staff_user,
        db=fake_db,  # type: ignore[arg-type]
    )

    assert fake_db.executed == 1
    assert call_mock.call_args.kwargs["params"]["ticket_id"] == str(ticket_id)
    assert len(result.items) == 1
    assert result.items[0].ticket_id == ticket_id


@pytest.mark.asyncio
async def test_list_chat_conversations_returns_404_for_unauthorized_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id = uuid.uuid4()
    staff_user = _staff_user()
    fake_db = _FakeAsyncSession(scalar_value=None)
    call_mock = AsyncMock()
    monkeypatch.setattr(chat_service, "_call_orchestrator_internal", call_mock)

    with pytest.raises(HTTPException) as exc_info:
        await list_chat_conversations(
            mode="copilot",
            ticket_id=ticket_id,
            limit=20,
            offset=0,
            current_user=staff_user,
            db=fake_db,  # type: ignore[arg-type]
        )

    assert exc_info.value.status_code == 404
    assert fake_db.executed == 1
    call_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_chat_conversations_without_ticket_id_preserves_existing_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staff_user = _staff_user()
    fake_db = _FakeAsyncSession(scalar_value=None)
    call_mock = AsyncMock(return_value={"items": [], "total": 0, "limit": 20, "offset": 0})
    monkeypatch.setattr(chat_service, "_call_orchestrator_internal", call_mock)

    result = await list_chat_conversations(
        mode="copilot",
        ticket_id=None,
        limit=20,
        offset=0,
        current_user=staff_user,
        db=fake_db,  # type: ignore[arg-type]
    )

    assert fake_db.executed == 0
    assert "ticket_id" not in call_mock.call_args.kwargs["params"]
    assert result.items == []


@pytest.mark.asyncio
async def test_get_chat_conversation_messages_validates_and_forwards_ticket_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id = uuid.uuid4()
    thread_id = str(uuid.uuid4())
    staff_user = _staff_user()
    fake_db = _FakeAsyncSession(scalar_value=ticket_id)
    call_mock = AsyncMock(
        return_value={
            "conversation_id": f"copilot:{thread_id}",
            "thread_id": thread_id,
            "mode": "copilot",
            "messages": [],
            "total": 0,
            "limit": 100,
            "offset": 0,
        }
    )
    monkeypatch.setattr(chat_service, "_call_orchestrator_internal", call_mock)

    await get_chat_conversation_messages(
        conversation_id=thread_id,
        mode="copilot",
        ticket_id=ticket_id,
        limit=100,
        offset=0,
        current_user=staff_user,
        db=fake_db,  # type: ignore[arg-type]
    )

    assert fake_db.executed == 1
    assert call_mock.call_args.kwargs["params"]["ticket_id"] == str(ticket_id)


@pytest.mark.asyncio
async def test_get_chat_conversation_messages_returns_404_for_unauthorized_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id = uuid.uuid4()
    thread_id = str(uuid.uuid4())
    staff_user = _staff_user()
    fake_db = _FakeAsyncSession(scalar_value=None)
    call_mock = AsyncMock()
    monkeypatch.setattr(chat_service, "_call_orchestrator_internal", call_mock)

    with pytest.raises(HTTPException) as exc_info:
        await get_chat_conversation_messages(
            conversation_id=thread_id,
            mode="copilot",
            ticket_id=ticket_id,
            limit=100,
            offset=0,
            current_user=staff_user,
            db=fake_db,  # type: ignore[arg-type]
        )

    assert exc_info.value.status_code == 404
    call_mock.assert_not_awaited()
