"""The Ollama model probe must target a real base URL when called with no argument.

Every router call site invokes ``_check_ollama_models()`` bare. With a ``None`` default
the request went to ``None/api/tags``, the error was swallowed, and no installed Ollama
model was ever discovered.
"""

from __future__ import annotations

import pytest

from navig.llm import router as R

pytestmark = pytest.mark.unit


class _Resp:
    status_code = 200

    def json(self):
        return {"models": [{"name": "llama3:8b"}]}


def test_bare_probe_uses_the_configured_ollama_base(monkeypatch):
    import httpx

    seen: list[str] = []

    def _get(url, **_kw):
        seen.append(url)
        return _Resp()

    monkeypatch.setattr(httpx, "get", _get)
    monkeypatch.setattr(R, "ollama_base_url", lambda: "http://ollama.test:11434/")
    monkeypatch.setattr(R, "_ollama_model_cache", None)
    monkeypatch.setattr(R, "_ollama_cache_ts", 0.0)

    models = R._check_ollama_models()

    assert seen == ["http://ollama.test:11434/api/tags"]
    assert models.get("llama3") is True
