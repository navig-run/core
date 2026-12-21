"""The menu launcher never registers a runtime venv that cannot import navig.

Regression (2026-12-19): ``~/.navig/runtime/venv`` was an editable install of a deleted
worktree. ``navig.exe`` still existed, so ``navig_launcher()`` chose it and every right-click
entry it registered died with ``ModuleNotFoundError``.
"""

from __future__ import annotations

import subprocess

import pytest

from navig.contextmenu import toolkit
from navig.platform import navig_cli


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    scripts = tmp_path / ".navig" / "runtime" / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "navig.exe").write_bytes(b"")
    (scripts / "python.exe").write_bytes(b"")
    monkeypatch.setattr(toolkit.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(toolkit, "_RUNTIME_OK", {})
    monkeypatch.setattr(toolkit.shutil, "which", lambda name: "C:/py/Scripts/navig.exe")
    return scripts


def _fake_run(returncode: int, calls: list[list[str]]):
    def run(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode)

    return run


def test_a_runtime_that_cannot_import_navig_is_skipped(runtime, monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(navig_cli.subprocess, "run", _fake_run(1, calls))

    assert toolkit.navig_launcher() == '"C:/py/Scripts/navig.exe"'
    assert calls == [[str(runtime / "python.exe"), "-I", "-c", "import navig"]]


def test_a_working_runtime_is_still_preferred(runtime, monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(navig_cli.subprocess, "run", _fake_run(0, calls))

    assert toolkit.navig_launcher() == f'"{runtime / "navig.exe"}"'


def test_the_probe_runs_once_per_runtime(runtime, monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(navig_cli.subprocess, "run", _fake_run(0, calls))

    for _ in range(5):
        toolkit.navig_launcher()
    assert len(calls) == 1


def test_a_runtime_without_its_interpreter_is_skipped(runtime, monkeypatch):
    (runtime / "python.exe").unlink()
    monkeypatch.setattr(
        navig_cli.subprocess, "run", lambda *a, **k: pytest.fail("no interpreter to probe")
    )

    assert toolkit.navig_launcher() == '"C:/py/Scripts/navig.exe"'


def test_a_hung_probe_counts_as_broken(runtime, monkeypatch):
    def hang(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 0))

    monkeypatch.setattr(navig_cli.subprocess, "run", hang)

    assert toolkit.navig_launcher() == '"C:/py/Scripts/navig.exe"'
