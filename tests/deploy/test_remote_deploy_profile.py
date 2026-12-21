"""`navig host deploy --profile/--no-start` reach the installer, and only them."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import navig.remote_deploy as rd


class _Ops:
    last: _Ops | None = None

    def __init__(self, _cm):
        self.commands: list[str] = []
        _Ops.last = self

    def execute_command(self, command, cfg, capture_output=True, trust_new_host=False):
        self.commands.append(command)
        if command == "uname -s":
            return SimpleNamespace(returncode=0, stdout="Linux", stderr="")
        if "--version" in command:
            return SimpleNamespace(returncode=0, stdout="navig 9.9.9", stderr="")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")


@pytest.fixture
def fake_host(monkeypatch):
    import navig.config as config_mod
    import navig.remote as remote_mod

    cm = SimpleNamespace(
        load_host_config=lambda name: {"host": "10.0.0.1"} if name == "box" else None
    )
    monkeypatch.setattr(config_mod, "get_config_manager", lambda: cm)
    monkeypatch.setattr(remote_mod, "RemoteOperations", _Ops)
    monkeypatch.setattr(rd, "_POLL_INTERVAL_S", 0)
    _Ops.last = None
    return cm


def _step(result, name):
    return next(s for s in result.steps if s.name == name)


def test_default_plan_is_unchanged(fake_host):
    result = rd.deploy_to_host("box", dry_run=True)
    names = [s.name for s in result.steps]
    assert names == ["ssh", "detect-os", "install", "service", "verify"]
    assert "| bash'" in _step(result, "install").detail
    assert "NAVIG_" not in _step(result, "install").detail


def test_profile_and_no_start_reach_the_installer(fake_host):
    result = rd.deploy_to_host("box", dry_run=True, profile="server", start=False)
    install = _step(result, "install").detail
    assert "| NAVIG_PROFILE=server NAVIG_NO_DAEMON=1 bash'" in install
    assert "service" not in [s.name for s in result.steps]


def test_unknown_profile_is_refused_before_any_ssh(fake_host):
    result = rd.deploy_to_host("box", profile="server; rm -rf ~")
    assert not result.ok
    assert _step(result, "profile").ok is False
    assert _Ops.last is None  # no SSH session was ever opened


def test_no_start_skips_the_service_step_live(fake_host):
    result = rd.deploy_to_host("box", start=False)
    assert result.ok
    assert not any("service install" in c for c in _Ops.last.commands)
    assert _step(result, "service").detail == "skipped (--no-start)"


def test_public_url_is_shell_quoted(fake_host):
    result = rd.deploy_to_host("box", dry_run=True, public_url="https://x.test/$(id)")
    assert "'https://x.test/$(id)'" in _step(result, "reachability").detail
