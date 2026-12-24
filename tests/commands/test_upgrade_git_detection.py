"""`navig upgrade` must detect the editable git checkout in this monorepo.

`run_upgrade` computed `is_git = (src_dir / ".git").exists()`, but `src_dir` is the editable
`core/` dir and `.git` lives at the repo ROOT — so on the operator's own install `is_git` was
False and `navig upgrade` offered a *release* upgrade (pip) instead of pulling latest commits.
Fixed by reusing `_is_navig_git_checkout` (the #533 helper). These tests pin the branch taken;
subprocess is mocked so no real git runs.
"""

from __future__ import annotations

import subprocess

from navig.commands.upgrade import run_upgrade


class _FakeGitLog:
    stdout = "abc1234 some commit message"
    stderr = ""
    returncode = 0


def test_upgrade_check_takes_git_branch_when_source_is_tracked(monkeypatch, capsys):
    monkeypatch.setattr("navig.commands.update._is_navig_git_checkout", lambda _s: True)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _FakeGitLog())

    run_upgrade(check=True)

    out = capsys.readouterr().out
    # git branch → "Run navig upgrade to pull latest commits."; the pip branch says
    # "…to upgrade to the latest release." — 'commits' distinguishes them.
    assert "commits" in out
    assert "the latest release" not in out


class _Source:
    label = "PyPI"

    def __init__(self, latest):
        self._latest = latest

    def latest_version(self):
        return self._latest


def test_upgrade_check_takes_release_branch_for_a_wheel(monkeypatch, capsys):
    from navig import __version__

    monkeypatch.setattr("navig.commands.update._is_navig_git_checkout", lambda _s: False)
    # --check asks the update source now (it used to print the local version only); stub
    # it so the test stays hermetic and covers both answers.
    monkeypatch.setattr(
        "navig.update.sources.engine_inputs", lambda cm, ch=None: (_Source(__version__), "stable", {})
    )
    run_upgrade(check=True)
    out = capsys.readouterr().out
    assert "is the latest" in out
    assert "commits" not in out

    monkeypatch.setattr(
        "navig.update.sources.engine_inputs", lambda cm, ch=None: (_Source("999.0.0"), "stable", {})
    )
    run_upgrade(check=True)
    out = capsys.readouterr().out
    assert "999.0.0" in out and "available" in out


# ── installer installs: uv lives beside the venv, and the venv has no pip ─────
# Measured on a clean Ubuntu 24.04 VM: `navig upgrade` 3.26.0 → 3.27.0 failed with
# "No module named pip" — install.sh keeps uv at ~/.navig/runtime/uv (not on PATH) and
# builds the venv with uv, so the pip fallback never had a pip to run.


def test_find_uv_uses_the_installer_runtime_when_uv_is_not_on_path(monkeypatch, tmp_path):
    import sys

    from navig.commands import upgrade as up

    runtime = tmp_path / "runtime"
    (runtime / "venv").mkdir(parents=True)
    uv = runtime / ("uv.exe" if sys.platform == "win32" else "uv")
    uv.write_bytes(b"")
    monkeypatch.setattr("shutil.which", lambda _n: None)
    monkeypatch.setattr(sys, "prefix", str(runtime / "venv"))
    assert up._find_uv() == str(uv)


def test_release_upgrade_runs_through_the_runtime_uv(monkeypatch, capsys):
    from navig.commands import upgrade as up

    monkeypatch.setattr("navig.commands.update._is_navig_git_checkout", lambda _s: False)
    monkeypatch.setattr(up, "_find_uv", lambda: "/home/u/.navig/runtime/uv")
    # the subject here is the uv command, not Windows launcher parking (tested separately);
    # on a Windows host a real ~/.navig/venv/Scripts/navig.exe would defer the whole upgrade
    monkeypatch.setattr(up, "_park_running_launcher", lambda: None)
    calls: list[list[str]] = []

    class _Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda cmd, **_k: calls.append(cmd) or _Ok())
    run_upgrade()
    assert calls and calls[-1][:4] == ["/home/u/.navig/runtime/uv", "pip", "install", "--python"]
    assert "--upgrade" in calls[-1] and "navig" in calls[-1]


def test_no_uv_and_no_pip_says_how_to_upgrade(monkeypatch, capsys):
    import pytest

    from navig.commands import upgrade as up

    monkeypatch.setattr("navig.commands.update._is_navig_git_checkout", lambda _s: False)
    monkeypatch.setattr(up, "_find_uv", lambda: None)
    monkeypatch.setattr(up, "_has_pip", lambda: False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("nothing to run"))
    with pytest.raises(SystemExit) as exc:
        run_upgrade()
    assert exc.value.code == 1
    assert "navig.run/install" in capsys.readouterr().out


# ── Windows: the running launcher is renamed aside, not deleted ──────────────
# Measured on a clean Windows 11 VM: `navig upgrade` failed with "failed to remove file
# …/Scripts/navig.exe … being used by another process (os error 32)" — the launcher that
# was running the upgrade. Windows allows RENAMING a running .exe.


def _venv_with_launcher(tmp_path, monkeypatch):
    import sys

    venv = tmp_path / "venv"
    (venv / "Scripts").mkdir(parents=True)
    launcher = venv / "Scripts" / "navig.exe"
    launcher.write_bytes(b"old")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "prefix", str(venv))
    return launcher


def test_the_running_launcher_is_parked_and_stale_ones_cleared(tmp_path, monkeypatch):
    from navig.commands import upgrade as up

    launcher = _venv_with_launcher(tmp_path, monkeypatch)
    stale = launcher.with_name("navig.exe.old-1")
    stale.write_bytes(b"older")
    parked = up._park_running_launcher()
    assert parked is not None and parked.read_bytes() == b"old"
    assert not launcher.exists()
    assert not stale.exists()


def test_a_failed_upgrade_puts_the_launcher_back(tmp_path, monkeypatch):
    from navig.commands import upgrade as up

    launcher = _venv_with_launcher(tmp_path, monkeypatch)
    parked = up._park_running_launcher()
    up._restore_launcher(parked)
    assert launcher.read_bytes() == b"old"


def test_a_successful_upgrade_keeps_the_new_launcher(tmp_path, monkeypatch):
    from navig.commands import upgrade as up

    launcher = _venv_with_launcher(tmp_path, monkeypatch)
    parked = up._park_running_launcher()
    launcher.write_bytes(b"new")  # what uv writes
    up._restore_launcher(parked)
    assert launcher.read_bytes() == b"new"


def test_parking_is_a_no_op_off_windows(tmp_path, monkeypatch):
    import sys

    from navig.commands import upgrade as up

    _venv_with_launcher(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")
    assert up._park_running_launcher() is None


# ── …and when the launcher is LOCKED (it runs this very upgrade), defer ──────
# Measured on the VM: inside `navig upgrade`, renaming Scripts\navig.exe raised
# PermissionError 13 — uv's launcher keeps its own file open while it runs.


def test_a_locked_launcher_raises(tmp_path, monkeypatch):
    import pytest as _pt

    from navig.commands import upgrade as up

    _venv_with_launcher(tmp_path, monkeypatch)

    def _locked(self, target):
        raise PermissionError(13, "being used by another process")

    monkeypatch.setattr(type(tmp_path), "rename", _locked)
    with _pt.raises(up._LauncherLocked):
        up._park_running_launcher()


def test_run_upgrade_defers_when_the_launcher_is_locked(monkeypatch, capsys, tmp_path):
    from navig.commands import upgrade as up

    monkeypatch.setattr("navig.commands.update._is_navig_git_checkout", lambda _s: False)
    monkeypatch.setattr(up, "_find_uv", lambda: "uv.exe")

    def _locked():
        raise up._LauncherLocked("navig.exe")

    monkeypatch.setattr(up, "_park_running_launcher", _locked)
    deferred: list[list[str]] = []
    monkeypatch.setattr(up, "_defer_windows_upgrade", lambda cmd: deferred.append(cmd) or tmp_path / "upgrade.log")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran in-process")))
    run_upgrade()
    assert deferred and deferred[0][:3] == ["uv.exe", "pip", "install"]
    assert "navig --version" in capsys.readouterr().out


def test_a_deferral_that_cannot_start_exits_with_the_installer_hint(monkeypatch, capsys):
    import pytest as _pt

    from navig.commands import upgrade as up

    monkeypatch.setattr("navig.commands.update._is_navig_git_checkout", lambda _s: False)
    monkeypatch.setattr(up, "_find_uv", lambda: "uv.exe")
    monkeypatch.setattr(up, "_park_running_launcher", lambda: (_ for _ in ()).throw(up._LauncherLocked("x")))
    monkeypatch.setattr(up, "_defer_windows_upgrade", lambda cmd: None)
    with _pt.raises(SystemExit) as exc:
        run_upgrade()
    assert exc.value.code == 1
    assert "install.ps1" in capsys.readouterr().out


def test_the_deferred_script_waits_then_runs_the_same_command(monkeypatch, tmp_path):
    from navig.commands import upgrade as up

    monkeypatch.setattr("navig.platform.paths.log_dir", lambda: tmp_path)
    launched: list[list[str]] = []

    class _P:
        def __init__(self, argv, **_kw):
            launched.append(argv)

    monkeypatch.setattr(subprocess, "Popen", _P)
    log = up._defer_windows_upgrade(["C:/rt/uv.exe", "pip", "install", "--upgrade", "navig"])
    assert log == tmp_path / "upgrade.log"
    script = launched[0][-1]
    assert "Wait-Process -Id $i" in script
    assert "& 'C:/rt/uv.exe' 'pip' 'install' '--upgrade' 'navig'" in script
    assert str(tmp_path / "upgrade.log") in script
