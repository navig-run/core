"""Crash reports are grouped by cause, and never repeat what the operator typed."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from navig.core.crash_handler import CrashHandler


@pytest.fixture()
def handler(tmp_path):
    h = CrashHandler()
    h._log_dir = tmp_path
    return h


def _write(handler, name, *, argv, message="database is locked", hours_ago=1.0):
    when = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    (handler._log_dir / f"crash-{name}.json").write_text(
        json.dumps(
            {
                "timestamp": when.isoformat(),
                "exception_type": "OperationalError",
                "exception_message": message,
                "system": {"argv": ["navig", *argv]},
            }
        ),
        encoding="utf-8",
    )


def test_the_same_cause_is_one_group_and_the_most_frequent_comes_first(handler):
    _write(handler, "1", argv=["mail", "list"], message="other")
    _write(handler, "2", argv=["todo", "add", "a"])
    _write(handler, "3", argv=["todo", "add", "b"])
    groups = handler.recent_crashes()
    assert [(g["command"], g["count"]) for g in groups] == [("navig todo add", 2), ("navig mail list", 1)]
    assert groups[0]["error"] == "OperationalError: database is locked"


def test_what_the_operator_typed_is_not_repeated(handler):
    _write(handler, "1", argv=["ask", "My secret plan"])
    assert handler.recent_crashes()[0]["command"] == "navig ask"


def test_old_and_unreadable_reports_are_left_out(handler):
    _write(handler, "1", argv=["todo", "list"], hours_ago=30)
    (handler._log_dir / "crash-2.json").write_text("{torn", encoding="utf-8")
    assert handler.recent_crashes() == []


def test_doctor_shows_a_crash_as_a_warning(handler, monkeypatch):
    from navig.commands import doctor

    _write(handler, "1", argv=["todo", "list"])
    monkeypatch.setattr("navig.core.crash_handler._canonical_log_dir", lambda: handler._log_dir)
    rows = [r for r in doctor.check_config_health() if "Crashes" in str(r[0]) or "Crashes" in str(r[2])]
    assert len(rows) == 1
    assert rows[0][1] is False
    assert "navig todo list crashed 1×" in str(rows[0])
