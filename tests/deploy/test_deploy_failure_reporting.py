"""A failed deploy says what failed and whether the rollback really recovered.

Every rollback used to be reported as "Health check failed. Rolled back to previous
state.", whatever had failed and even when the restart after it failed too. A dry run that
found a problem said "Dry run complete" and exited 0.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import typer

from navig.commands import deploy as cmd
from navig.deploy import engine as engine_mod
from navig.deploy.models import DeployConfig, DeployResult, PushConfig, SnapshotRecord


def _roll_back(monkeypatch, tmp_path: Path, *, restore=(True, "ok"), restart=(True, "ok"),
               health=(True, "ok"), snapshot=True, dry_run=False) -> tuple[DeployResult, MagicMock]:
    cfg = DeployConfig()
    cfg.push = PushConfig(source="./dist/", target="/srv/app/")
    engine = engine_mod.DeployEngine(
        config=cfg, server_config={"host": "h"}, remote_ops=MagicMock(),
        cache_dir=tmp_path, project_root=tmp_path,
    )
    snap = SnapshotRecord(path="/b/s", created_at="2026-01-01T00:00:00") if snapshot else None
    engine._dry_run, engine._snapshot = dry_run, snap
    engine._rollback_mgr = MagicMock()
    engine._rollback_mgr.load_state.return_value = None
    engine._rollback_mgr.restore_snapshot.return_value = restore
    monkeypatch.setattr(
        engine_mod, "build_adapter", lambda *_a: SimpleNamespace(restart=lambda: restart)
    )
    monkeypatch.setattr(
        engine_mod, "HealthChecker", lambda *_a: SimpleNamespace(check=lambda: health)
    )
    now = datetime.now(tz=timezone.utc)
    result = DeployResult(success=False, host="h", app="a", started_at=now, finished_at=now,
                          error="rsync: disk full", dry_run=dry_run)
    return engine._maybe_rollback(result, lambda *_a: None), engine._rollback_mgr


@pytest.mark.parametrize(
    ("how", "rolled_back", "why"),
    [
        ({}, True, None),
        ({"restart": (False, "unit missing")}, True, "restart failed: unit missing"),
        ({"health": (False, "HTTP 502")}, True, "health check failed: HTTP 502"),
        ({"restore": (False, "no space")}, False, "restore failed: no space"),
        ({"snapshot": False}, False, "no snapshot to restore"),
    ],
)
def test_the_result_records_how_far_the_rollback_got(
    monkeypatch, tmp_path, capsys, how, rolled_back, why
) -> None:
    result, _mgr = _roll_back(monkeypatch, tmp_path, **how)
    assert (result.rolled_back, result.rollback_error) == (rolled_back, why)
    assert result.to_dict()["rollback_error"] == why

    cmd._ProgressRenderer().print_summary(result)
    out = " ".join(capsys.readouterr().out.split())
    assert "rsync: disk full" in out  # the real cause, not a guess
    assert ("Rolled back to the previous state" in out) is (why is None)
    assert why is None or why in out


def test_a_failed_dry_run_has_nothing_to_roll_back(monkeypatch, tmp_path, capsys) -> None:
    result, mgr = _roll_back(monkeypatch, tmp_path, dry_run=True)
    mgr.restore_snapshot.assert_not_called()
    cmd._ProgressRenderer(dry_run=True).print_summary(result)
    out = " ".join(capsys.readouterr().out.split())
    assert "This deploy would fail: rsync: disk full" in out
    assert "Dry run complete" not in out


@pytest.fixture
def cli(monkeypatch, tmp_path):
    (tmp_path / ".navig").mkdir()
    (tmp_path / ".navig" / "deploy.yaml").write_text("host: h\napp: a\n", encoding="utf-8")
    monkeypatch.setattr(cmd, "_detect_project_root", lambda _cm: tmp_path)
    monkeypatch.setattr(cmd, "_get_cache_dir", lambda _cm: tmp_path)
    cm = MagicMock()
    cm.load_server_config.return_value = {"host": "h", "user": "u"}
    cm.get_global_config.return_value = {}
    monkeypatch.setattr("navig.config.get_config_manager", lambda *_a, **_k: cm)
    monkeypatch.setattr("navig.remote.RemoteOperations", MagicMock())
    return cm


@pytest.mark.parametrize("success", [True, False])
def test_a_dry_run_exits_like_the_deploy_it_previews(cli, monkeypatch, success) -> None:
    result = DeployResult(success=success, host="h", app="a", dry_run=True, error="x",
                          started_at=datetime.now(tz=timezone.utc))
    monkeypatch.setattr(engine_mod.DeployEngine, "run", lambda *_a, **_k: result)
    run = lambda: cmd.deploy_run(  # noqa: E731
        host=None, app=None, dry_run=True, skip_backup=False, no_auto_rollback=False, verbose=False
    )
    if success:
        run()
    else:
        with pytest.raises(typer.Exit) as stopped:
            run()
        assert stopped.value.exit_code == 1


@pytest.mark.parametrize("healthy", [True, False])
def test_a_manual_rollback_that_leaves_the_app_down_is_not_complete(
    cli, monkeypatch, capsys, healthy
) -> None:
    snap = SnapshotRecord(path="/b/s", created_at="2026-01-01T00:00:00")
    monkeypatch.setattr("navig.deploy.rollback.RollbackManager.load_state", lambda _s: snap)
    monkeypatch.setattr(
        "navig.deploy.rollback.RollbackManager.restore_snapshot", lambda _s, _snap: (True, "ok")
    )
    adapter = SimpleNamespace(restart=lambda: (True, "ok"))
    monkeypatch.setattr("navig.deploy.adapters.build_adapter", lambda *_a: adapter)
    monkeypatch.setattr("navig.deploy.health.HealthChecker.check", lambda _s: (healthy, "probe"))
    if healthy:
        cmd.deploy_rollback(host=None, app=None, dry_run=False)
        assert "Rollback complete" in capsys.readouterr().out
    else:
        with pytest.raises(typer.Exit) as stopped:
            cmd.deploy_rollback(host=None, app=None, dry_run=False)
        assert stopped.value.exit_code == 1
        assert "Rollback complete" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("auto_rollback", "restore_works", "dry_run", "remembered"),
    [
        (False, True, False, True),
        (True, False, False, True),
        (True, True, False, False),  # already back: nothing newer to remember
        (False, True, True, False),  # a dry run took no snapshot
    ],
)
def test_a_failed_deploy_that_stays_in_place_remembers_its_own_snapshot(
    monkeypatch, tmp_path, auto_rollback, restore_works, dry_run, remembered
) -> None:
    cfg = DeployConfig()
    cfg.push = PushConfig(source="./dist/", target="/srv/app/")
    engine = engine_mod.DeployEngine(
        config=cfg, server_config={"host": "h"}, remote_ops=MagicMock(),
        cache_dir=tmp_path, project_root=tmp_path,
    )
    mgr = MagicMock()
    fresh = SnapshotRecord(path="/b/fresh", created_at="2026-02-02T00:00:00")
    mgr.create_snapshot.return_value = fresh
    mgr.restore_snapshot.return_value = (restore_works, "x")
    monkeypatch.setattr(engine_mod, "RollbackManager", lambda **_k: mgr)
    good = SimpleNamespace(success=True, message="")
    bad = SimpleNamespace(success=False, message="disk full")
    monkeypatch.setattr(engine, "_phase_pre_check", lambda *_a: good)
    monkeypatch.setattr(engine, "_phase_push", lambda *_a: bad)
    monkeypatch.setattr(engine, "_record_history", lambda _r: None)
    monkeypatch.setattr(
        engine_mod, "build_adapter", lambda *_a: SimpleNamespace(restart=lambda: (True, ""))
    )
    result = engine.run(dry_run=dry_run, auto_rollback=auto_rollback)
    assert not result.success
    assert mgr.save_state.call_args_list == ([((fresh,),)] if remembered else [])
    assert result.snapshot == (fresh if remembered else None)
