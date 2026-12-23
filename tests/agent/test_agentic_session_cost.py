"""The main agentic loop records its usage in the persistent session tracker.

Regression: `run_agentic` recorded every turn's tokens only into its per-run in-memory
`CostTracker`, which dies with the run. `navig cost history` reads the process-wide
session tracker, which only `llm/generate.py` and `agent/decide.py` fed — so the main LLM
usage of `navig do` and gateway conversations never appeared there.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig.cost_tracker import SessionCostTracker


def _fake_llm_config():
    return SimpleNamespace(
        provider="openrouter",
        model="openai/gpt-4o",
        temperature=0.2,
        max_tokens=512,
        base_url=None,
    )


def _patch_agent_env(monkeypatch):
    class _Registry:
        def get_openai_schemas(self, toolsets):
            return []

        def available_names(self, toolsets):
            return []

        def dispatch(self, name, args, vault_injector=None):
            return ""

    monkeypatch.setattr("navig.agent.tools.register_all_tools", lambda: None)
    monkeypatch.setattr("navig.agent.agent_tool_registry._AGENT_REGISTRY", _Registry())
    monkeypatch.setattr("navig.llm.router.suggest_toolsets", lambda user_input: [])
    monkeypatch.setattr("navig.llm.router.resolve_llm", lambda mode="coding": _fake_llm_config())
    monkeypatch.setattr("navig.providers.get_builtin_provider", lambda name: object())


@pytest.mark.asyncio
async def test_run_agentic_feeds_the_session_cost_tracker(monkeypatch, tmp_path):
    from navig.agent.conv import ConversationalAgent

    _patch_agent_env(monkeypatch)
    # Keep the latency ledger off the operator's real config dir.
    monkeypatch.setattr("navig.agent.turn_latency._path", lambda: tmp_path / "ledger.jsonl")

    session = SessionCostTracker(session_id="t", config={"enabled": True, "persist": False})
    monkeypatch.setattr("navig.cost_tracker.get_session_tracker", lambda: session)

    class _FakeClient:
        async def complete(self, request):
            return SimpleNamespace(
                content="done",
                tool_calls=None,
                usage={"prompt_tokens": 120, "completion_tokens": 30},
                cache_read_input_tokens=7,
            )

    monkeypatch.setattr(
        "navig.providers.create_client",
        lambda provider_cfg, api_key=None, timeout=120.0, **kwargs: _FakeClient(),
    )

    result = await ConversationalAgent().run_agentic(message="summarise this", max_iterations=3)
    assert result == "done"
    assert session.total_tokens() == (120, 30, 7), (
        "the agentic turn's usage never reached the session tracker `navig cost history` reads"
    )
