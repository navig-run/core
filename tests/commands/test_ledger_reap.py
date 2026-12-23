"""
Surfaces for the in-flight reaper (Task 2): ``navig ledger reap`` records
interrupted operations honestly, and ``navig doctor`` (check_ledger) reports
them read-only without mutating the ledger.
"""

from __future__ import annotations

import json
import os
import types

import pytest

from navig import operation_inflight as inflight
from navig.operation_recorder import OperationRecorder, OperationStatus, OperationType

pytestmark = pytest.mark.integration

_DEAD_PID = 999_999


def _mark(recorder: OperationRecorder, command: str, *, pid: int) -> None:
    rec = recorder.start_operation(command, OperationType.LOCAL_COMMAND)
    inflight.write_marker(
        recorder.history_dir,
        op_id=rec.id,
        command=rec.command,
        host=None,
        operation_type=rec.operation_type.value,
        working_dir="/tmp",
        pid=pid,
    )


@pytest.fixture
def recorder(tmp_path, monkeypatch) -> OperationRecorder:
    rec = OperationRecorder(history_dir=tmp_path)
    # Both the ledger command and the doctor check resolve the recorder lazily
    # via get_operation_recorder(); point both at our isolated temp recorder.
    monkeypatch.setattr("navig.operation_recorder.get_operation_recorder", lambda: rec)
    return rec


# ---------------------------------------------------------------------------
# navig ledger reap
# ---------------------------------------------------------------------------


def test_ledger_reap_records_interrupted(recorder, capsys):
    from navig.commands.ledger import ledger_reap

    _mark(recorder, "navig db drop --host prod", pid=_DEAD_PID)
    ctx = types.SimpleNamespace(obj={})

    ledger_reap(ctx, older_than=0.0, dry_run=False, json_out=True)

    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 1
    assert out["dry_run"] is False
    ops = recorder.get_last_n(10)
    assert len(ops) == 1
    assert ops[0].status is OperationStatus.INTERRUPTED


def test_ledger_reap_dry_run_records_nothing(recorder, capsys):
    from navig.commands.ledger import ledger_reap

    _mark(recorder, "navig db drop --host prod", pid=_DEAD_PID)
    ctx = types.SimpleNamespace(obj={})

    ledger_reap(ctx, older_than=0.0, dry_run=True, json_out=True)

    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 1
    assert out["dry_run"] is True
    assert not recorder.history_file.exists()  # nothing recorded
    assert len(recorder.iter_inflight()) == 1  # marker still present


def test_ledger_reap_leaves_running_op_alone(recorder, capsys):
    from navig.commands.ledger import ledger_reap

    _mark(recorder, "navig backup run", pid=os.getpid())  # this test process = alive
    ctx = types.SimpleNamespace(obj={})

    ledger_reap(ctx, older_than=0.0, dry_run=False, json_out=True)

    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 0
    assert not recorder.history_file.exists()


# ---------------------------------------------------------------------------
# The count itself — one rule, shared by `ledger show`, `navig doctor` and `reap`
# ---------------------------------------------------------------------------


def _completed_with_lingering_marker(recorder: OperationRecorder) -> None:
    """An operation that DID write its line, plus a marker the completion left behind."""
    rec = recorder.start_operation("navig repo lock check", OperationType.LOCAL_COMMAND)
    recorder.complete_operation(rec, success=True)
    inflight.write_marker(
        recorder.history_dir,
        op_id=rec.id,
        command=rec.command,
        host=None,
        operation_type=rec.operation_type.value,
        working_dir="/tmp",
        pid=_DEAD_PID,
    )


def test_in_flight_summary_counts_only_operations_with_no_line(recorder):
    """A dead marker whose line already exists is stale bookkeeping, not a missing op.

    This is the NEURON 2026-10-26 discrepancy: `ledger show` said "12 never
    completed", `reap` reaped one. Eleven markers belonged to operations that had
    already recorded their line.
    """
    _completed_with_lingering_marker(recorder)
    _mark(recorder, "navig db drop --host prod", pid=_DEAD_PID)  # genuinely interrupted

    assert recorder.in_flight_summary() == (0, 1)


def test_in_flight_summary_counts_a_running_operation_once(recorder):
    _completed_with_lingering_marker(recorder)
    _mark(recorder, "navig backup run", pid=os.getpid())

    assert recorder.in_flight_summary() == (1, 0)


def test_doctor_reports_the_same_interrupted_count_in_flight_summary_does(recorder):
    from navig.commands.doctor import check_ledger

    _completed_with_lingering_marker(recorder)
    _mark(recorder, "navig db drop --host prod", pid=_DEAD_PID)

    rows = {row.label: row for row in check_ledger()}

    assert set(rows) == {"Interrupted ops"}, "the stale marker must not invent a row"
    assert rows["Interrupted ops"][1] is False  # a real, non-green finding
    assert "1 operation(s) never completed" in rows["Interrupted ops"].detail


# ---------------------------------------------------------------------------
# navig doctor — check_ledger (read-only detection)
# ---------------------------------------------------------------------------


def test_check_ledger_empty_when_no_markers(recorder):
    from navig.commands.doctor import check_ledger

    assert check_ledger() == []


def test_check_ledger_reports_interrupted_and_running(recorder):
    from navig.commands.doctor import check_ledger

    _mark(recorder, "navig db drop --host prod", pid=_DEAD_PID)  # interrupted
    _mark(recorder, "navig backup run", pid=os.getpid())  # running

    rows = check_ledger()
    labels = {row[0]: row for row in [(r.label, r) for r in rows]}  # label -> row

    assert "Interrupted ops" in labels
    interrupted_row = labels["Interrupted ops"][1]
    assert interrupted_row[1] is False  # a real, non-green finding
    assert "never completed" in interrupted_row[2]

    assert "In-flight ops" in labels
    running_row = labels["In-flight ops"][1]
    assert running_row[1] is True  # running is a healthy/informational green

    # Detection is read-only: doctor must NOT have recorded anything.
    assert not recorder.history_file.exists()
    assert len(recorder.iter_inflight()) == 2


def test_check_ledger_warns_when_the_marker_dir_cannot_be_scanned(recorder, monkeypatch):
    """An unscannable marker directory used to read as "no interrupted operations": both
    iter_markers() and OperationRecorder.iter_inflight() turn the OSError into [], so the
    doctor's own except never ran and the section silently disappeared."""
    from pathlib import Path

    from navig.commands.doctor import check_ledger

    _mark(recorder, "navig db drop --host prod", pid=_DEAD_PID)
    real_glob = Path.glob

    def failing_glob(self, pattern, *a, **kw):
        if self == inflight.inflight_dir(recorder.history_dir):
            raise PermissionError("marker dir unreadable")
        return real_glob(self, pattern, *a, **kw)

    monkeypatch.setattr(Path, "glob", failing_glob)

    rows = check_ledger()
    assert len(rows) == 1, rows
    assert rows[0].label == "Ledger"
    assert rows[0][1] is False
    assert "COULD NOT VERIFY" in rows[0][2]
