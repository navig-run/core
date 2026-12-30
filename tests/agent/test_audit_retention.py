"""``audit.db`` promised 90-day retention and nothing ever ran it.

Old events now move to a compressed archive. What matters is that no event can be lost: a row
leaves the database only after its archived copy has been read back.
"""

from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from navig.agent import retention
from navig.agent.retention import run_audit_retention
from navig.store.audit import AuditStore
from navig.store.base import _to_utc_iso


@pytest.fixture(autouse=True)
def _incidents(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    import navig.core.incidents as incidents

    seen: list[dict] = []
    monkeypatch.setattr(incidents, "record", lambda event, **data: seen.append({"event": event, **data}))
    monkeypatch.delenv(retention.FORCE_ENV, raising=False)
    return seen


def _store(tmp_path: Path, ages: list[float]) -> AuditStore:
    store = AuditStore(tmp_path / "audit.db")
    now = datetime.now(timezone.utc)
    for n, age in enumerate(ages):
        row = store.log_event("local_command", details={"command": f"cmd {n} \u00e9"}, host="h")
        store._write(
            "UPDATE audit_events SET timestamp = ? WHERE id = ?",
            (_to_utc_iso(now - timedelta(days=age)), row),
        )
    return store


def _rows(store: AuditStore) -> list[dict]:
    return [dict(r) for r in store._read_all("SELECT * FROM audit_events ORDER BY id")]


def _run(tmp_path: Path, config: dict | None = None, **kw):
    return run_audit_retention(
        db_path=tmp_path / "audit.db", archive_dir=tmp_path / "arc", config=config or {}, **{"force": True, **kw}
    )


def test_old_events_move_to_the_archive_unchanged(tmp_path: Path, _incidents: list[dict]) -> None:
    store = _store(tmp_path, [200, 100, 91, 89, 0])
    before = _rows(store)

    report = _run(tmp_path)

    assert report.archived == 3 and not report.error
    with gzip.open(report.archive, "rt", encoding="utf-8") as fh:
        archived = [json.loads(line) for line in fh]
    assert archived + _rows(store) == before
    assert [i["audit_events"] for i in _incidents] == [3]


def test_deletes_everything_archived_across_batches(tmp_path: Path) -> None:
    store = _store(tmp_path, [120] * 7 + [1])
    count, path = store.archive_older_than(90, tmp_path / "arc", batch=3)
    assert count == 7 and path is not None
    assert len(_rows(store)) == 1


@pytest.mark.parametrize("where", ["read_back", "replace"])
def test_a_failed_archive_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _incidents: list[dict], where: str
) -> None:
    store = _store(tmp_path, [200, 150, 1])
    before = _rows(store)

    def boom(*_a, **_k):
        raise OSError("disk full")

    target = "gzip.open" if where == "read_back" else "os.replace"
    monkeypatch.setattr(f"navig.store.audit.{target}", boom)
    report = _run(tmp_path)

    assert "disk full" in report.error
    assert _rows(store) == before
    assert list((tmp_path / "arc").iterdir()) == []
    assert _incidents[0]["failed"] == 1


def test_waits_for_a_week_past_the_window(tmp_path: Path) -> None:
    store = _store(tmp_path, [95, 1])
    assert _run(tmp_path).skipped_reason == "nothing old enough"
    assert len(_rows(store)) == 2
    assert not (tmp_path / "arc").exists()


def test_window_is_configurable_and_never_zero(tmp_path: Path) -> None:
    store = _store(tmp_path, [30, 0.5])
    assert _run(tmp_path, {"retention.audit_days": 0}).archived == 1
    assert len(_rows(store)) == 1


@pytest.mark.parametrize("config,force", [({"retention.enabled": "false"}, True), ({}, False)])
def test_disabled_or_under_pytest_does_nothing(tmp_path: Path, config: dict, force: bool) -> None:
    store = _store(tmp_path, [200])
    assert _run(tmp_path, config, force=force).skipped_reason
    assert len(_rows(store)) == 1


def test_no_audit_log_is_not_created(tmp_path: Path) -> None:
    assert _run(tmp_path).skipped_reason == "no audit log"
    assert not (tmp_path / "audit.db").exists()


def test_guard_sweep_runs_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A PC without a gateway has no other caller."""
    from typer.testing import CliRunner

    from navig.commands import guard

    calls: list[object] = []
    monkeypatch.setattr(guard, "sweep_once", lambda **_k: {"killed": 0, "skipped": 0, "skip_reasons": []})
    monkeypatch.setattr(
        retention,
        "run_audit_retention",
        lambda **k: calls.append(k) or retention.AuditRetentionReport(archived=4, archive="x.gz"),
    )
    result = CliRunner().invoke(guard.guard_app, ["sweep"])
    assert result.exit_code == 0, result.output
    assert "4 old events archived" in result.output
    assert CliRunner().invoke(guard.guard_app, ["sweep", "--dry-run"]).exit_code == 0
    assert len(calls) == 1
