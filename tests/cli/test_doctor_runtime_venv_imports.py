"""Doctor's "isolated venv" row is green only when that venv can import navig.

Regression (2026-12-19): ``~/.navig/runtime/venv`` was an editable install of a deleted
worktree. Its ``python.exe`` existed, so the row read ✓ while every launch through the
venv died with ``ModuleNotFoundError`` — a scheduled task failed daily for two months.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from navig.commands import doctor
from navig.platform import navig_cli


def _runtime(tmp_path: Path) -> Path:
    runtime = tmp_path / "runtime"
    venv_bin = runtime / "venv" / ("Scripts" if os.name == "nt" else "bin")
    venv_bin.mkdir(parents=True)
    (venv_bin / ("python.exe" if os.name == "nt" else "python")).write_text("", encoding="utf-8")
    return runtime


def _venv_row(tmp_path, monkeypatch, probe):
    runtime = _runtime(tmp_path)
    monkeypatch.setattr(doctor, "_runtime_dir", lambda: runtime)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "home"))
    monkeypatch.setattr(doctor, "_daemon_autostart", lambda: (True, "systemd"))
    monkeypatch.setattr(navig_cli, "venv_imports_navig", probe)
    rows = [row for row in doctor.check_runtime() if row.label == "isolated venv"]
    assert len(rows) == 1
    return rows[0]


def test_a_venv_that_cannot_import_navig_is_not_green(tmp_path, monkeypatch):
    row = _venv_row(
        tmp_path,
        monkeypatch,
        lambda _py: (False, "ModuleNotFoundError: No module named 'navig'"),
    )

    assert row[1] is False
    assert "cannot import navig" in row[2]
    assert "ModuleNotFoundError" in row[2]


def test_a_venv_that_imports_navig_is_green(tmp_path, monkeypatch):
    row = _venv_row(tmp_path, monkeypatch, lambda _py: (True, ""))

    assert row[1] is True
    assert row[2].endswith("venv")


def test_the_probe_passes_for_an_interpreter_that_has_navig():
    ok, why = navig_cli.venv_imports_navig(Path(sys.executable))

    # This test process imported navig, but -I hides PYTHONPATH: only an install counts.
    has_install = (
        subprocess.run(
            [sys.executable, "-I", "-c", "import navig"], capture_output=True, check=False
        ).returncode
        == 0
    )
    assert ok is has_install, why


def test_the_probe_names_a_missing_interpreter(tmp_path):
    ok, why = navig_cli.venv_imports_navig(tmp_path / "nope" / "python.exe")

    assert ok is False
    assert "missing" in why


def test_the_probe_ignores_the_callers_pythonpath(monkeypatch, tmp_path):
    fake = tmp_path / "navig"
    fake.mkdir()
    (fake / "__init__.py").write_text("", encoding="utf-8")
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, b"", b"Traceback\nModuleNotFoundError: x\n")

    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setattr(navig_cli.subprocess, "run", run)
    ok, why = navig_cli.venv_imports_navig(Path(sys.executable))

    assert calls[0][1] == "-I"
    assert (ok, why) == (False, "ModuleNotFoundError: x")
