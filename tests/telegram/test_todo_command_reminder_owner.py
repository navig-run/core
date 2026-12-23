"""`/todo <task> <when>` schedules its reminders for the SENDER, not the chat.

A reminder is cancelled by (id, user_id), and the todo buttons cancel with the
tapping user's id. `_handle_todo` took no `user_id` and scheduled with the chat
id, which in a group is negative and matches nobody — so done/delete never
cancelled the ping.
"""

from __future__ import annotations

from typing import Any

from navig.gateway.channels.telegram_commands import TelegramCommandsMixin


class _Channel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def _api_call(self, method: str, data: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, data))
        return {"message_id": 1}


def _patch(monkeypatch) -> list[dict[str, Any]]:
    from navig.pim import reminders
    from navig.store import board
    from navig.telegram import os_access_actions, todo_actions

    # The list is owner-only: 42 is the owner, whatever chat the command arrives in.
    monkeypatch.setattr(os_access_actions, "owner_chat_id", lambda: 42)
    scheduled: list[dict[str, Any]] = []
    created = {"id": "t1", "title": "Dentist", "due_at": "2026-10-26T10:30:00"}
    monkeypatch.setattr(todo_actions, "capture", lambda _arg: created)
    monkeypatch.setattr(todo_actions, "build_added", lambda _t: ("added", {"inline_keyboard": []}))
    monkeypatch.setattr(board, "get_board_store", lambda: object())
    monkeypatch.setattr(
        reminders, "reschedule", lambda _store, _todo, **kw: scheduled.append(kw) or 1
    )
    return scheduled


async def test_a_group_todo_schedules_for_the_sender(monkeypatch) -> None:
    scheduled = _patch(monkeypatch)

    await TelegramCommandsMixin._handle_todo(
        _Channel(), chat_id=-100, text="/todo Dentist tomorrow 10:30", user_id=42
    )

    assert scheduled and scheduled[0]["user_id"] == 42
    assert scheduled[0]["chat_id"] == -100


async def test_without_a_sender_nothing_is_scheduled(monkeypatch) -> None:
    scheduled = _patch(monkeypatch)

    await TelegramCommandsMixin._handle_todo(
        _Channel(), chat_id=42, text="/todo Dentist tomorrow 10:30"
    )

    assert scheduled == []
