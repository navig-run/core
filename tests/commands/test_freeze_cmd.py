"""``navig system freeze``: arm previews by default and refuses without elevation."""
from __future__ import annotations

import sys

import pytest
from typer.testing import CliRunner

from navig.commands.freeze_cmd import freeze_app
from navig.platform import freeze

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

runner = CliRunner()


def test_arm_previews_and_changes_nothing(monkeypatch):
    monkeypatch.setattr(freeze, "_powershell", lambda *a, **k: pytest.fail("ran PowerShell"))
    assert runner.invoke(freeze_app, ["arm"]).exit_code == 0
    assert runner.invoke(freeze_app, ["arm", "--undo"]).exit_code == 0
    monkeypatch.setattr(freeze, "is_admin", lambda: False)
    assert runner.invoke(freeze_app, ["arm", "--apply"]).exit_code == 1


def test_system_task_runs_only_an_admin_owned_script():
    script = freeze.arm_script()
    assert str(freeze.program_data_dir() / "capture-freeze.ps1") in script
    assert "/inheritance:r" in script and "-UserId 'SYSTEM'" in script


def test_capture_on_a_clean_boot_is_not_an_error(monkeypatch, tmp_path):
    import subprocess

    monkeypatch.setattr(freeze, "_powershell",
                        lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""))
    assert freeze.capture(tmp_path, on_boot=True) is None
    with pytest.raises(freeze.FreezeError):
        freeze.capture(tmp_path)
