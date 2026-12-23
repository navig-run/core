"""ImageEngine: the vision description follows ``user.language``, and the cache keeps
what each analysis actually learned.

* ``/lang Russian`` promises AI summaries follow the setting, but the vision prompt was
  fixed English text, so image descriptions stayed English whatever was configured.
* A result cached under one language must not be served after the language changes.
"""

from __future__ import annotations

from typing import Any

import pytest

from navig.gateway.channels.media_engine import image as image_mod
from navig.gateway.channels.media_engine.media_cache import MediaCache


class _Budget:
    def can_afford(self, service: str, amount: float | None = None) -> bool:
        return True

    def charge(self, service: str, amount: float | None = None) -> None:
        pass


def _fake_httpx(monkeypatch, sent: list[dict[str, Any]], reply: str = "Un chat.") -> None:
    import httpx

    class _Resp:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"content": reply}}]}

    class _Client:
        def __init__(self, *a, **k) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc) -> None:
            return None

        async def post(self, url, headers=None, json=None):
            sent.append(json)
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)


@pytest.fixture
def _vision_key(monkeypatch):
    from navig.gateway.channels.media_engine import credentials

    monkeypatch.setattr(credentials, "provider_key", lambda *a, **k: "sk-test")


def _prompt_text(payload: dict[str, Any]) -> str:
    parts = payload["messages"][0]["content"]
    return " ".join(p.get("text", "") for p in parts if p.get("type") == "text")


async def test_vision_prompt_names_the_configured_language(monkeypatch, _vision_key):
    monkeypatch.setattr("navig.core.language.resolve_language", lambda *a, **k: "Russian")
    sent: list[dict[str, Any]] = []
    _fake_httpx(monkeypatch, sent)

    assert await image_mod._stage_vision(b"img", _Budget()) == "Un chat."

    assert sent, "the vision request was never sent"
    assert "Russian" in _prompt_text(sent[0])


async def test_a_description_cached_in_another_language_is_not_served(monkeypatch, tmp_path):
    cache = MediaCache(namespace="image", cache_root=tmp_path)
    data = b"same image"
    cache.put(
        MediaCache.key(data),
        {"description": "A cat.", "card": "<b>cat</b>", "language": "English"},
    )
    monkeypatch.setattr("navig.core.language.resolve_language", lambda *a, **k: "Russian")
    calls: list[bytes] = []

    async def _vision(file_bytes, budget):
        calls.append(file_bytes)
        return "Кошка."

    monkeypatch.setattr(image_mod, "_stage_vision", _vision)
    monkeypatch.setattr(image_mod, "_stage_ocr", lambda _b: None)

    async def _none(*_a, **_k):
        return None

    monkeypatch.setattr(image_mod, "_stage_serpapi", _none)
    monkeypatch.setattr(image_mod, "_stage_landmark", _none)

    result = await image_mod.ImageEngine(budget=_Budget(), cache=cache).analyze(data)

    assert calls, "an English description was served after switching to Russian"
    assert result["description"] == "Кошка."
    assert result["cached"] is False


def _stub_stages(monkeypatch, *, ocr: str | None, calls: dict[str, int]) -> None:
    async def _vision(file_bytes, budget):
        calls["vision"] = calls.get("vision", 0) + 1
        return None  # vision unavailable / over budget

    def _ocr(_b):
        calls["ocr"] = calls.get("ocr", 0) + 1
        return ocr

    async def _serp(file_bytes, budget):
        calls["serpapi"] = calls.get("serpapi", 0) + 1
        return None

    async def _landmark(file_bytes, budget):
        return None

    monkeypatch.setattr(image_mod, "_stage_vision", _vision)
    monkeypatch.setattr(image_mod, "_stage_ocr", _ocr)
    monkeypatch.setattr(image_mod, "_stage_serpapi", _serp)
    monkeypatch.setattr(image_mod, "_stage_landmark", _landmark)
    monkeypatch.setattr("navig.core.language.resolve_language", lambda *a, **k: None)


async def test_a_description_less_but_successful_analysis_is_a_cache_hit(monkeypatch, tmp_path):
    """Vision unavailable, OCR found text: the second call must not re-run (and re-pay)
    every stage, SerpAPI included."""
    calls: dict[str, int] = {}
    _stub_stages(monkeypatch, ocr="EXIT 12", calls=calls)
    engine = image_mod.ImageEngine(
        budget=_Budget(), cache=MediaCache(namespace="image", cache_root=tmp_path)
    )

    first = await engine.analyze(b"a sign")
    second = await engine.analyze(b"a sign")

    assert first["ocr_text"] == "EXIT 12"
    assert second["cached"] is True
    assert calls["serpapi"] == 1, "a cached OCR result re-ran the paid SerpAPI stage"


async def test_an_analysis_where_every_stage_failed_is_not_cached(monkeypatch, tmp_path):
    calls: dict[str, int] = {}
    _stub_stages(monkeypatch, ocr=None, calls=calls)
    engine = image_mod.ImageEngine(
        budget=_Budget(), cache=MediaCache(namespace="image", cache_root=tmp_path)
    )

    await engine.analyze(b"blank")
    again = await engine.analyze(b"blank")

    assert again["cached"] is False
    assert calls["vision"] == 2


async def test_a_legacy_entry_without_a_description_is_still_reanalysed(monkeypatch, tmp_path):
    """Unversioned description-less entries are the poisoned 'nothing to see' results."""
    cache = MediaCache(namespace="image", cache_root=tmp_path)
    cache.put(MediaCache.key(b"old"), {"description": None, "ocr_text": None, "card": "x"})
    calls: dict[str, int] = {}
    _stub_stages(monkeypatch, ocr="text", calls=calls)

    result = await image_mod.ImageEngine(budget=_Budget(), cache=cache).analyze(b"old")

    assert result["cached"] is False
    assert calls["vision"] == 1
