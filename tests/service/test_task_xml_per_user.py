"""The Windows scheduled task is registered for THIS user, so a standard user can create it.

Measured on a clean Windows 11 VM with a standard (non-admin) user: the installer printed
"Method: TASK", then "Task Scheduler requires Administrator rights → Run as administrator",
then "Tip: Use --method task to install without admin privileges" — the method that had
just failed — and left the daemon without auto-start. The task XML had no ``UserId``: a
LogonTrigger without one means "when ANY user logs on", which only an administrator may
register. The same XML with the user's ``DOMAIN\\user`` registered fine.
"""

from __future__ import annotations

import subprocess

import pytest
from typer.testing import CliRunner

from navig.daemon import service_manager as sm

pytestmark = pytest.mark.unit


@pytest.fixture
def user(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("USERNAME", "tester")
    monkeypatch.setenv("USERDOMAIN", "AUDIT-WIN")
    return "AUDIT-WIN\\tester"


def test_the_daemon_task_triggers_and_runs_for_this_user_only(user: str) -> None:
    xml = sm._schtasks_xml()
    trigger = xml.split("<LogonTrigger>", 1)[1].split("</LogonTrigger>", 1)[0]
    principal = xml.split("<Principal>", 1)[1].split("</Principal>", 1)[0]
    assert f"<UserId>{user}</UserId>" in trigger
    assert f"<UserId>{user}</UserId>" in principal
    assert "<RunLevel>LeastPrivilege</RunLevel>" in principal


def test_the_restart_task_runs_as_this_user(user: str) -> None:
    principal = sm._schtasks_restart_xml().split("<Principal>", 1)[1].split("</Principal>", 1)[0]
    assert f"<UserId>{user}</UserId>" in principal


def test_a_user_name_is_xml_escaped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERNAME", "R&D")
    monkeypatch.setenv("USERDOMAIN", "LAB")
    assert sm._task_user_id() == "LAB\\R&amp;D"
    assert "<UserId>LAB\\R&amp;D</UserId>" in sm._schtasks_xml()


def test_a_refused_task_never_says_run_as_administrator(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(sm, "_refuse_task_mutation", lambda _op: None)
    monkeypatch.setattr(sm, "daemon_dir", lambda: tmp_path)

    def _denied(argv, **_kw):
        raise subprocess.CalledProcessError(1, argv, stderr=b"ERROR: Access is denied.\r\n")

    monkeypatch.setattr(sm.subprocess, "run", _denied)
    ok, msg = sm.task_scheduler_install(start_now=False)
    assert ok is False
    assert "Access is denied" in msg
    assert "administrator" not in msg.lower()


def test_a_failed_task_install_does_not_suggest_the_task_method(monkeypatch: pytest.MonkeyPatch) -> None:
    from navig.commands import service as svc

    monkeypatch.setattr(sm, "install", lambda **_k: (False, "requires Administrator rights"))
    monkeypatch.setattr(svc.sys, "platform", "win32")
    result = CliRunner().invoke(svc.service_app, ["install", "--method", "task"])
    assert result.exit_code == 1
    assert "--method task to install without admin" not in result.output
