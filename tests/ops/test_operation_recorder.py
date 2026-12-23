"""Tests for navig.operation_recorder — recorder, context manager, helpers."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_recorder(tmp_path: Path):
    from navig.operation_recorder import OperationRecorder

    return OperationRecorder(history_dir=tmp_path)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class TestOperationType:
    def test_values_are_strings(self):
        from navig.operation_recorder import OperationType

        assert OperationType.FILE_CREATE == "file_create"
        assert OperationType.REMOTE_COMMAND == "remote_command"
        assert OperationType.DATABASE_QUERY == "database_query"
        assert OperationType.OTHER == "other"

    def test_all_members_present(self):
        from navig.operation_recorder import OperationType

        names = {m.name for m in OperationType}
        for expected in (
            "FILE_CREATE", "FILE_DELETE", "FILE_MODIFY", "REMOTE_COMMAND",
            "LOCAL_COMMAND", "DATABASE_QUERY", "HOST_SWITCH", "OTHER",
        ):
            assert expected in names


class TestOperationStatus:
    def test_values(self):
        from navig.operation_recorder import OperationStatus

        assert OperationStatus.SUCCESS == "success"
        assert OperationStatus.FAILED == "failed"
        assert OperationStatus.PENDING == "pending"


# ---------------------------------------------------------------------------
# OperationRecord
# ---------------------------------------------------------------------------


class TestOperationRecord:
    def _make(self, **kwargs):
        from navig.operation_recorder import OperationRecord

        defaults = dict(id="op-123", command="navig run ls", timestamp="2025-01-01T00:00:00Z")
        defaults.update(kwargs)
        return OperationRecord(**defaults)

    def test_defaults(self):
        from navig.operation_recorder import OperationRecord, OperationStatus, OperationType

        r = OperationRecord()
        assert r.id == ""
        assert r.command == ""
        assert r.operation_type == OperationType.OTHER
        assert r.status == OperationStatus.PENDING
        assert r.reversible is False
        assert r.tags == []

    def test_to_dict_serialises_enums(self):
        from navig.operation_recorder import OperationStatus, OperationType

        r = self._make()
        d = r.to_dict()
        assert d["operation_type"] == OperationType.OTHER.value
        assert d["status"] == OperationStatus.PENDING.value

    def test_from_dict_roundtrip(self):
        from navig.operation_recorder import OperationStatus, OperationType

        original = self._make(
            id="op-abc",
            command="navig db query",
            operation_type=OperationType.DATABASE_QUERY,
            status=OperationStatus.SUCCESS,
            host="prod",
            tags=["db", "query"],
        )
        d = original.to_dict()
        restored = type(original).from_dict(d)
        assert restored.id == original.id
        assert restored.command == original.command
        assert restored.operation_type == OperationType.DATABASE_QUERY
        assert restored.status == OperationStatus.SUCCESS
        assert restored.host == "prod"
        assert restored.tags == ["db", "query"]

    def test_from_dict_unknown_type_defaults_to_other(self):
        """An unknown operation_type (written by a newer navig) must degrade
        to OTHER, not raise — one foreign line must never break every
        history/undo iteration. (This test's name always documented the
        intended contract; it used to pin the old raising behaviour.)"""
        from navig.operation_recorder import OperationRecord, OperationStatus, OperationType

        data = {"id": "x", "operation_type": "nonexistent_type", "status": "success"}
        rec = OperationRecord.from_dict(data)
        assert rec.operation_type == OperationType.OTHER
        assert rec.status == OperationStatus.SUCCESS  # known values still parse

        rec = OperationRecord.from_dict({"id": "y", "status": "warp_core_breach"})
        assert rec.status == OperationStatus.PENDING


# ---------------------------------------------------------------------------
# OperationRecorder — basic I/O
# ---------------------------------------------------------------------------


class TestOperationRecorderRecord:
    def test_record_creates_file(self, tmp_path):
        from navig.operation_recorder import OperationRecord

        rec = _make_recorder(tmp_path)
        op = OperationRecord(command="ls")
        op_id = rec.record(op)

        assert (tmp_path / "operations.jsonl").exists()
        assert op_id  # non-empty

    def test_record_assigns_id_if_missing(self, tmp_path):
        from navig.operation_recorder import OperationRecord

        rec = _make_recorder(tmp_path)
        op = OperationRecord(command="ls")
        assert op.id == ""
        returned_id = rec.record(op)
        assert returned_id.startswith("op-")

    def test_record_assigns_timestamp_if_missing(self, tmp_path):
        from navig.operation_recorder import OperationRecord

        rec = _make_recorder(tmp_path)
        op = OperationRecord(command="ls")
        rec.record(op)
        assert op.timestamp  # assigned during record()

    def test_multiple_records_appended(self, tmp_path):
        from navig.operation_recorder import OperationRecord

        rec = _make_recorder(tmp_path)
        for cmd in ("cmd1", "cmd2", "cmd3"):
            rec.record(OperationRecord(command=cmd))

        lines = (tmp_path / "operations.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 3


# ---------------------------------------------------------------------------
# OperationRecorder — start/complete
# ---------------------------------------------------------------------------


class TestStartComplete:
    def test_start_operation_returns_pending_record(self, tmp_path):
        from navig.operation_recorder import OperationStatus, OperationType

        rec = _make_recorder(tmp_path)
        op = rec.start_operation("navig run ls", operation_type=OperationType.REMOTE_COMMAND, host="prod")

        assert op.command == "navig run ls"
        assert op.operation_type == OperationType.REMOTE_COMMAND
        assert op.host == "prod"
        assert op.status == OperationStatus.PENDING
        assert op.id  # assigned by start_operation

    def test_complete_operation_records_success(self, tmp_path):
        from navig.operation_recorder import OperationStatus

        rec = _make_recorder(tmp_path)
        with patch("navig.store.audit.get_audit_store", side_effect=ImportError):
            op = rec.start_operation("navig run ls")
            rec.complete_operation(op, success=True, output="hello", duration_ms=42.0)

        ops = rec.get_last_n(1)
        assert len(ops) == 1
        assert ops[0].status == OperationStatus.SUCCESS
        assert ops[0].output == "hello"

    def test_complete_operation_records_failure(self, tmp_path):
        from navig.operation_recorder import OperationStatus

        rec = _make_recorder(tmp_path)
        with patch("navig.store.audit.get_audit_store", side_effect=ImportError):
            op = rec.start_operation("navig db drop")
            rec.complete_operation(op, success=False, error="permission denied")

        ops = rec.get_last_n(1)
        assert ops[0].status == OperationStatus.FAILED
        assert ops[0].error == "permission denied"


# ---------------------------------------------------------------------------
# OperationRecorder — queries
# ---------------------------------------------------------------------------


class TestRecorderQueries:
    def _populate(self, rec, n=5):
        """Populate recorder with n simple operations (audit side-patched out)."""

        with patch("navig.store.audit.get_audit_store", side_effect=ImportError):
            for i in range(n):
                op = rec.start_operation(f"cmd{i}", host="host-a" if i % 2 == 0 else "host-b")
                rec.complete_operation(op, success=(i % 3 != 0))

    def test_get_last_n(self, tmp_path):
        rec = _make_recorder(tmp_path)
        self._populate(rec, 7)
        last3 = rec.get_last_n(3)
        assert len(last3) == 3

    def test_iter_operations_host_filter(self, tmp_path):
        rec = _make_recorder(tmp_path)
        self._populate(rec, 6)
        host_a = list(rec.iter_operations(limit=100, host="host-a"))
        assert all(op.host == "host-a" for op in host_a)

    def test_iter_operations_search(self, tmp_path):
        rec = _make_recorder(tmp_path)
        self._populate(rec, 6)
        found = list(rec.iter_operations(limit=100, search="cmd3"))
        assert len(found) == 1
        assert "cmd3" in found[0].command

    def test_count(self, tmp_path):
        rec = _make_recorder(tmp_path)
        self._populate(rec, 5)
        assert rec.count() == 5

    def test_get_by_command(self, tmp_path):
        rec = _make_recorder(tmp_path)
        self._populate(rec, 6)
        results = rec.get_by_command("cmd2")
        assert any("cmd2" in r.command for r in results)


# ---------------------------------------------------------------------------
# OperationRecorder — get_operation
# ---------------------------------------------------------------------------


class TestGetOperation:
    def test_get_existing(self, tmp_path):
        from navig.operation_recorder import OperationRecord

        rec = _make_recorder(tmp_path)
        op = OperationRecord(id="op-explicit", command="explicit")
        rec.record(op)

        fetched = rec.get_operation("op-explicit")
        assert fetched is not None
        assert fetched.command == "explicit"

    def test_get_nonexistent_returns_none(self, tmp_path):
        rec = _make_recorder(tmp_path)
        assert rec.get_operation("nope") is None


# ---------------------------------------------------------------------------
# OperationRecorder — clear_history
# ---------------------------------------------------------------------------


class TestClearHistory:
    def test_clear_removes_file(self, tmp_path):
        from navig.operation_recorder import OperationRecord

        rec = _make_recorder(tmp_path)
        rec.record(OperationRecord(command="x"))
        assert (tmp_path / "operations.jsonl").exists()

        count = rec.clear_history()
        assert count == 1
        assert not (tmp_path / "operations.jsonl").exists()

    def test_clear_empty_returns_zero(self, tmp_path):
        rec = _make_recorder(tmp_path)
        assert rec.clear_history() == 0


# ---------------------------------------------------------------------------
# OperationRecorder — export
# ---------------------------------------------------------------------------


class TestExport:
    def _populate_one(self, rec):
        from navig.operation_recorder import OperationRecord

        rec.record(OperationRecord(id="exp-1", command="export-cmd", host="h1", timestamp="2025-01-01T00:00:00Z"))

    def test_export_json(self, tmp_path):
        rec = _make_recorder(tmp_path)
        self._populate_one(rec)
        outfile = tmp_path / "out.json"
        count = rec.export_json(outfile)
        assert count == 1
        data = json.loads(outfile.read_text(encoding="utf-8"))
        assert isinstance(data, list)
        assert data[0]["command"] == "export-cmd"

    def test_export_csv(self, tmp_path):
        rec = _make_recorder(tmp_path)
        self._populate_one(rec)
        outfile = tmp_path / "out.csv"
        count = rec.export_csv(outfile)
        assert count == 1
        text = outfile.read_text(encoding="utf-8")
        assert "timestamp" in text
        assert "export-cmd" in text

    def test_export_honours_the_limit_history_export_passes(self, tmp_path):
        """Review F1096: `navig history export` passes limit=…, which collided with
        the scan limit and raised TypeError, so no file was ever written."""
        from navig.operation_recorder import OperationRecord

        rec = _make_recorder(tmp_path)
        for i in range(3):
            rec.record(OperationRecord(id=f"exp-{i}", command=f"cmd-{i}", host="h1"))

        out_json = tmp_path / "out.json"
        assert rec.export_json(out_json, limit=2) == 2
        assert len(json.loads(out_json.read_text(encoding="utf-8"))) == 2

        out_csv = tmp_path / "out.csv"
        assert rec.export_csv(out_csv, limit=2) == 2
        assert out_csv.read_text(encoding="utf-8").count("cmd-") == 2

    def test_export_csv_empty(self, tmp_path):
        rec = _make_recorder(tmp_path)
        outfile = tmp_path / "empty.csv"
        count = rec.export_csv(outfile)
        assert count == 0


# ---------------------------------------------------------------------------
# RecordedOperation context manager
# ---------------------------------------------------------------------------


class TestRecordedOperation:
    def _ctx(self, tmp_path, **kwargs):
        from navig.operation_recorder import OperationRecorder, RecordedOperation

        recorder = OperationRecorder(history_dir=tmp_path)
        with patch("navig.operation_recorder.get_operation_recorder", return_value=recorder):
            ctx = RecordedOperation("navig run ls", **kwargs)
            ctx._recorder = recorder
        return ctx, recorder

    def test_success_records_success(self, tmp_path):
        from navig.operation_recorder import OperationRecorder, OperationStatus, RecordedOperation

        recorder = OperationRecorder(history_dir=tmp_path)
        with patch("navig.operation_recorder.get_operation_recorder", return_value=recorder):
            with patch("navig.store.audit.get_audit_store", side_effect=ImportError):
                with RecordedOperation("navig run ls") as op:
                    op.output = "listed"
                    op.success = True

        ops = recorder.get_last_n(1)
        assert ops[0].status == OperationStatus.SUCCESS
        assert ops[0].output == "listed"

    def test_exception_auto_marks_failure(self, tmp_path):
        from navig.operation_recorder import OperationRecorder, OperationStatus, RecordedOperation

        recorder = OperationRecorder(history_dir=tmp_path)
        with patch("navig.operation_recorder.get_operation_recorder", return_value=recorder):
            with patch("navig.store.audit.get_audit_store", side_effect=ImportError):
                with pytest.raises(ValueError):
                    with RecordedOperation("navig run bad") as op:
                        raise ValueError("boom")

        ops = recorder.get_last_n(1)
        assert ops[0].status == OperationStatus.FAILED
        assert "boom" in ops[0].error

    def test_does_not_suppress_exception(self, tmp_path):
        from navig.operation_recorder import OperationRecorder, RecordedOperation

        recorder = OperationRecorder(history_dir=tmp_path)
        with patch("navig.operation_recorder.get_operation_recorder", return_value=recorder):
            with patch("navig.store.audit.get_audit_store", side_effect=ImportError):
                with pytest.raises(RuntimeError, match="propagated"):
                    with RecordedOperation("cmd"):
                        raise RuntimeError("propagated")


# ---------------------------------------------------------------------------
# quick_record
# ---------------------------------------------------------------------------


class TestQuickRecord:
    def test_records_with_defaults(self, tmp_path):
        from navig.operation_recorder import OperationRecorder, OperationStatus, quick_record

        recorder = OperationRecorder(history_dir=tmp_path)
        with patch("navig.operation_recorder.get_operation_recorder", return_value=recorder):
            with patch("navig.store.audit.get_audit_store", side_effect=ImportError):
                op_id = quick_record("navig host list", host="srv1", success=True, output="ok")

        assert op_id
        ops = recorder.get_last_n(1)
        assert ops[0].status == OperationStatus.SUCCESS
        assert ops[0].host == "srv1"

    def test_records_failure(self, tmp_path):
        from navig.operation_recorder import OperationRecorder, OperationStatus, quick_record

        recorder = OperationRecorder(history_dir=tmp_path)
        with patch("navig.operation_recorder.get_operation_recorder", return_value=recorder):
            with patch("navig.store.audit.get_audit_store", side_effect=ImportError):
                quick_record("navig db drop", success=False, error="not allowed")

        ops = recorder.get_last_n(1)
        assert ops[0].status == OperationStatus.FAILED
        assert ops[0].error == "not allowed"


# ---------------------------------------------------------------------------
# get_operation_recorder singleton
# ---------------------------------------------------------------------------


class TestGetOperationRecorderSingleton:
    def test_returns_singleton(self, tmp_path, monkeypatch):
        import navig.operation_recorder as m

        monkeypatch.setattr(m, "_recorder", None)

        with patch("navig.config.get_config_manager") as mock_cfg:
            mock_cfg.return_value.base_dir = tmp_path
            from navig.operation_recorder import get_operation_recorder

            r1 = get_operation_recorder()
            r2 = get_operation_recorder()

        assert r1 is r2


# ---------------------------------------------------------------------------
# Fixture for recorder-based tests (merged from root)
# ---------------------------------------------------------------------------

@pytest.fixture()
def recorder(tmp_path):
    """OperationRecorder backed by a temp directory."""
    from navig.operation_recorder import OperationRecorder
    return OperationRecorder(history_dir=tmp_path, max_entries=100)


# ---------------------------------------------------------------------------
# Enum tests (merged from root)
# ---------------------------------------------------------------------------

class TestOperationTypeEnum:
    def test_remote_command_value(self):
        from navig.operation_recorder import OperationType
        assert OperationType.REMOTE_COMMAND == "remote_command"

    def test_file_create_value(self):
        from navig.operation_recorder import OperationType
        assert OperationType.FILE_CREATE == "file_create"

    def test_database_query_value(self):
        from navig.operation_recorder import OperationType
        assert OperationType.DATABASE_QUERY == "database_query"

    def test_other_value(self):
        from navig.operation_recorder import OperationType
        assert OperationType.OTHER == "other"

    def test_all_values_are_strings(self):
        from navig.operation_recorder import OperationType
        for item in OperationType:
            assert isinstance(item.value, str)


class TestOperationStatusEnum:
    def test_success_value(self):
        from navig.operation_recorder import OperationStatus
        assert OperationStatus.SUCCESS == "success"

    def test_failed_value(self):
        from navig.operation_recorder import OperationStatus
        assert OperationStatus.FAILED == "failed"

    def test_pending_value(self):
        from navig.operation_recorder import OperationStatus
        assert OperationStatus.PENDING == "pending"

    def test_cancelled_value(self):
        from navig.operation_recorder import OperationStatus
        assert OperationStatus.CANCELLED == "cancelled"


# ---------------------------------------------------------------------------
# Recorder basics (merged from root)
# ---------------------------------------------------------------------------

class TestOperationRecorderBasics:
    def test_history_dir_created(self, tmp_path):
        from navig.operation_recorder import OperationRecorder
        subdir = tmp_path / "hist"
        OperationRecorder(history_dir=subdir)
        assert subdir.exists()

    def test_record_returns_id(self, recorder):
        from navig.operation_recorder import OperationRecord
        rec = OperationRecord(command="ls", id="op-001")
        returned = recorder.record(rec)
        assert returned == "op-001"

    def test_record_generates_id_if_empty(self, recorder):
        from navig.operation_recorder import OperationRecord
        rec = OperationRecord(command="df -h")
        op_id = recorder.record(rec)
        assert op_id.startswith("op-")

    def test_record_sets_timestamp_if_empty(self, recorder):
        from navig.operation_recorder import OperationRecord
        rec = OperationRecord(command="pwd")
        recorder.record(rec)
        assert rec.timestamp != ""

    def test_multiple_records_append(self, recorder):
        from navig.operation_recorder import OperationRecord
        for i in range(5):
            recorder.record(OperationRecord(id=f"op-{i:03d}", command=f"cmd{i}"))
        lines = recorder.history_file.read_text().strip().splitlines()
        assert len(lines) == 5


class TestOperationRecorderGet:
    def test_get_existing_operation(self, recorder):
        from navig.operation_recorder import OperationRecord, OperationStatus
        rec = OperationRecord(id="find-me", command="stat /tmp", status=OperationStatus.SUCCESS)
        recorder.record(rec)
        fetched = recorder.get_operation("find-me")
        assert fetched is not None
        assert fetched.command == "stat /tmp"

    def test_get_nonexistent_returns_none(self, recorder):
        assert recorder.get_operation("no-such-id") is None

    def test_get_last_n(self, recorder):
        from navig.operation_recorder import OperationRecord
        for i in range(7):
            recorder.record(OperationRecord(id=f"op-{i:03d}", command=f"cmd{i}"))
        last3 = recorder.get_last_n(3)
        assert len(last3) == 3

    def test_get_last_n_most_recent_first(self, recorder):
        from navig.operation_recorder import OperationRecord
        for i in range(5):
            recorder.record(OperationRecord(id=f"op-{i:03d}", command=f"cmd{i}"))
        last2 = recorder.get_last_n(2)
        assert last2[0].id == "op-004"


class TestOperationRecorderStartComplete:
    def test_start_operation_returns_pending_record(self, recorder):
        from navig.operation_recorder import OperationStatus, OperationType
        rec = recorder.start_operation("navig run ls", OperationType.REMOTE_COMMAND, host="dev")
        assert rec.status == OperationStatus.PENDING
        assert rec.host == "dev"
        assert rec.command == "navig run ls"

    def test_complete_operation_sets_success(self, recorder):
        from navig.operation_recorder import OperationStatus
        rec = recorder.start_operation("navig run ls")
        op_id = recorder.complete_operation(rec, success=True, output="file.txt\n", duration_ms=50)
        assert op_id.startswith("op-")
        fetched = recorder.get_operation(op_id)
        assert fetched.status == OperationStatus.SUCCESS
        assert fetched.output == "file.txt\n"
        assert fetched.duration_ms == 50

    def test_complete_operation_sets_failed(self, recorder):
        from navig.operation_recorder import OperationStatus
        rec = recorder.start_operation("navig run ls")
        op_id = recorder.complete_operation(rec, success=False, error="Permission denied", exit_code=1)
        fetched = recorder.get_operation(op_id)
        assert fetched.status == OperationStatus.FAILED
        assert fetched.exit_code == 1


class TestOperationRecorderFilters:
    def test_iter_by_host(self, recorder):
        from navig.operation_recorder import OperationRecord
        recorder.record(OperationRecord(id="a", command="c1", host="prod"))
        recorder.record(OperationRecord(id="b", command="c2", host="staging"))
        results = list(recorder.iter_operations(host="prod"))
        assert all(r.host == "prod" for r in results)
        assert len(results) == 1

    def test_iter_by_status(self, recorder):
        from navig.operation_recorder import OperationRecord, OperationStatus
        recorder.record(OperationRecord(id="s1", command="ok", status=OperationStatus.SUCCESS))
        recorder.record(OperationRecord(id="f1", command="bad", status=OperationStatus.FAILED))
        successes = list(recorder.iter_operations(status=OperationStatus.SUCCESS))
        assert len(successes) == 1
        assert successes[0].id == "s1"

    def test_iter_limit(self, recorder):
        from navig.operation_recorder import OperationRecord
        for i in range(10):
            recorder.record(OperationRecord(id=f"op-{i:03d}", command=f"cmd{i}"))
        results = list(recorder.iter_operations(limit=3))
        assert len(results) == 3


class TestOperationRecorderExport:
    def test_export_json(self, recorder, tmp_path):
        from navig.operation_recorder import OperationRecord
        recorder.record(OperationRecord(id="e1", command="export-test"))
        out = tmp_path / "out.json"
        count = recorder.export_json(out)
        assert count == 1

    def test_export_csv(self, recorder, tmp_path):
        from navig.operation_recorder import OperationRecord
        recorder.record(OperationRecord(id="c1", command="csv-test", host="myhost"))
        out = tmp_path / "out.csv"
        count = recorder.export_csv(out)
        assert count == 1
        assert "timestamp" in out.read_text()

    def test_export_json_empty(self, recorder, tmp_path):
        import json
        out = tmp_path / "empty.json"
        count = recorder.export_json(out)
        assert count == 0
        data = json.loads(out.read_text())
        assert data == []


class TestOperationRecorderTruncation:
    def test_truncate_output_short_passthrough(self, recorder):
        result = recorder._truncate_output("short output")
        assert result == "short output"

    def test_truncate_output_long_truncated(self, recorder):
        big = "x" * 20_000
        result = recorder._truncate_output(big)
        assert "[TRUNCATED" in result

    def test_truncate_output_empty_passthrough(self, recorder):
        assert recorder._truncate_output("") == ""


class TestOperationRecorderRotation:
    def test_rotation_keeps_recent_entries(self, tmp_path):
        from navig.operation_recorder import OperationRecord, OperationRecorder
        rec = OperationRecorder(history_dir=tmp_path, max_entries=10)
        for i in range(12):
            rec.record(OperationRecord(id=f"r-{i:03d}", command=f"cmd{i}"))
        remaining = list(rec.iter_operations(limit=1000, reverse=False))
        assert len(remaining) <= 10
