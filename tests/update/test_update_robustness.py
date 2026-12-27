"""Regressions for the update defects found on 2026-12-19, one test per defect.

* a source that could not answer (PyPI down) was reported as "All nodes updated ✓";
* the remote check read ``version`` from ``navig version --json``, which only said
  ``navig_version`` → every remote node "unknown" → never behind;
* the remote install merged stderr into stdout and then grepped stderr → never failed;
* the local verify passed whatever version it read back;
* wheelhouse builds share a version string, so identity must come from the commit.
"""

from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from navig.update.checker import REMOTE_VERSION_CMD, VersionChecker
from navig.update.lifecycle import UpdateEngine, _last_json_object
from navig.update.models import NodeResult, UpdateResult, VersionInfo
from navig.update.sources import SourceError
from navig.update.targets import UpdateTarget


def _src(latest="3.35.0", error: Exception | None = None):
    src = MagicMock()
    src.label = "mock"
    if error:
        src.latest_version.side_effect = error
    else:
        src.latest_version.return_value = latest
    return src


class TestSourceErrorIsNotSuccess:
    def test_unreachable_and_source_error_fail_the_result(self):
        for reason in ("unreachable", "source error"):
            r = UpdateResult(node_results=[NodeResult("n", ok=False, skipped=True, skip_reason=reason)])
            assert not r.success, reason
            assert r.failed_nodes

    def test_up_to_date_and_dry_run_still_succeed(self):
        for reason in ("already up-to-date", "dry-run"):
            assert UpdateResult(node_results=[NodeResult("n", ok=True, skipped=True, skip_reason=reason)]).success

    def test_engine_marks_pypi_outage_as_source_error(self):
        target = UpdateTarget(node_id="local", type="local")
        with patch("navig.commands.update._is_navig_git_checkout", return_value=False):
            engine = UpdateEngine([target], source=_src(error=SourceError("PyPI request failed: timeout")),
                                  remote_ops=MagicMock())
            result = engine.run()
        nr = result.node("local")
        assert nr.skip_reason == "source error"
        assert "PyPI request failed" in (nr.error or "")
        assert not result.success


class TestRemoteCheck:
    def _ops(self, stdout):
        ops = MagicMock()
        ops.execute_command.return_value = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
        return ops

    def test_reads_navig_version_key(self):
        ops = self._ops(json.dumps({"navig_version": "3.34.0", "python_version": "3.12"}))
        vi = VersionChecker(_src("3.35.0"), ops).check_ssh("outpost", {})
        assert vi.current == "3.34.0" and vi.needs_update

    def test_probes_runtime_binary_not_path(self):
        ops = self._ops(json.dumps({"version": "3.35.0"}))
        VersionChecker(_src(), ops).check_ssh("outpost", {})
        cmd = ops.execute_command.call_args.args[0]
        assert cmd == REMOTE_VERSION_CMD
        assert cmd.startswith('"$HOME/.navig/runtime/venv/bin/navig" version --json')

    def test_silent_remote_is_an_error_not_up_to_date(self):
        vi = VersionChecker(_src("3.35.0"), self._ops("")).check_ssh("outpost", {})
        assert vi.error and not vi.reachable


class TestRemoteInstall:
    def _engine(self, stdout, rc=0):
        ops = MagicMock()
        ops.execute_command.return_value = subprocess.CompletedProcess([], rc, stdout=stdout, stderr="")
        return UpdateEngine([], source=_src(), remote_ops=ops), ops

    def test_failure_in_json_result_raises(self):
        out = "progress…\n" + json.dumps({"success": False, "nodes": [{"error": "health: crash loop"}]}, indent=2)
        engine, _ = self._engine(out)
        with pytest.raises(RuntimeError, match="crash loop"):
            engine._install_ssh(UpdateTarget("outpost", "ssh", {}), "wheelhouse")

    def test_nonzero_rc_without_json_raises(self):
        engine, _ = self._engine("bash: navig: command not found", rc=127)
        with pytest.raises(RuntimeError, match="rc=127"):
            engine._install_ssh(UpdateTarget("outpost", "ssh", {}), "stable")

    def test_success_and_long_timeout(self):
        engine, ops = self._engine(json.dumps({"success": True, "nodes": [{"ok": True}]}))
        engine._install_ssh(UpdateTarget("outpost", "ssh", {}), "stable")
        assert ops.execute_command.call_args.kwargs["timeout"] >= 600
        assert "pip install" not in ops.execute_command.call_args.args[0]

    def test_last_json_object(self):
        assert _last_json_object('line\n{\n  "a": 1\n}') == {"a": 1}
        assert _last_json_object('{"a": 2}') == {"a": 2}
        assert _last_json_object("no json") is None


class TestStrictVerify:
    def test_wrong_version_after_install_fails_verify(self):
        engine = UpdateEngine([], source=_src(), remote_ops=MagicMock())
        engine._expected_version = "3.35.0"
        engine._install_type = "pip"
        nr = NodeResult("local")
        with patch("navig.update.lifecycle._fresh_version", return_value="3.34.0"):
            with pytest.raises(RuntimeError, match="expected 3.35.0"):
                engine._verify_version(UpdateTarget("local", "local"), nr)
        assert nr.new_version == "3.34.0"

    def test_git_install_is_not_version_checked(self):
        engine = UpdateEngine([], source=_src(), remote_ops=MagicMock())
        engine._expected_version = "3.35.0"
        engine._install_type = "git"
        with patch("navig.update.lifecycle._fresh_version", return_value="3.34.0"):
            engine._verify_version(UpdateTarget("local", "local"), NodeResult("local"))


class TestBuildIdentity:
    def test_same_version_new_commit_needs_update(self):
        vi = VersionInfo("o", current="3.34.0", latest="3.34.0", current_commit="13a770ac7",
                         latest_release="3.34.0-1ece22ff7-x", latest_commit="1ece22ff7b00")
        assert vi.needs_update

    def test_same_commit_is_up_to_date(self):
        vi = VersionInfo("o", current="3.34.0", latest="3.34.0", current_commit="1ece22ff7",
                         latest_release="3.34.0-1ece22ff7-x", latest_commit="1ece22ff7b00")
        assert not vi.needs_update

    def test_unknown_commit_falls_back_to_release_id(self):
        vi = VersionInfo("o", current="3.34.0", latest="3.34.0", current_release="a", latest_release="b")
        assert vi.needs_update


class TestNeverShipOlder:
    def _repo(self, tmp_path):
        def git(*a):
            return subprocess.run(["git", "-C", str(tmp_path), *a], capture_output=True, text=True, check=True).stdout.strip()

        git("init", "-q")
        git("config", "user.email", "t@example.invalid")
        git("config", "user.name", "t")
        (tmp_path / "f").write_text("1")
        git("add", "f")
        git("commit", "-qm", "one")
        c1 = git("rev-parse", "HEAD")
        (tmp_path / "f").write_text("2")
        git("commit", "-qam", "two")
        c2 = git("rev-parse", "HEAD")
        return c1, c2

    def test_ancestry(self, tmp_path):
        from navig.update.build import contains_commit

        c1, c2 = self._repo(tmp_path)
        assert contains_commit(tmp_path, c2, c1) is True    # newer build contains what runs
        assert contains_commit(tmp_path, c1, c2) is False   # stale build: refuse
        assert contains_commit(tmp_path, c2, "deadbeef" * 5) is None  # unknown: cannot prove


    def test_reads_the_commit_from_the_real_version_output(self, capsys, monkeypatch):
        """The guard is only as good as this read: feed it what `version --json` prints."""
        from navig.commands.upgrade import run_version
        from navig.update.build import remote_commit

        monkeypatch.setattr("navig.update.identity.local_identity", lambda: {"commit": "48531eb49"})
        run_version(json_output=True)
        printed = capsys.readouterr().out

        def ops(stdout):
            m = MagicMock()
            m.execute_command.return_value = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
            return m

        assert remote_commit({}, ops(printed)) == "48531eb49"
        assert remote_commit({}, ops("Applying migrations...\n" + printed)) == "48531eb49"
        assert remote_commit({}, ops("")) is None
        assert remote_commit({}, ops('{"navig_version": "3.30.0"}')) is None


class TestWheelCommitIdentity:
    def test_both_recorded_forms(self):
        from navig.update.identity import _COMMIT_IN_WHEEL

        m = _COMMIT_IN_WHEEL.search("file:///tmp/navig-3.34.0-13a770ac7-py3-none-any.whl")
        assert (m.group("sha") or m.group("dir")) == "13a770ac7"
        m = _COMMIT_IN_WHEEL.search("file:///tmp/navig-main-95738bcad0/navig-3.33.0-py3-none-any.whl")
        assert (m.group("sha") or m.group("dir")) == "95738bcad0"
        assert _COMMIT_IN_WHEEL.search("file:///tmp/navig-3.34.0-py3-none-any.whl") is None


def test_unattended_update_never_asks_to_publish(monkeypatch):
    """The redeploy prompts default to yes and publish; without a terminal they stay silent."""
    import io

    from navig.commands import update as U

    asked = []
    monkeypatch.setattr(U.typer, "confirm", lambda *a, **k: asked.append(a) or True)
    monkeypatch.setattr(U.subprocess, "run", lambda *a, **k: asked.append(a))
    monkeypatch.setattr("navig.core.Config", lambda *a, **k: {"deck.public_url": "https://x", "deck.deployed_version": "0.0.1"})
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    U._offer_redeploys(None)
    assert asked == []

    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("sys.stdin", Tty(""))
    U._offer_redeploys(None)
    assert asked, "a person at a terminal is still offered the redeploy"
