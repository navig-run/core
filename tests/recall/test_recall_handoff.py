"""The finish hand-off (`navig.recall.handoff`): what changed during a run reaches the bank —
gated twice (read_local, then extract.remote), refused outright under pytest by default, and
never allowed to fail the caller."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from navig.recall import handoff

sys.path.insert(0, str(Path(__file__).parent))
from test_recall import CC  # noqa: E402


def _rewrite(p: Path, content: str, after_ns: int) -> None:
    """APPEND *content* and FORCE an mtime newer than after_ns — the case under test is a
    session that wrote more lines during the run, so the existing turns must survive.

    Two writes inside one filesystem timestamp quantum share st_mtime_ns, which would hide
    a real change (measured), hence the forced mtime.
    """
    p.write_text(p.read_text(encoding="utf-8") + content + "\n", encoding="utf-8")
    st = p.stat()
    os_utime(p, ns=(st.st_atime_ns, max(st.st_mtime_ns, after_ns + 5_000_000)))


def os_utime(p: Path, *, ns: tuple[int, int]) -> None:
    import os

    os.utime(p, ns=ns)


def test_pytest_is_refused_by_default() -> None:
    out = handoff.extract_changed({"any": 1}, settle=0.0)
    assert "pytest" in out["skipped"] and out["changed_sources"] == 0


def test_read_local_off_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handoff, "_TEST_HOOK_ALLOW", True)
    monkeypatch.setattr(handoff, "_gate", lambda key, default=False: False)

    class _Bomb:
        def __init__(self, *a, **k):  # noqa: ANN002, ANN003
            raise AssertionError("read_local is off: Ingestor must never be constructed")

    monkeypatch.setattr("navig.recall.ingest.Ingestor", _Bomb)
    out = handoff.extract_changed({"x": 1}, settle=0.0)
    assert "read_local" in out["skipped"]


def test_ingested_but_not_extracted_when_remote_is_off(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))  # isolate the bank
    monkeypatch.setattr(handoff, "_TEST_HOOK_ALLOW", True)
    gates = {"recall.read_local": True, "recall.extract.remote": False}
    monkeypatch.setattr(handoff, "_gate", lambda key, default=False: gates.get(key, False))
    session = CC().user("ship the thing").say("shipping it").write(tmp_path / "claude")
    # Discovery is pinned to THIS transcript: extract_changed() would otherwise list the
    # operator's real ~/.claude transcripts, and changed_paths() would call every one of
    # them "new" because the snapshot below holds only the temp session.
    monkeypatch.setattr(handoff, "transcript_files", lambda: [session])
    before = handoff.snapshot([session])
    _rewrite(session, '{"extra": "line"}', before[str(session)])

    out = handoff.extract_changed(before, settle=0.0, budget=0.5)

    assert out["changed_sources"] == 1 and out["source_ids"] == [f"cc:{session.stem}"]
    assert out["ingested"]["turns_added"] >= 1  # local reading happened…
    assert "extracted" not in out and "remote" in out["skipped"]  # …the model never ran


def test_remote_on_runs_extraction_with_the_live_sources_and_budget(tmp_path: Path,
                                                                   monkeypatch) -> None:
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(handoff, "_TEST_HOOK_ALLOW", True)
    gates = {"recall.read_local": True, "recall.extract.remote": True}
    monkeypatch.setattr(handoff, "_gate", lambda key, default=False: gates.get(key, False))
    session = CC().user("an idea worth keeping").say("yes").write(tmp_path / "claude")
    monkeypatch.setattr(handoff, "transcript_files", lambda: [session])  # never the real bank
    before = handoff.snapshot([session])
    _rewrite(session, '{"more": 1}', before[str(session)])

    seen: dict = {}
    fake_report = SimpleNamespace(calls=2, items=9, records_created=4, records_updated=0,
                                  cost_usd=0.0123, cached=1, parse_errors=0, stopped="")

    def _fake_run(ingestor, opts, **kwargs):
        seen["include_live"] = opts.include_live
        seen["source_ids"] = opts.source_ids
        seen["budget"] = opts.budget_usd
        seen["day_cap"] = opts.day_cap_usd
        return fake_report

    monkeypatch.setattr("navig.recall.extract.run_extraction", _fake_run)
    out = handoff.extract_changed(before, settle=0.0, budget=0.75)

    assert out["ok"] is True and out["extracted"]["calls"] == 2
    assert seen["include_live"] is True  # a just-finished session is exactly the target
    assert seen["source_ids"] == (f"cc:{session.stem}",)
    assert seen["budget"] == 0.75 and seen["day_cap"] > 0  # the daily cap still applies
    assert out["ingested"]["turns_added"] >= 1


def test_nothing_changed_is_a_quiet_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handoff, "_TEST_HOOK_ALLOW", True)
    gates = {"recall.read_local": True, "recall.extract.remote": True}
    monkeypatch.setattr(handoff, "_gate", lambda key, default=False: gates.get(key, False))
    out = handoff.extract_changed({}, settle=0.0)  # an empty snapshot never explodes
    assert out["changed_sources"] == 0 and "no transcript changed" in out["skipped"]


def test_helpers_follow_the_safe_directions() -> None:
    p = Path(__file__).with_name("__no_such_file__.jsonl")
    assert handoff.snapshot([p]) == {}  # unreadable file drops out…
    assert handoff.changed_paths([p], {}) == []  # …and an empty snapshot extracts nothing
    assert handoff.source_ids_for([Path("abc-1234.jsonl")]) == ["cc:abc-1234"]


def test_the_handoff_honors_the_configured_model_and_zero_caps(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(handoff, "_TEST_HOOK_ALLOW", True)
    gates = {"recall.read_local": True, "recall.extract.remote": True}
    monkeypatch.setattr(handoff, "_gate", lambda key, default=False: gates.get(key, False))
    settings = {"recall.extract.provider": "zai", "recall.extract.model": "glm-x",
                "recall.extract.budget_usd_day": 0}
    monkeypatch.setattr("navig.config.get_config_manager", lambda: SimpleNamespace(get=settings.get))
    session = CC().user("an idea").say("yes").write(tmp_path / "claude")
    monkeypatch.setattr(handoff, "transcript_files", lambda: [session])
    before = handoff.snapshot([session])
    _rewrite(session, '{"more": 1}', before[str(session)])
    seen: dict = {}

    def _fake_run(ingestor, opts, **kwargs):
        seen.update(provider=opts.provider, model=opts.model, budget=opts.budget_usd,
                    day_cap=opts.day_cap_usd)
        return SimpleNamespace(calls=0, items=0, records_created=0, records_updated=0,
                               cost_usd=0.0, cached=0, parse_errors=0, stopped="")

    monkeypatch.setattr("navig.recall.extract.run_extraction", _fake_run)
    handoff.extract_changed(before, settle=0.0, budget=0.0)

    assert seen == {"provider": "zai", "model": "glm-x", "budget": 0.0, "day_cap": 0.0}
