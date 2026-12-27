"""Local rollbacks on Windows get past a locked ``Scripts\\\\navig.exe`` launcher.

A uv-installed console script cannot replace itself while it runs, so the lifecycle
either parks the launcher (a rename) or, when uv's launcher is held open by the running
process, defers the install until this command exits. Both paths are exercised here with
the Windows helpers stubbed, so the tests are meaningful on Linux CI too.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from navig.commands import upgrade as up
from navig.update.lifecycle import UpdateEngine, _run_rollback_command
from navig.update.models import VersionInfo
from navig.update.targets import UpdateTarget

pytestmark = pytest.mark.integration


def _engine() -> UpdateEngine:
    src = MagicMock()
    src.label = "mock"
    src.latest_version.return_value = "3.37.0"
    return UpdateEngine([UpdateTarget(node_id="local", type="local")], source=src)


def _ok(stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["cmd"], 0, stdout=stdout, stderr="")


def _fail(stderr: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["cmd"], 1, stdout="", stderr=stderr)


# ---------------------------------------------------------------------------
# _run_rollback_command
# ---------------------------------------------------------------------------


class TestRunRollbackCommand:
    def test_non_windows_runs_the_command_directly(self):
        with (
            patch("navig.update.lifecycle.sys.platform", "linux"),
            patch("subprocess.run", return_value=_ok()) as run,
        ):
            r, deferred = _run_rollback_command(["uv", "pip", "install", "navig==3.36.0"], 120)
        assert deferred is None
        assert r is not None and r.returncode == 0
        cmd = run.call_args.args[0]
        assert cmd == ["uv", "pip", "install", "navig==3.36.0"]

    def test_locked_launcher_defers_instead_of_failing(self):
        deferred_cmds: list[list[str]] = []

        def _defer(cmd):
            deferred_cmds.append(cmd)
            return Path("C:/Users/x/.navig/logs/upgrade.log")

        with (
            patch("navig.update.lifecycle.sys.platform", "win32"),
            patch.object(up, "_park_running_launcher", side_effect=up._LauncherLocked("navig.exe")),
            patch.object(up, "_defer_windows_upgrade", side_effect=_defer),
            patch("subprocess.run") as run,
        ):
            r, deferred = _run_rollback_command(["uv", "pip", "install", "navig==3.36.0"], 120)

        assert r is None
        assert deferred == "C:\\Users\\x\\.navig\\logs\\upgrade.log"
        assert deferred_cmds == [["uv", "pip", "install", "navig==3.36.0"]]
        run.assert_not_called()

    def test_unschedulable_deferral_raises_a_clear_error(self):
        with (
            patch("navig.update.lifecycle.sys.platform", "win32"),
            patch.object(up, "_park_running_launcher", side_effect=up._LauncherLocked("navig.exe")),
            patch.object(up, "_defer_windows_upgrade", return_value=None),
        ):
            with pytest.raises(RuntimeError, match="could not be scheduled"):
                _run_rollback_command(["uv", "pip", "install", "navig==3.36.0"], 120)

    def test_park_path_restores_the_launcher_when_the_install_fails(self):
        parked = Path("C:/venv/Scripts/navig.exe.old-1")
        with (
            patch("navig.update.lifecycle.sys.platform", "win32"),
            patch.object(up, "_park_running_launcher", return_value=parked),
            patch.object(up, "_restore_launcher") as restore,
            patch("subprocess.run", return_value=_fail("boom")),
        ):
            r, deferred = _run_rollback_command(["uv", "pip", "install", "navig==3.36.0"], 120)
        assert deferred is None
        assert r is not None and r.returncode == 1
        restore.assert_called_once_with(parked)


# ---------------------------------------------------------------------------
# UpdateEngine._rollback_node
# ---------------------------------------------------------------------------


class TestRollbackNode:
    def test_failure_message_keeps_the_tail_of_the_installer_output(self):
        engine = _engine()
        stderr = "x" * 300 + "\nerror: failed to remove file: os error 32\n"
        with (
            patch("navig.commands.update._find_uv", return_value="uv"),
            patch("navig.update.lifecycle.sys.platform", "linux"),
            patch("subprocess.run", return_value=_fail(stderr)),
        ):
            with pytest.raises(RuntimeError) as exc:
                engine._rollback_node(UpdateTarget(node_id="local", type="local"), "3.36.0")
        message = str(exc.value)
        assert "os error 32" in message
        assert len(message) < 460

    def test_locked_windows_launcher_returns_the_deferral_log(self):
        engine = _engine()
        log = Path("C:/x/upgrade.log")
        with (
            patch("navig.commands.update._find_uv", return_value="uv"),
            patch("navig.update.lifecycle.sys.platform", "win32"),
            patch.object(up, "_park_running_launcher", side_effect=up._LauncherLocked("navig.exe")),
            patch.object(up, "_defer_windows_upgrade", return_value=log),
        ):
            result = engine._rollback_node(UpdateTarget(node_id="local", type="local"), "3.36.0")
        assert result == str(log)

    def test_snapshot_is_tried_before_the_pinned_version(self):
        engine = _engine()
        calls: list[list[str]] = []
        results = [_fail("snapshot gone"), _ok()]

        def _run(cmd, timeout):
            calls.append(cmd)
            return results[len(calls) - 1], None

        with (
            patch("navig.commands.update._find_uv", return_value="uv"),
            patch("navig.update.lifecycle._run_rollback_command", side_effect=_run),
        ):
            result = engine._rollback_node(
                UpdateTarget(node_id="local", type="local"), "3.36.0", snapshot="/tmp/snap.txt"
            )

        assert result is None
        assert len(calls) == 2
        assert calls[0][-3:] == ["-r", "/tmp/snap.txt"] or "-r" in calls[0]
        assert calls[1][-1] == "navig==3.36.0"


class TestRunDeferredRollback:
    def test_deferred_rollback_is_reported_as_a_warning(self):
        vi = VersionInfo("local", current="3.36.0", latest="3.37.0")
        log = "C:/x/upgrade.log"

        def _fail_install(_channel):
            raise RuntimeError("install exploded")

        with (
            patch("navig.update.checker.VersionChecker.check_local", return_value=vi),
            patch.object(UpdateEngine, "_install_local", side_effect=_fail_install),
            patch.object(UpdateEngine, "_rollback_node", return_value=log),
        ):
            engine = _engine()
            result = engine.run(auto_rollback=True)

        nr = result.node("local")
        assert nr is not None and nr.rolled_back
        assert any("rollback finishes after this command exits" in w for w in nr.warnings)
        assert any(log in w for w in nr.warnings)


class TestRollbackCommandOutput:
    def test_deferred_rollback_is_not_reported_as_done(self, capsys):
        from navig.commands import update as update_cmd
        from navig.update.lifecycle import UpdateEngine as _Engine

        target = UpdateTarget(node_id="local", type="local")
        resolver = MagicMock()
        resolver.resolve.return_value = [target]
        with (
            patch("navig.commands.update._slot_rollback", return_value=None),
            patch("navig.config.get_config_manager", return_value=MagicMock()),
            patch("navig.update.targets.TargetResolver", return_value=resolver),
            patch.object(_Engine, "_rollback_node", return_value="C:/x/upgrade.log"),
        ):
            update_cmd.update_rollback(version="3.36.0", host=None, yes=True)
        out = capsys.readouterr().out
        assert "finishes as soon as this command exits" in out
        assert "C:/x/upgrade.log" in out
        assert "Rolled back to v3.36.0" not in out
