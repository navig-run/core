"""A pytest-timeout ceiling must fail the slow test and leave the worker alive.

Drives a real pytest subprocess with ``tests/_timeout_soft.py`` as a plugin and the gate's
own flags (``--timeout-method=thread``): a busy test must be reported as a FAILED
``TestTimeout`` with its node id, and the test after it must still run and pass in the
same process. Before the soft timer, the first test ``os._exit``ed the process, which
under xdist deadlocked main-integration until its 60-minute cap (2026-12-01).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("pytest_timeout")

TESTS_DIR = Path(__file__).resolve().parents[1]

SAMPLE = """
import threading
import time


def _helper_blocks_in_a_worker_thread():
    time.sleep(60)


def test_a_busy_loop_overruns():
    threading.Thread(target=_helper_blocks_in_a_worker_thread, daemon=True).start()
    try:
        while True:
            sum(range(1000))
    except Exception:
        pass  # a broad except must NOT swallow the timeout


def test_b_next_test_still_runs():
    assert True
"""


def test_timeout_fails_the_test_and_the_process_survives(tmp_path: Path) -> None:
    (tmp_path / "test_sample.py").write_text(SAMPLE, encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(TESTS_DIR) + os.pathsep + os.environ.get("PYTHONPATH", ""),
    }
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "_timeout_soft",
            "-p",
            "no:cacheprovider",
            "--timeout=2",
            "--timeout-method=thread",
            "-q",
            "-rf",
            "-c",
            os.devnull,
            "--rootdir",
            str(tmp_path),
            str(tmp_path),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    out = completed.stdout + completed.stderr
    assert "1 failed, 1 passed" in out, out[-2000:]
    assert "test_a_busy_loop_overruns" in out and "TestTimeout" in out, out[-2000:]
    # The report names where every thread was, not just the test's own thread: a hang
    # behind asyncio.to_thread lives on a worker thread (main-integration, 2026-12-02).
    assert "timeout: all threads" in out, out[-2000:]
    assert "_helper_blocks_in_a_worker_thread" in out, out[-2000:]
    assert "+ Timeout +" not in out, f"the hard (process-kill) path ran:\n{out[-2000:]}"
