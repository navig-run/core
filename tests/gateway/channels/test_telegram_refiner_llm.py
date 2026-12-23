"""Regression: the Telegram RefinementEngine actually reaches the LLM.

`_get_llm` imported `get_router` from `navig.agent.router` and `get_llm` from
`navig.agent` — neither has ever existed — so every refinement raised "cannot
get LLM": the refine flow showed "❌ LLM error during refinement" and question
generation silently fell back to canned questions. It now routes through the
canonical `navig.llm.run_llm` seam (the same one the deck `/ask` route uses).
"""

from __future__ import annotations

import pytest

import navig.llm.generate as gen_mod
from navig.gateway.channels.telegram_refiner import RefinementEngine


class _Result:
    def __init__(self, content, finish_reason="stop"):
        self.content = content
        self.finish_reason = finish_reason


def _engine():
    # _call_llm / _generate_questions don't touch the channel, so None is fine.
    return RefinementEngine(channel=None)


async def test_call_llm_routes_through_run_llm(monkeypatch):
    seen = {}

    def fake_run_llm(messages, **kw):
        seen["messages"] = messages
        return _Result("  refined text  ")

    monkeypatch.setattr(gen_mod, "run_llm", fake_run_llm)

    out = await _engine()._call_llm("please refine")

    assert out == "refined text"  # content, stripped
    assert seen["messages"] == [{"role": "user", "content": "please refine"}]


async def test_generate_questions_parses_llm_json(monkeypatch):
    monkeypatch.setattr(
        gen_mod,
        "run_llm",
        lambda messages, **kw: _Result('Questions: ["Q1?", "Q2?", "Q3?", "Q4?"]'),
    )

    qs = await _engine()._generate_questions("some text", "topic")

    assert qs == ["Q1?", "Q2?", "Q3?"]  # parsed and capped at 3


async def test_generate_questions_falls_back_on_llm_error(monkeypatch):
    def boom(messages, **kw):
        raise RuntimeError("no provider configured")

    monkeypatch.setattr(gen_mod, "run_llm", boom)

    qs = await _engine()._generate_questions("some text", "topic")

    assert len(qs) == 3
    assert all(isinstance(q, str) and q for q in qs)
    assert "primary goal or audience" in qs[0]  # the canned fallback set


def test_real_seam_exists_not_the_phantom():
    from navig.llm.generate import run_llm  # noqa: F401

    # the phantom _get_llm (which imported the never-existent get_router/get_llm)
    # is gone; the real dispatch seam is callable.
    assert not hasattr(RefinementEngine, "_get_llm")
    assert callable(run_llm)


# ── run_llm's error results are failures, not empty successes ────────────────


async def test_call_llm_raises_on_an_error_result(monkeypatch):
    """run_llm does not raise when no provider answers; it returns content='' with
    an error finish_reason. Dropping that status returned "" as if it were text."""
    monkeypatch.setattr(
        gen_mod,
        "run_llm",
        lambda m, **k: _Result("", "error:AllFallbackFailed: no provider configured"),
    )

    with pytest.raises(RuntimeError):
        await _engine()._call_llm("please refine")


async def test_call_llm_raises_on_an_empty_completion(monkeypatch):
    monkeypatch.setattr(gen_mod, "run_llm", lambda m, **k: _Result("   "))

    with pytest.raises(RuntimeError):
        await _engine()._call_llm("please refine")


class _MemStore:
    def __init__(self):
        self.data = {}

    def put(self, key, value, **kw):
        self.data[key] = value

    def get(self, key):
        return self.data.get(key)

    def remove(self, key):
        self.data.pop(key, None)


async def test_a_failed_run_llm_leaves_the_session_retryable(monkeypatch):
    """The defect end to end: an error result used to be read as success —
    session DONE, pending listener cleared, an empty "Refined Result" sent."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from navig.gateway.channels.telegram_refiner import ClarifySession, ClarifyState

    channel = SimpleNamespace(send_message=AsyncMock())
    store = _MemStore()
    store.put("rfn_pending:7:7", {"session_key": "rfn:x"}, ttl=1)
    engine = RefinementEngine(channel=channel, cb_store=store)
    session = ClarifySession(
        state=ClarifyState.CONFIRMING.value,
        original_text="draft text",
        topic="",
        questions=["Q1?"],
        answers={"0": "a"},
        current_q=1,
        refined_text=None,
        session_key="rfn:x",
        chat_id=7,
        user_id=7,
        message_id=None,
    )
    monkeypatch.setattr(
        gen_mod,
        "run_llm",
        lambda m, **k: _Result("", "error:NoProvider: no provider configured"),
    )

    await engine.refine(session)

    texts = [c.args[1] for c in channel.send_message.call_args_list]
    assert any("LLM error during refinement" in t for t in texts), texts
    assert not any("Refined Result" in t for t in texts), "an empty result was announced as refined"
    assert session.state != ClarifyState.DONE.value, "a failed call marked the session DONE"
    assert store.get("rfn_pending:7:7") is not None, "the pending listener was cleared on failure"
