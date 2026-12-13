"""A sub-agent is its own conversation, never the operator's shared chat.

``ConversationalAgent()`` built without a history uses the ONE persisted "default"
chat (``<config dir>/history/default.jsonl``). A coordinator worker or a delegated
child built that way started with the last lines of whatever ran before it (paying
for them, and open to being steered by them) and appended its own task and answer
for the next reader. Missions were fixed first (``navig/missions/executor.py``); these
are the two remaining constructors on the same path.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from navig.agent.conv import ConversationalAgent


@pytest.fixture
def shared_chat(tmp_path, monkeypatch):
    """An isolated config dir whose shared chat already holds another run's lines."""
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    history_dir = tmp_path / "history"
    history_dir.mkdir()
    path = history_dir / "default.jsonl"
    lines = [
        {"role": "user", "content": "PRIOR-RUN-PROMPT", "ts": 4102444800.0},
        {"role": "assistant", "content": "PRIOR-RUN-ANSWER", "ts": 4102444801.0},
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return path


@pytest.fixture
def seen(monkeypatch):
    """Replace the agentic loop; record each child agent that was asked to run."""
    children: list[ConversationalAgent] = []

    async def fake_run_agentic(self, message, **_kwargs):
        children.append(self)
        self._history.add("user", message)
        self._history.add("assistant", "done")
        return "done"

    monkeypatch.setattr(ConversationalAgent, "run_agentic", fake_run_agentic)
    return children


def _assert_private(child: ConversationalAgent, shared_chat, before: str) -> None:
    history = child._history
    assert history.persist is False
    contents = [m["content"] for m in history._messages]
    assert "PRIOR-RUN-PROMPT" not in contents
    assert "PRIOR-RUN-ANSWER" not in contents
    assert shared_chat.read_text(encoding="utf-8") == before
    assert sorted(p.name for p in shared_chat.parent.iterdir()) == ["default.jsonl"]


def test_a_delegated_child_neither_reads_nor_writes_the_shared_chat(shared_chat, seen):
    from navig.agent.delegate import DelegateTool

    before = shared_chat.read_text(encoding="utf-8")
    out = asyncio.run(
        DelegateTool()._run_child("look this up", toolset="core", max_iterations=3, depth=1)
    )

    assert out == "done"
    assert len(seen) == 1
    _assert_private(seen[0], shared_chat, before)


def test_a_coordinator_worker_neither_reads_nor_writes_the_shared_chat(shared_chat, seen):
    from navig.agent.coordinator import CoordinatorAgent

    before = shared_chat.read_text(encoding="utf-8")
    coordinator = CoordinatorAgent(tool_registry={})
    out = asyncio.run(
        coordinator._run_worker_conversation(
            task="summarise it", context="", tools=["core"], model="fast", timeout=30
        )
    )

    assert out == "done"
    assert len(seen) == 1
    _assert_private(seen[0], shared_chat, before)


def test_two_children_do_not_share_a_history(shared_chat, seen):
    from navig.agent.delegate import DelegateTool

    tool = DelegateTool()
    asyncio.run(tool._run_child("first", toolset="core", max_iterations=3, depth=1))
    asyncio.run(tool._run_child("second", toolset="core", max_iterations=3, depth=1))

    assert seen[0]._history is not seen[1]._history
    assert [m["content"] for m in seen[1]._history._messages] == ["second", "done"]


def test_the_fixture_would_catch_the_old_behaviour(shared_chat):
    """A default agent DOES load the shared chat — so the assertions above can fail."""
    agent = ConversationalAgent()
    assert "PRIOR-RUN-PROMPT" in [m["content"] for m in agent._history._messages]
