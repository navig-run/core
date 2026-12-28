"""Package installs and archives outlive the 30-second SSH default, and must fail honestly."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import typer

from navig.commands import backup, maintenance, security
from navig.core.connection import REMOTE_STEP_TIMEOUT_S
from navig.platform import packages


def _result(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["ssh"], returncode=code, stdout=out, stderr=err)


class _Remote:
    """Answers by command text and remembers each command with its limit."""

    def __init__(self, answer):
        self._answer = answer
        self.calls: list[tuple[str, float | None]] = []

    def execute_command(self, command, _server=None, timeout=None, **_kw):
        self.calls.append((command, timeout))
        reply = self._answer(command)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def limit(self, text: str):
        return next(limit for command, limit in self.calls if text in command)


def _maintenance(remote):
    config = MagicMock()
    config.load_server_config.return_value = {"host": "h"}
    return (
        patch.object(maintenance, "get_config_manager", return_value=config),
        patch.object(maintenance, "RemoteOperations", return_value=remote),
        patch.object(maintenance, "require_active_server", return_value="h"),
        patch.object(maintenance, "_package_manager", return_value=packages.APT),
        patch("navig.core.host_lock.guard_remote"),
    )


def _run_maintenance(func, remote, **options):
    a, b, c, d, e = _maintenance(remote)
    with a, b, c, d, e:
        func({"dry_run": False, "json": False, **options})


def test_a_package_upgrade_gets_the_long_limit():
    remote = _Remote(lambda _c: _result(out="3"))
    _run_maintenance(maintenance.update_packages, remote)
    assert remote.limit(packages.APT.update) == REMOTE_STEP_TIMEOUT_S
    assert remote.limit(packages.APT.upgrade) == REMOTE_STEP_TIMEOUT_S


@pytest.mark.parametrize("json_output", [False, True])
def test_a_failed_package_upgrade_exits_1(json_output):
    def answer(command):
        return _result(100, err="dpkg broke") if command == packages.APT.upgrade else _result(out="3")

    with pytest.raises(typer.Exit) as exc:
        _run_maintenance(maintenance.update_packages, _Remote(answer), json=json_output)
    assert exc.value.exit_code == 1


def test_a_lost_connection_during_cleanup_exits_1():
    with pytest.raises(typer.Exit) as exc:
        _run_maintenance(maintenance.clean_packages, _Remote(lambda _c: RuntimeError("lost")))
    assert exc.value.exit_code == 1


def test_full_maintenance_runs_every_task_and_reports_the_failed_one(capsys):
    ran: list[str] = []

    def task(name, fail=False):
        def run(_options):
            ran.append(name)
            if fail:
                raise typer.Exit(1)

        return run

    with (
        patch.object(maintenance, "update_packages", task("update", fail=True)),
        patch.object(maintenance, "clean_packages", task("clean")),
        patch.object(maintenance, "rotate_logs", task("logs")),
        patch.object(maintenance, "check_filesystem", task("disk")),
        patch.object(maintenance, "cleanup_temp", task("temp")),
        pytest.raises(typer.Exit) as exc,
    ):
        maintenance.system_maintenance({"json": False})
    assert exc.value.exit_code == 1
    assert ran == ["update", "clean", "logs", "disk", "temp"]
    assert "System Maintenance Complete" not in capsys.readouterr().out


def test_a_failed_refresh_never_says_the_system_is_up_to_date(capsys):
    remote = _Remote(lambda c: _result(100, err="no network") if "update" in c else _result(1))
    with (
        patch.object(security, "get_config_manager", return_value=MagicMock()),
        patch.object(security, "RemoteOperations", return_value=remote),
        patch.object(security, "require_active_server", return_value="h"),
        patch("navig.core.host_lock.guard_remote"),
        pytest.raises(typer.Exit) as exc,
    ):
        security.check_security_updates({})
    assert exc.value.exit_code == 1
    assert "up to date" not in capsys.readouterr().out


def test_a_scan_audits_connections_even_when_updates_cannot_be_checked(capsys):
    audited: list[bool] = []

    def cannot_check(_options):
        raise typer.Exit(1)

    with (
        patch.object(security, "get_config_manager", return_value=MagicMock()),
        patch.object(security, "require_active_server", return_value="h"),
        patch.object(security, "firewall_status"),
        patch.object(security, "fail2ban_status"),
        patch.object(security, "ssh_audit"),
        patch.object(security, "check_security_updates", cannot_check),
        patch.object(security, "audit_connections", lambda _o: audited.append(True)),
        pytest.raises(typer.Exit) as exc,
    ):
        security.security_scan({})
    assert exc.value.exit_code == 1
    assert audited == [True]
    assert "SCAN COMPLETE" not in capsys.readouterr().out


def _run_hestia(monkeypatch, tmp_path, tar_reply):
    def answer(command):
        if " tar " in command:
            return tar_reply
        return _result(out="exists\n")

    remote = _Remote(answer)
    config = SimpleNamespace(
        backups_dir=tmp_path / "backups",
        load_server_config=lambda _n: {"ssh_key": "k", "user": "root", "host": "example.com"},
    )
    monkeypatch.setattr("navig.config.get_config_manager", lambda: config)
    monkeypatch.setattr("navig.remote.RemoteOperations", lambda _c: remote)
    monkeypatch.setattr("navig.cli.recovery.require_active_server", lambda *_a, **_k: "prod")
    downloads: list[str] = []

    def scp(_key, _user, _host, remote_path, _local):
        downloads.append(remote_path)
        raise subprocess.CalledProcessError(1, "scp")

    monkeypatch.setattr(backup, "_run_scp_command", scp)
    with pytest.raises(typer.Exit):
        backup.backup_hestia(name="unit", options={})
    return remote, downloads


def test_the_hestia_archive_uses_the_servers_path_and_the_long_limit(monkeypatch, tmp_path):
    remote, downloads = _run_hestia(monkeypatch, tmp_path, _result())
    tar = next(c for c, _ in remote.calls if " tar " in c)
    assert "cd '/usr/local/hestia'" in tar
    assert tar.startswith("umask 077;")
    assert remote.limit(" tar ") == REMOTE_STEP_TIMEOUT_S
    assert downloads


@pytest.mark.parametrize("reply", [_result(2, err="disk full"), RuntimeError("timed out")])
def test_a_failed_hestia_archive_is_not_downloaded_and_is_removed(monkeypatch, tmp_path, reply):
    remote, downloads = _run_hestia(monkeypatch, tmp_path, reply)
    commands = [c for c, _ in remote.calls]
    assert downloads == []
    # Every directory is still tried, and every archive cleaned up.
    assert sum(" tar " in c for c in commands) == 5
    assert sum(c.startswith("rm -f /tmp/hestia_") for c in commands) == 5
