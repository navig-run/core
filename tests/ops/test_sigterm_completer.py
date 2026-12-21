"""
Regression: a command a supervisor stops with SIGTERM must still get its ledger line.

Bug (fixed here): Python's default SIGTERM action ends the process without running
atexit, so the CLI middleware's completer never ran for a long-running command that a
service manager stopped. ``navig gateway start`` under systemd, ``mcp serve``,
``os serve`` and ``email watch`` each left an in-flight marker and no ledger line on
every restart. Measured on the brain 2026-12-19: 106 "interrupted" operations, 63 of
them ``gateway start``, and ``navig doctor`` red because of them. Reproduced with an
isolated HOME: ``navig mcp serve`` + SIGTERM → exit 143, marker left, no line.

Fix: ``_install_sigterm_completer`` replaces only the DEFAULT disposition. It records
the operation as CANCELLED (bounded at 1 s), restores the default action and
re-delivers the signal, so the process still dies of SIGTERM exactly as before.
"""
from __future__ import annotations

import json
import signal
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest

import navig.cli.middleware as mw
from navig.operation_recorder import OperationStatus

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM is a POSIX signal here")


class _FakeRecorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def complete_operation(self, **kwargs) -> None:
        self.calls.append(kwargs)


def _ctx(recorder: _FakeRecorder) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        obj={
            "_operation_record": object(),
            "_operation_recorder": recorder,
            "_operation_start": 0.0,
        }
    )


def test_sigterm_exit_code_maps_to_cancelled():
    assert mw._status_for_exit_code(143) == OperationStatus.CANCELLED
    assert mw._status_for_exit_code(130) == OperationStatus.CANCELLED
    assert mw._status_for_exit_code(1) == OperationStatus.FAILED


def test_an_operation_is_completed_once_even_when_two_paths_race():
    recorder = _FakeRecorder()
    ctx = _ctx(recorder)
    mw._complete_recorded_operation(ctx, 143)
    mw._complete_recorded_operation(ctx, 0)  # the atexit path, after the signal path
    assert len(recorder.calls) == 1
    assert recorder.calls[0]["status"] == OperationStatus.CANCELLED
    assert recorder.calls[0]["exit_code"] == 143


@posix_only
def test_a_command_s_own_sigterm_handler_is_kept():
    def _own(signum, frame):  # pragma: no cover - never delivered
        pass

    saved = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _own)
    try:
        mw._install_sigterm_completer(_ctx(_FakeRecorder()))
        assert signal.getsignal(signal.SIGTERM) is _own
    finally:
        signal.signal(signal.SIGTERM, saved)


@posix_only
def test_sigterm_records_cancelled_and_still_dies_of_the_signal(tmp_path: Path):
    out = tmp_path / "completed.json"
    script = textwrap.dedent(
        f"""
        import json, os, signal, time, types
        import navig.cli.middleware as mw

        class Rec:
            def complete_operation(self, **kw):
                with open({str(out)!r}, "w", encoding="utf-8") as fh:
                    json.dump({{"status": str(kw["status"].value), "exit_code": kw["exit_code"]}}, fh)

        ctx = types.SimpleNamespace(obj={{
            "_operation_record": object(), "_operation_recorder": Rec(), "_operation_start": time.time(),
        }})
        mw._install_sigterm_completer(ctx)
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)
        print("survived")
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == -signal.SIGTERM, (proc.returncode, proc.stdout, proc.stderr)
    assert "survived" not in proc.stdout
    assert json.loads(out.read_text(encoding="utf-8")) == {"status": "cancelled", "exit_code": 143}
