"""Session compaction asks the ROUTER for a summary, not a model literally named "fast".

``_summarize_messages`` passed ``model="fast"`` — a model OVERRIDE, which bypasses the
router and parses as ``openrouter:fast``. Everywhere but an OpenRouter account with a
model called "fast" the call raised, and compaction stored the placeholder
``[N earlier messages compacted]`` instead of a summary.
"""

from __future__ import annotations

from navig.gateway.session_manager import SessionManager


async def test_compaction_summary_routes_through_the_summarize_mode(tmp_path, monkeypatch):
    calls: list[dict] = []

    def fake_generate(**kwargs):
        calls.append(kwargs)
        return "  They agreed to rotate the key.  "

    monkeypatch.setattr("navig.llm.generate.llm_generate", fake_generate)
    sm = SessionManager(tmp_path)

    summary = await sm._summarize_messages(
        [{"role": "user", "content": "rotate the key"}, {"role": "assistant", "content": "ok"}]
    )

    assert summary == "They agreed to rotate the key."
    assert len(calls) == 1
    assert calls[0]["model_override"] is None
    assert calls[0]["mode"] == "summarize"
    assert calls[0]["effort"] == "low"
