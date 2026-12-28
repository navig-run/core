"""A remote step that runs out of time is a failed step: the deploy rolls back.

`RemoteOperations.execute_command` RAISES when its limit is reached. Nothing in the deploy
caught that, and the limit was the 30 s meant for quick commands, so a slow `npm install`
crashed the deploy with the new files live, no rollback and no history entry.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from navig.deploy import engine as engine_mod
from navig.deploy.engine import DeployEngine
from navig.deploy.history import DeployHistory
from navig.deploy.models import (
    ApplyConfig,
    BackupConfig,
    DeployConfig,
    HealthConfig,
    PushConfig,
    RestartConfig,
)


class SlowRemote:
    """Answers every command, except those containing *stuck*, which time out."""

    def __init__(self, stuck: str) -> None:
        self.stuck, self.calls = stuck, []

    def execute_command(self, command, _server, timeout=None):
        self.calls.append((command, timeout))
        if self.stuck in command:
            raise RuntimeError(f"SSH connection timed out after {timeout}s")
        answer = "200" if "curl" in command else "10" if command.startswith("df") else ""
        return subprocess.CompletedProcess([], 0, stdout=answer, stderr="")

    def limit(self, part: str) -> int | None:
        return next(timeout for command, timeout in self.calls if part in command)


@pytest.fixture
def deploy(tmp_path: Path, monkeypatch):
    (tmp_path / "dist").mkdir()
    monkeypatch.setattr(engine_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        engine_mod.subprocess, "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout="sent 1 received 1", stderr=""),
    )

    def run(stuck: str):
        cfg = DeployConfig(
            push=PushConfig(source="./dist/", target="/srv/app/"),
            apply=ApplyConfig(commands=["npm ci"]),
            restart=RestartConfig(adapter="systemd", service="app"),
            health=HealthConfig(url="http://localhost/health", retries=1, timeout_seconds=30),
            backup=BackupConfig(enabled=True), app="app",
        )
        remote = SlowRemote(stuck)
        result = DeployEngine(
            config=cfg, server_config={"host": "h", "user": "u"}, remote_ops=remote,
            cache_dir=tmp_path, project_root=tmp_path,
        ).run()
        return result, remote

    return run


@pytest.mark.parametrize("stuck", ["npm ci", "systemctl restart", "curl"])
def test_a_step_that_times_out_rolls_the_deploy_back(deploy, tmp_path: Path, stuck: str) -> None:
    result, remote = deploy(stuck)
    assert not result.success
    assert "timed out" in result.error
    assert result.rolled_back
    assert any("navig-rollback" in command for command, _ in remote.calls)  # really restored
    assert DeployHistory(tmp_path).read()[0]["rolled_back"] is True


def test_a_restore_that_times_out_is_not_called_a_rollback(deploy, monkeypatch) -> None:
    monkeypatch.setattr(
        engine_mod.DeployEngine, "_phase_apply",
        lambda *_a: engine_mod.PhaseResult(
            phase=engine_mod.DeployPhase.APPLY, success=False, message="x", elapsed=0.0
        ),
    )
    result, _remote = deploy("navig-rollback")
    assert not result.success and not result.rolled_back


def test_long_steps_get_longer_than_a_quick_command(deploy) -> None:
    result, remote = deploy("nothing is stuck")
    assert result.success
    for part in ("cp -a", "npm ci", "systemctl restart"):
        assert remote.limit(part) >= 600, part
    # curl's own 30 s limit has to end first, or its answer is lost.
    assert remote.limit("curl") > 30
