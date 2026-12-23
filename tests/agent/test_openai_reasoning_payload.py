"""The agent's own OpenAI request paths sanitize bodies for reasoning models.

gpt-5 / o-series reject `temperature` and `max_tokens` with a hard 400. The provider
clients already ran `_sanitize_openai_body`; the HybridRouter path
(`llm_providers.OpenAIProvider.chat`) and its fallback (`AIClient._chat_api`) did not,
so an advertised gpt-5 tier could never execute through them.
"""

from __future__ import annotations

import types

import pytest

import navig.agent.ai_client as ai_client_module
import navig.agent.llm_providers as llm_providers
from navig.agent.ai_client import AIClient
from navig.agent.llm_providers import OpenAIProvider


class _FakeResponse:
    status = 200
    headers: dict = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return ""

    async def json(self):
        return {"choices": [{"message": {"content": "ok"}}], "usage": {}}


class _CapturingSession:
    closed = False

    def __init__(self):
        self.payloads: list[dict] = []

    def post(self, *args, **kwargs):
        self.payloads.append(kwargs["json"])
        return _FakeResponse()


@pytest.mark.parametrize(
    ("model", "reasoning"), [("gpt-5-mini", True), ("gpt-5", True), ("gpt-4.1", False)]
)
async def test_openai_provider_chat_sanitizes_reasoning_models(monkeypatch, model, reasoning):
    provider = OpenAIProvider(api_key="test")
    session = _CapturingSession()

    async def fake_get_session():
        return session

    async def fake_aiohttp():
        return types.SimpleNamespace(ClientTimeout=lambda **kwargs: kwargs)

    monkeypatch.setattr(provider, "_get_session", fake_get_session)
    monkeypatch.setattr(llm_providers, "_get_aiohttp", fake_aiohttp)

    resp = await provider.chat(model, [{"role": "user", "content": "hi"}], 0.4, 64)

    assert resp.content == "ok"
    sent = session.payloads[0]
    if reasoning:
        assert "temperature" not in sent
        assert "max_tokens" not in sent
        assert sent["max_completion_tokens"] == 64
    else:
        assert sent["temperature"] == 0.4
        assert sent["max_tokens"] == 64


async def test_ai_client_chat_api_sanitizes_reasoning_models(monkeypatch):
    client = AIClient(api_key="test", model="gpt-5-mini", provider="openai")
    session = _CapturingSession()

    async def fake_get_session():
        return session

    monkeypatch.setattr(client, "_get_session", fake_get_session)
    monkeypatch.setattr(
        ai_client_module,
        "aiohttp",
        types.SimpleNamespace(ClientTimeout=lambda **kwargs: kwargs),
    )

    result = await client._chat_api([{"role": "user", "content": "hi"}], 0.4, 64)

    assert result == "ok"
    sent = session.payloads[0]
    assert "temperature" not in sent
    assert "max_tokens" not in sent
    assert sent["max_completion_tokens"] == 64
