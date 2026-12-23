"""A scheduling request is offered the calendar tool.

Regression: `calendar_find_slots` was registered under the "calendar" toolset, which no
routing path ever added — not always-on, not in MODE_TOOLSET_HINTS, no message
heuristic — so "find a time for a meeting" reached a model that could not look.
"""

from __future__ import annotations

import pytest

from navig.agent.conv import agent as conv_agent


@pytest.mark.parametrize(
    "message",
    [
        "find a time for a meeting with bob tomorrow",
        "what's my availability on Thursday?",
        "any free slots next week for a 30 min call?",
        "trouve un créneau pour une réunion avec Paul",
        "найди время для встречи с Анной",
    ],
)
def test_scheduling_messages_get_the_calendar_toolset(monkeypatch, message: str) -> None:
    monkeypatch.setattr("navig.llm.router.suggest_toolsets", lambda **_: [])
    assert "calendar" in conv_agent.default_turn_toolsets(message)


@pytest.mark.parametrize("message", ["hello, how are you?", "what time is it?"])
def test_plain_chat_is_not_offered_the_calendar(monkeypatch, message: str) -> None:
    monkeypatch.setattr("navig.llm.router.suggest_toolsets", lambda **_: [])
    assert "calendar" not in conv_agent.default_turn_toolsets(message)
