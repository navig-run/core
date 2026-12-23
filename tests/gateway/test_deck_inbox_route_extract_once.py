"""A deck inbox route extracts a binary ONCE.

A failed extraction stage is deliberately not cached (so a later request retries it), which
meant one ``_route_file`` call ran the failed OCR/STT/ffmpeg stage twice: once to classify,
once to render the routed markdown. The route now reuses its single extraction result.
"""

from __future__ import annotations

import pytest

from navig.inbox.extract import ExtractPolicy

pytestmark = pytest.mark.integration


def test_route_file_runs_a_failing_binary_stage_once(tmp_path, monkeypatch):
    import navig.gateway.deck.routes.inbox as inbox
    import navig.inbox.extract as extract_mod
    import navig.inbox.extract_hook as extract_hook

    root = tmp_path / "proj"
    inbox_dir = root / ".navig" / "wiki" / "inbox"
    inbox_dir.mkdir(parents=True)
    monkeypatch.setattr("navig.platform.paths.data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr("navig.spaces.resolver.discover_space_paths", lambda: {})
    monkeypatch.setattr("navig.inbox.store._DEFAULT_DB", tmp_path / "data" / "inbox.db")
    # No content cache: the regression is about repeated work inside ONE request.
    monkeypatch.setattr(extract_hook, "_cache", None)
    monkeypatch.setattr(extract_hook, "_cache_failed", True)
    monkeypatch.setattr(ExtractPolicy, "from_config", classmethod(lambda cls: ExtractPolicy()))

    calls: list[str] = []

    def _failing_stage(p, raw, policy, budget, res):
        calls.append(p.name)
        raise TimeoutError("ocr timed out")

    monkeypatch.setattr(extract_mod, "_extract_image", _failing_stage)

    source = inbox_dir / "scan.png"
    source.write_bytes(b"\x89PNG\r\n\x1a\nnot-really-an-image")

    summary = inbox._route_file(source, root, category="wiki/knowledge")

    assert calls == ["scan.png"]
    assert summary["category"] == "wiki/knowledge"
