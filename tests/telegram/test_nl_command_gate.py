"""A switched-off command must not run from natural language either.

`_suggest_nl_commands` filtered on `command_is_live`, but the resolver and executor
did not, so "show disk usage" still resolved to `/disk` and invoked its handler while
the command (or the Monitoring extension) was off.
"""

from __future__ import annotations

import asyncio

import pytest

from navig.gateway.channels import telegram_commands as tc


class _Chan(tc.TelegramCommandsMixin):
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.disk_calls = 0

    async def send_message(self, chat_id, text, parse_mode=None, **kw):
        self.sent.append(text)

    async def _handle_disk_cmd(self, chat_id: int, **_):
        self.disk_calls += 1


@pytest.fixture
def disk_off(monkeypatch):
    monkeypatch.setattr(tc, "get_disabled_commands", lambda: {"disk"})


def test_resolver_skips_a_disabled_command(disk_off):
    intent = _Chan()._resolve_nl_command_intent("show disk usage")
    assert not intent or intent.get("command") != "disk"
    for cand in (intent or {}).get("candidates", []):
        assert cand.get("command") != "disk"


def test_resolver_still_finds_a_live_command(monkeypatch):
    monkeypatch.setattr(tc, "get_disabled_commands", lambda: set())
    intent = _Chan()._resolve_nl_command_intent("show disk usage")
    assert intent and intent.get("command") == "disk"


def test_executor_refuses_a_disabled_command(disk_off):
    ch = _Chan()
    asyncio.run(
        ch._execute_nl_registry_command(1, 2, "disk", "", "show disk usage")
    )
    assert ch.disk_calls == 0
    assert ch.sent == ["Command not available."]
