"""A transfer takes as long as the file is big; only a silent server is cut off early."""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from navig import remote as remote_module
from navig.core.connection import REMOTE_STEP_TIMEOUT_S
from navig.remote import RemoteOperations

SERVER = {"host": "203.0.113.9", "user": "deploy"}


@pytest.fixture
def runs(monkeypatch):
    """Record every spawned process as (argv, timeout)."""
    seen: list[tuple[list[str], float]] = []

    def run(argv, **kwargs):
        seen.append((argv, kwargs["timeout"]))
        binary = "input" in kwargs
        empty = b"" if binary else ""
        return subprocess.CompletedProcess(argv, 0, stdout=empty, stderr=empty)

    monkeypatch.setattr(remote_module.subprocess, "run", run)
    return seen


@pytest.mark.parametrize("mode", ["scp", "exec"])
@pytest.mark.parametrize("direction", ["upload", "download"])
def test_a_large_file_is_not_cut_off_at_the_quick_command_limit(
    runs, monkeypatch, tmp_path, mode, direction
):
    monkeypatch.setenv("NAVIG_TRANSFER_MODE", mode)
    local = tmp_path / "site.tar.gz"
    local.write_bytes(b"data")
    ops = RemoteOperations(MagicMock())
    with patch.object(RemoteOperations, "is_windows_target", return_value=False):
        if direction == "upload":
            assert ops.upload_file(local, "/srv/site.tar.gz", SERVER)
        else:
            assert ops.download_file("/srv/site.tar.gz", local, SERVER)
    assert runs
    for argv, limit in runs:
        assert limit >= REMOTE_STEP_TIMEOUT_S
        assert "ConnectTimeout=10" in argv
        assert "ServerAliveInterval=15" in argv


def test_a_quick_command_keeps_the_short_limit(runs):
    RemoteOperations(MagicMock()).execute_command("uptime", SERVER)
    assert runs[0][1] == remote_module._SSH_TIMEOUT
