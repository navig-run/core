"""The host decides which package manager and which system-command dialect NAVIG uses.

Both tables exist because the previous code ran Debian's ``apt-get`` and Linux's
``/proc`` reads against ANY active host. These tests pin the per-platform answers and,
just as important, that an unrecognised host is refused instead of guessed at.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import typer

from navig.commands import maintenance as maint
from navig.platform import packages, sysinfo

# ---------------------------------------------------------------------------
# packages: the table
# ---------------------------------------------------------------------------


def test_every_supported_manager_names_its_platform():
    for platform in ("linux", "wsl", "macos", "windows"):
        names = packages.supported(platform)
        assert names, platform
        for name in names:
            assert name in {pm.name for pm in _ALL}


_ALL = (
    packages.APT,
    packages.DNF,
    packages.PACMAN,
    packages.ZYPPER,
    packages.BREW,
    packages.WINGET,
)


def test_the_non_linux_managers_are_brew_and_winget():
    assert packages.supported("macos") == ("brew",)
    assert packages.supported("windows") == ("winget",)


def test_detect_picks_the_first_probe_that_resolves():
    def run(command: str) -> tuple[int, str]:
        answers = {"command -v apt-get": (1, ""), "command -v dnf": (0, "/usr/bin/dnf")}
        return answers.get(command, (1, ""))

    assert packages.detect("linux", run) is packages.DNF


def test_detect_answers_none_when_no_probe_resolves():
    assert packages.detect("linux", lambda _c: (1, "")) is None


def test_detect_treats_a_broken_probe_as_absent():
    def explode(_command: str) -> tuple[int, str]:
        raise OSError("ssh: connect to host failed")

    assert packages.detect("macos", explode) is None


def test_a_platform_without_a_table_is_not_guessed():
    assert packages.supported("freebsd") == ()
    assert packages.detect("freebsd", lambda _c: (0, "/usr/bin/whatever")) is None
    assert "not recognised" in packages.unsupported_reason("freebsd")


def test_the_unsupported_reason_names_what_was_looked_for():
    assert "brew" in packages.unsupported_reason("macos")
    assert "winget" in packages.unsupported_reason("windows")
    assert "apt-get" in packages.unsupported_reason("linux")


def test_a_manager_only_drives_commands_its_vendor_has():
    # The two macOS-invalid habits the old code had: apt and autoremove-by-default.
    assert "apt-get" not in packages.BREW.update
    assert packages.WINGET.clean is None
    assert packages.PACMAN.autoremove is None


# ---------------------------------------------------------------------------
# sysinfo: the table
# ---------------------------------------------------------------------------


def test_every_supported_platform_answers_every_field():
    for platform in ("linux", "wsl", "macos", "windows"):
        table = sysinfo.commands(platform)
        assert set(table) == set(sysinfo.FIELDS), platform
        assert all(cmd.strip() for cmd in table.values()), platform


def test_macos_is_asked_with_macos_commands():
    table = sysinfo.commands("macos")
    # /proc and free do not exist on macOS; the old table asked for both.
    assert "/proc/" not in " ".join(table.values())
    assert "free -h" not in " ".join(table.values())
    assert "sysctl" in table["cpu_model"]
    assert "vm_stat" in table["memory_used"]


def test_windows_is_asked_with_powershell():
    table = sysinfo.commands("windows")
    assert all(cmd.startswith("powershell ") for cmd in table.values())


def test_an_unknown_platform_gets_no_commands():
    assert sysinfo.commands("freebsd") == {}
    assert sysinfo.supported("freebsd") is False


def test_the_table_is_a_copy_so_a_caller_cannot_edit_the_constant():
    table = sysinfo.commands("linux")
    table["hostname"] = "rm -rf /"
    assert sysinfo.commands("linux")["hostname"] != "rm -rf /"


# ---------------------------------------------------------------------------
# the callers
# ---------------------------------------------------------------------------


def _remote(platform: str, *, probe: dict[str, tuple[int, str]] | None = None) -> MagicMock:
    remote = MagicMock()
    remote.target_platform.return_value = platform
    probes = probe or {}

    def execute(command: str, _config, **_kw) -> SimpleNamespace:
        if command.startswith(("command -v ", "where.exe ")):
            code, out = probes.get(command, (1, ""))
            return SimpleNamespace(returncode=code, stdout=out, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    remote.execute_command.side_effect = execute
    return remote


def _run(func, remote, options: dict) -> None:
    config = MagicMock()
    config.load_server_config.return_value = {"host": "h"}
    with (
        patch.object(maint, "get_config_manager", return_value=config),
        patch.object(maint, "RemoteOperations", return_value=remote),
        patch.object(maint, "require_active_server", return_value="h"),
    ):
        func(options)


def test_clean_packages_on_a_mac_sends_brew_commands():
    remote = _remote("macos", probe={"command -v brew": (0, "/opt/homebrew/bin/brew")})
    _run(maint.clean_packages, remote, {"dry_run": False, "json": False})

    sent = [c.args[0] for c in remote.execute_command.call_args_list]
    assert "brew cleanup" in sent
    assert "brew autoremove" in sent
    assert not any("apt-get" in command for command in sent)


def test_clean_packages_on_windows_skips_the_steps_winget_lacks():
    remote = _remote("windows", probe={"where.exe winget": (0, "winget.exe")})
    _run(maint.clean_packages, remote, {"dry_run": False, "json": False})

    sent = [
        c.args[0]
        for c in remote.execute_command.call_args_list
        if not str(c.args[0]).startswith(("command -v ", "where.exe "))
    ]
    assert not any("apt-get" in command for command in sent)
    assert not any("winget" in command for command in sent), "nothing to clean, nothing sent"


def test_a_host_with_no_manager_is_refused_not_guessed(capsys):
    remote = _remote("macos")  # no brew
    with pytest.raises(typer.Exit) as raised:
        _run(maint.clean_packages, remote, {"dry_run": False, "json": False})
    assert raised.value.exit_code == 1
    assert "No supported package manager" in capsys.readouterr().out


def test_update_packages_json_names_the_unsupported_host(capsys):
    remote = _remote("windows")  # no winget
    with pytest.raises(typer.Exit):
        _run(maint.update_packages, remote, {"dry_run": False, "json": True})
    payload = json.loads(capsys.readouterr().out)
    assert payload["supported"] is False
    assert "winget" in payload["reason"]


def test_system_info_asks_the_host_its_own_questions(capsys):
    remote = _remote("macos")
    remote.execute_command.return_value = SimpleNamespace(returncode=0, stdout="value", stderr="")
    _run(maint.system_info, remote, {"json": True})

    sent = [c.args[0] for c in remote.execute_command.call_args_list]
    assert any("sysctl" in command for command in sent)
    assert not any("/proc/" in command for command in sent)


def test_windows_is_probed_with_a_command_cmd_exe_has():
    seen: list[str] = []

    def run(command: str) -> tuple[int, str]:
        seen.append(command)
        return 0, r"C:\Tools\winget.exe"

    assert packages.detect("windows", run) is packages.WINGET
    assert seen == ["where.exe winget"]


def test_windows_memory_formats_are_single_quoted():
    table = sysinfo.commands("windows")
    for field in ("memory_total", "memory_used", "memory_free"):
        assert "'{0:N1}G' -f" in table[field], table[field]
        assert '""' not in table[field]


def test_macos_memory_reads_the_page_size_from_vm_stat():
    table = sysinfo.commands("macos")
    for field in ("memory_used", "memory_free"):
        assert "page size of" in table[field]
        assert "4096" not in table[field]
