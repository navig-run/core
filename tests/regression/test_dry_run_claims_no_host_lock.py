"""A ``--dry-run`` mutates nothing, so it must not claim (or be blocked by) the host lock.

The guarded security and backup commands called ``host_lock.guard_remote`` BEFORE their
dry-run return: a preview could fail on another session's lock, or claim the host and block
that session's real work. The maintenance and scaffold commands already skipped the guard on
a dry run; these now do the same.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig.core import host_lock


@pytest.fixture()
def _no_guard(monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("a dry run claimed the host lock")

    monkeypatch.setattr(host_lock, "guard_remote", _boom)


@pytest.fixture()
def _fake_host(monkeypatch, tmp_path):
    cm = SimpleNamespace(
        load_server_config=lambda name: {"host": "h"},
        backups_dir=tmp_path / "backups",
    )

    def _no_remote(*_a, **_k):
        raise AssertionError("a dry run reached the host")

    from navig.commands import security

    monkeypatch.setattr(security, "get_config_manager", lambda: cm)
    monkeypatch.setattr(security, "require_active_server", lambda options, cfg: "box")
    monkeypatch.setattr(
        security, "RemoteOperations", lambda _cm: SimpleNamespace(execute_command=_no_remote)
    )
    import navig.cli.recovery as recovery
    import navig.config as config
    import navig.remote as remote

    monkeypatch.setattr(config, "get_config_manager", lambda: cm)
    monkeypatch.setattr(recovery, "require_active_server", lambda options, cfg: "box")
    monkeypatch.setattr(
        remote, "RemoteOperations", lambda _cm: SimpleNamespace(execute_command=_no_remote)
    )
    return cm


DRY = {"dry_run": True}


@pytest.mark.usefixtures("_no_guard", "_fake_host")
@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.firewall_add_rule(22, "tcp", "any", DRY),
        lambda s: s.firewall_remove_rule(22, "tcp", DRY),
        lambda s: s.firewall_enable(DRY),
        lambda s: s.firewall_disable(DRY),
        lambda s: s.fail2ban_unban("10.0.0.1", None, DRY),
        lambda s: s.check_security_updates(DRY),
    ],
    ids=["add-rule", "remove-rule", "enable", "disable", "unban", "updates"],
)
def test_security_dry_runs_claim_no_lock(call):
    from navig.commands import security

    call(security)


@pytest.mark.usefixtures("_no_guard", "_fake_host")
def test_backup_dry_run_claims_no_lock():
    from navig.commands import backup

    backup.backup_system_config("preview", DRY)


def test_a_real_run_still_claims_the_lock(monkeypatch, _fake_host):
    """The guard is skipped ONLY for a dry run."""
    from navig.commands import security

    class _Claimed(Exception):
        pass

    def _claim(*_a, **_k):
        raise _Claimed

    monkeypatch.setattr(host_lock, "guard_remote", _claim)
    with pytest.raises(_Claimed):
        security.firewall_enable({})
