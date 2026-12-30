"""``navig software remove``: ambiguity, failed uninstallers and shared folders."""
from __future__ import annotations

import json
import sys

import pytest
import typer
from typer.testing import CliRunner

from navig.commands import software_change
from navig.platform import software

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows registry")


def _app(name, **kw):
    kw.setdefault("uninstall", r'"C:\Made Up\uninstall.exe"')
    return software.App(name=name, key_name=name, hive="HKCU", key_path=name, view=0, **kw)


@pytest.fixture
def cli(monkeypatch, tmp_path):
    folder = tmp_path / "Acme Tool"
    folder.mkdir()
    apps = [_app("Acme Tool", install_location=str(folder)), _app("Acme Tool Helper")]
    ran: list[str] = []
    state = {"exit": 0, "listed": False}
    monkeypatch.setattr(software, "installed_apps", lambda: apps)
    monkeypatch.setattr(software, "run_uninstaller", lambda c: ran.append(c) or state["exit"])
    monkeypatch.setattr(software, "still_listed", lambda app: state["listed"])
    monkeypatch.setenv("NAVIG_TRASH_DIR", str(tmp_path / "trash"))
    app = typer.Typer()
    software_change.register(app)
    return lambda *args: CliRunner().invoke(app, list(args)), ran, state, folder


def test_preview_and_ambiguous_name_run_nothing(cli):
    invoke, ran, _state, _folder = cli
    assert invoke("remove", "Acme Tool").exit_code == 0
    result = invoke("remove", "Acme", "--apply", "--json")
    assert result.exit_code == 1
    assert "Acme Tool Helper" in json.loads(result.stdout)["errors"][0]
    assert invoke("remove", "nothing like this", "--apply").exit_code == 1
    assert ran == []


@pytest.mark.parametrize("code", [1602, 1, None])
def test_failed_or_cancelled_uninstall_leaves_the_folder(cli, code):
    invoke, _ran, state, folder = cli
    state["exit"] = code
    result = invoke("remove", "Acme Tool", "--apply", "--delete-leftovers", "--json")
    assert result.exit_code == 1
    assert json.loads(result.stdout)["items"][0]["status"] == "failed"
    assert folder.is_dir()


def test_leftovers_go_to_the_trash_only_when_asked(cli):
    invoke, _ran, _state, folder = cli
    assert invoke("remove", "Acme Tool", "--apply").exit_code == 0
    assert folder.is_dir()
    assert invoke("remove", "Acme Tool", "--apply", "--delete-leftovers").exit_code == 0
    assert not folder.exists()


def test_shared_folders_are_never_leftovers(monkeypatch):
    monkeypatch.setenv("ProgramFiles", r"C:\Program Files")
    me = _app("One", install_location=r"C:\Program Files\Vendor")
    other = _app("Two", install_location=r"C:\Program Files\Vendor\Two")
    assert software.shared_reason(r"C:\Program Files", me, [me])
    assert software.shared_reason("C:\\", me, [me])
    assert "Two" in software.shared_reason(me.install_location, me, [me, other])
    assert software.shared_reason(me.install_location, me, [me]) is None


def test_silent_command_per_installer_type():
    guid = "{01234567-89AB-CDEF-0123-456789ABCDEF}"
    msi = software.App("m", guid, "HKLM", "k", 0, uninstall=f"MsiExec.exe /I{guid}")
    assert software.uninstall_command(msi) == f"msiexec.exe /x {guid} /qn /norestart"
    assert software.uninstall_command(_app("i", uninstall=r"C:\a\unins000.exe")).endswith(
        "/VERYSILENT /NORESTART /SUPPRESSMSGBOXES"
    )
    assert software.uninstall_command(_app("s", uninstall=r"C:\a\Update.exe")).endswith(
        "--uninstall -s"
    )
    assert software.uninstall_command(_app("n", uninstall="")) is None
