"""finish_sessions.py — what the session finisher changes must reach the Recall bank.

Subject: ``tools/sessions/finish_sessions.py`` (non-core, so the INVARIANT_GUARDS edge in
``scripts/ci-local.mjs`` + its pin are what select this file when the script changes).
Pure helpers only: no Playwright, no VS Code, no real bank — the subprocess and the
transcript glob are injected per test.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

_SUBJECT = Path(__file__).resolve().parents[3] / "tools" / "sessions" / "finish_sessions.py"


def _load():
    assert _SUBJECT.is_file(), f"subject missing: {_SUBJECT}"
    spec = importlib.util.spec_from_file_location("finish_sessions_under_test", _SUBJECT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _rewrite(p: Path, content: str, after_ns: int) -> None:
    """Rewrite and FORCE an mtime newer than after_ns — two writes inside one filesystem
    timestamp quantum share st_mtime_ns, which would hide a real change (measured)."""
    p.write_text(content, encoding="utf-8")
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, max(st.st_mtime_ns, after_ns + 5_000_000)))


@pytest.fixture(scope="module")
def fs():
    return _load()


def test_transcript_files_are_top_level_and_config_dir_aware(fs, tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "cfg"
    sub = cfg / "projects" / "E--proj-alpha"
    sub.mkdir(parents=True)
    (sub / "aaaaaaaa-0000-0000-0000-000000000000.jsonl").write_text("{}", encoding="utf-8")
    (sub / "nested").mkdir()
    (sub / "nested" / "bbbbbbbb-0000-0000-0000-000000000000.jsonl").write_text("{}", encoding="utf-8")
    home = tmp_path / "home"
    (home / ".claude" / "projects" / "slug").mkdir(parents=True)
    (home / ".claude" / "projects" / "slug" / "cccccccc-0000-0000-0000-000000000000.jsonl") \
        .write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("USERPROFILE", str(home))  # Path.home() on Windows
    monkeypatch.setenv("HOME", str(home))  # Path.home() on POSIX

    files = [p.name for p in fs.transcript_files()]
    assert "aaaaaaaa-0000-0000-0000-000000000000.jsonl" in files
    assert "cccccccc-0000-0000-0000-000000000000.jsonl" in files
    assert all("nested" not in p for p in files)  # subagent transcripts are Recall's own job
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")


def test_snapshot_and_changed_detect_writes_but_never_extracts_everything(fs, tmp_path: Path) -> None:
    a = tmp_path / "a.jsonl"
    b = tmp_path / "b.jsonl"
    a.write_text("{}", encoding="utf-8")
    b.write_text("{}", encoding="utf-8")
    before = fs.snapshot([a])
    assert str(b) not in before  # b did not exist when the run started

    assert fs.changed_paths([a, b], before) == [b]  # new file changed
    _rewrite(a, "{\"x\": 1}", before[str(a)])  # rewritten in place
    assert [p.name for p in fs.changed_paths([a], before)] == ["a.jsonl"]
    assert fs.changed_paths([a, b], before)  # both now differ

    # an empty/unreadable snapshot means NOTHING is extracted — the safe direction
    assert fs.changed_paths([a, b], {}) == []


def test_source_ids_are_recall_cc_ids(fs, tmp_path: Path) -> None:
    p = tmp_path / "11111111-2222-3333-4444-555555555555.jsonl"
    assert fs.source_ids_for([p]) == ["cc:11111111-2222-3333-4444-555555555555"]


def test_extract_changed_ingests_then_extracts_with_the_live_flag(fs, tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    a = tmp_path / "aaaaaaaa-0000-0000-0000-000000000000.jsonl"
    a.write_text("{}", encoding="utf-8")
    before = fs.snapshot([a])
    _rewrite(a, "{\"later\": true}", before[str(a)])  # the finish run wrote to it

    calls: list[list[str]] = []

    def fake_recall(argv: list[str], *, timeout: float = 600.0) -> tuple[int, str]:
        calls.append(argv)
        return 0, "ok"

    ingested: list[list[Path]] = []
    monkeypatch.setattr(fs, "transcript_files", lambda: [a])
    monkeypatch.setattr(fs, "ingest_changed", lambda paths: ingested.append(paths) or (0, "ok"))
    monkeypatch.setattr(fs, "run_recall", fake_recall)
    rep = fs.extract_changed(before, budget=1.5, settle=0.0)

    assert rep["ok"] is True and rep["changed_sources"] == 1
    assert rep["source_ids"] == ["cc:aaaaaaaa-0000-0000-0000-000000000000"]
    assert ingested == [[a]]  # only what changed, and before the extraction
    assert calls[0][:4] == ["extract", "--include-live", "--budget", "1.5"]
    assert "cc:aaaaaaaa-0000-0000-0000-000000000000" in calls[0]


def test_extract_changed_stops_when_ingest_fails(fs, tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    a = tmp_path / "a.jsonl"
    a.write_text("{}", encoding="utf-8")
    before = fs.snapshot([a])
    _rewrite(a, "{\"later\": 1}", before[str(a)])
    calls: list[list[str]] = []

    def fake_recall(argv: list[str], *, timeout: float = 600.0) -> tuple[int, str]:
        calls.append(argv)
        return 0, "ok"

    monkeypatch.setattr(fs, "transcript_files", lambda: [a])
    monkeypatch.setattr(fs, "ingest_changed", lambda paths: (3, "ingest exploded"))
    monkeypatch.setattr(fs, "run_recall", fake_recall)
    rep = fs.extract_changed(before, budget=1.0, settle=0.0)

    assert rep["ingest_rc"] == 3 and "extract" not in rep
    assert calls == []  # never extracts a source the bank has not ingested


def test_run_recall_failure_is_a_reported_tuple_not_an_exception(fs, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any):  # noqa: ANN001, ANN002
        raise OSError("no python")

    monkeypatch.setattr(fs.subprocess, "run", boom)
    rc, out = fs.run_recall(["status"])
    assert rc == -1 and "OSError" in out


def test_cdp_frames_only_targets_claude_code_webviews(fs, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    import urllib.request

    def target(tid: str, ext: str) -> dict:
        return {"type": "iframe", "id": tid, "webSocketDebuggerUrl": f"ws://x/{tid}",
                "url": f"vscode-webview://{tid}/index.html?extensionId={ext}&purpose=webviewView"}

    body = json.dumps([target("a", "Anthropic.claude-code"), target("b", "navig.navig-prompts")])
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: io.BytesIO(body.encode()))
    assert [f.ws_url for f in fs.cdp_frames("http://127.0.0.1:9")] == ["ws://x/a"]
