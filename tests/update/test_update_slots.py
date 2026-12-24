"""Release slots — stage → smoke → swap → health gate → rollback, against a simulated host.

The fake system below stands in for uv, the staged venv's binaries and ``systemctl --user``,
and a ``/health`` probe that answers with whatever release the live ``venv`` symlink points
at (that is exactly what the real gateway does: it reports the code it was started from).
Each scenario flips one knob — a version mismatch, a release that never comes up, a crash
loop — and asserts both the verdict AND the filesystem: which slot is live afterwards.

Slot swaps replace a directory symlink with ``rename(2)``; Windows refuses that without
elevation and slots are never used there (``UpdateEngine._slot_manager`` returns None on
``nt``), so the filesystem scenarios run on POSIX only. The pure helpers run everywhere.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from navig.update.slots import (
    RELEASE_FILE,
    ReleaseSpec,
    SlotManager,
    check_navig_floors,
    health_matches,
    runtime_dir_from_prefix,
)

posix_only = pytest.mark.skipif(os.name == "nt", reason="slot swaps are POSIX-only by design")


def _cp(rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out, stderr=err)


class FakeHost:
    """uv + venv binaries + systemctl + /health for one runtime dir."""

    def __init__(self, root: Path):
        self.root = root
        self.reported_version: str | None = None  # None = report the spec's version
        self.import_ok = True
        self.install_ok = True
        self.unhealthy_releases: set[str] = set()
        self.crashloop_releases: set[str] = set()
        self.nrestarts = 0
        self.active = "active"
        self.restarts = 0
        self.installs: list[list[str]] = []
        self.dists = [
            {"name": "navig", "version": "3.35.0", "direct_url": None, "requires": []},
            {"name": "navig-telegram", "version": "0.1.7", "direct_url": None, "requires": ["navig>=3.27.2"]},
        ]
        self.now = 0.0

    # clock / sleep share one timeline
    def clock(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += s

    def live_release(self) -> str | None:
        try:
            return json.loads((self.root / "venv" / RELEASE_FILE).read_text())["release_id"]
        except (OSError, ValueError, KeyError):
            return None

    def probe(self):
        rid = self.live_release()
        if rid in self.unhealthy_releases:
            return None
        return {"status": "ok", "canonical": True, "release": rid}

    def __call__(self, cmd, timeout=None, env=None, cwd=None):
        c = [str(x) for x in cmd]
        if len(c) > 2 and c[1] == "venv":
            target = Path(c[2])
            (target / "bin").mkdir(parents=True)
            (target / "bin" / "python").write_text("#!fake\n")
            (target / "bin" / "navig").write_text("#!fake\n")
            (target / "pyvenv.cfg").write_text("home = /opt/python/bin\n")
            return _cp()
        if c[1:3] == ["pip", "compile"]:
            lock = Path(c[c.index("--output-file") + 1])
            self.lock_seen = lock.read_text()  # the preferences uv would start from
            return _cp()
        if c[1:3] == ["pip", "install"]:
            self.installs.append(c)
            return _cp() if self.install_ok else _cp(1, err="resolution failed: navig-x needs navig<3")
        if c[0].endswith("/bin/navig") and "--version" in c:
            spec_version = self.reported_version or self._staged_version
            return _cp(out=f"navig {spec_version}\n")
        if "-c" in c and "import navig.daemon.entry" in c:
            return _cp() if self.import_ok else _cp(1, err="ModuleNotFoundError: navig.daemon")
        if "-I" in c and "-c" in c:
            return _cp(out=json.dumps(self.dists) + "\n")
        if c[0] == "systemctl":
            return self._systemctl(c[2:])
        if c[0] in ("/bin/sh", "cmd"):
            return _cp()
        raise AssertionError(f"unexpected command {c}")

    _staged_version = "3.35.0"

    def _systemctl(self, args):
        if args[0] == "restart":
            self.restarts += 1
            return _cp()
        if args[0] == "show":
            prop = args[args.index("-p") + 1]
            if prop == "ActiveState":
                return _cp(out=self.active + "\n")
            if prop == "NRestarts":
                if self.live_release() in self.crashloop_releases:
                    self.nrestarts += 1
                return _cp(out=f"{self.nrestarts}\n")
            if prop == "ExecStart":
                launcher = Path.home() / ".local" / "bin" / "navig"
                return _cp(out=f"{{ path={launcher} ; argv[]={launcher} email watch }}\n")
        if args[0] == "list-units":
            return _cp(out="navig-agent.service loaded active running x\nnavig-mail-watch.service loaded active running y\n")
        return _cp()


def _legacy_runtime(root: Path, version: str = "3.34.0") -> None:
    venv = root / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!fake\n")
    (venv / "pyvenv.cfg").write_text("home = /opt/python/bin\n")


def _manager(root: Path, host: FakeHost, **kw) -> SlotManager:
    return SlotManager(
        root, uv="/fake/uv", runner=host, probe=host.probe, sleep=host.sleep, clock=host.clock,
        settle_s=4, poll_s=1, health_timeout_s=30, min_free_factor=0, **kw,
    )


def _spec(rid: str = "3.35.0-abc123def-20261219120000", version: str = "3.35.0") -> ReleaseSpec:
    return ReleaseSpec(release_id=rid, version=version, packages=["/wh/navig-3.35.0-py3-none-any.whl", "navig-telegram"])


# ---------------------------------------------------------------------------
# Pure helpers (every OS)
# ---------------------------------------------------------------------------


class TestHealthMatches:
    def test_release_must_be_ours(self):
        ok, detail = health_matches({"status": "ok", "release": "old"}, _spec())
        assert not ok and "expected" in detail

    def test_release_match(self):
        assert health_matches({"status": "ok", "canonical": True, "release": _spec().release_id}, _spec())[0]

    def test_version_fallback(self):
        assert health_matches({"status": "ok", "version": "3.35.0"}, _spec())[0]
        assert not health_matches({"status": "ok", "version": "3.34.0"}, _spec())[0]

    def test_non_canonical_rejected(self):
        assert not health_matches({"status": "ok", "canonical": False, "release": _spec().release_id}, _spec())[0]

    def test_silence_is_failure(self):
        assert health_matches(None, _spec()) == (False, "/health not answering")

    def test_legacy_build_only_proves_alive(self):
        ok, detail = health_matches({"status": "ok"}, _spec())
        assert ok and "no version" in detail


class TestFloors:
    def test_plugin_floor_above_core_fails(self):
        dists = [
            {"name": "navig", "version": "3.30.0", "requires": []},
            {"name": "navig-telegram", "version": "0.2.0", "requires": ["navig>=3.31.0"]},
        ]
        errors = check_navig_floors(dists)
        assert len(errors) == 1 and "navig-telegram" in errors[0]

    def test_satisfied_floor_and_extras_marker_ignored(self):
        dists = [
            {"name": "navig", "version": "3.35.0", "requires": []},
            {"name": "navig-a", "version": "1", "requires": ["navig>=3.0", "navig[telegram]>=9; extra == 'x'"]},
        ]
        assert check_navig_floors(dists) == []

    def test_missing_core_is_an_error(self):
        assert check_navig_floors([{"name": "navig-a", "version": "1", "requires": []}])


def test_runtime_dir_from_prefix(monkeypatch, tmp_path):
    monkeypatch.delenv("NAVIG_RUNTIME_DIR", raising=False)
    assert runtime_dir_from_prefix(tmp_path / "runtime" / "venv") == tmp_path / "runtime"
    assert runtime_dir_from_prefix(tmp_path / "runtime" / "releases" / "x") == tmp_path / "runtime"
    monkeypatch.setenv("NAVIG_RUNTIME_DIR", str(tmp_path / "e2e"))
    assert runtime_dir_from_prefix(tmp_path / "whatever") == tmp_path / "e2e"


# ---------------------------------------------------------------------------
# The pipeline (POSIX)
# ---------------------------------------------------------------------------


@posix_only
class TestApply:
    def test_first_apply_adopts_legacy_and_goes_live(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        res = _manager(tmp_path, host).apply(_spec(), expect_dists=["navig", "navig-telegram"])
        assert res.ok, res.to_dict()
        assert (tmp_path / "venv").is_symlink()
        assert host.live_release() == _spec().release_id
        prev = (tmp_path / "previous").resolve()
        assert prev.name.startswith("legacy-") and prev.parent.name == "releases"
        assert res.previous_id == prev.name
        assert host.restarts == 1
        # the other unit that runs from this runtime is named, not silently left stale
        assert res.stale_units == ["navig-mail-watch"]

    def test_smoke_failure_changes_nothing(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        host.reported_version = "3.34.0"  # the staged slot is not what we asked for
        res = _manager(tmp_path, host).apply(_spec())
        assert not res.ok and "smoke" in (res.error or "")
        assert not (tmp_path / "venv").is_symlink(), "legacy venv must stay exactly as it was"
        assert not (tmp_path / "releases" / _spec().release_id).exists(), "failed stage must be removed"
        assert host.restarts == 0

    def test_install_failure_changes_nothing(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        host.install_ok = False
        res = _manager(tmp_path, host).apply(_spec())
        assert not res.ok and "install failed" in (res.error or "")
        assert not (tmp_path / "venv").is_symlink()
        assert host.restarts == 0

    def test_lost_plugin_fails_smoke(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        res = _manager(tmp_path, host).apply(_spec(), expect_dists=["navig", "navig-telegram", "navig-outpost"])
        assert not res.ok and "navig-outpost" in (res.error or "")

    def test_unhealthy_release_is_rolled_back(self, tmp_path, monkeypatch):
        incidents = []
        monkeypatch.setattr("navig.update.slots._record_incident", lambda e, **d: incidents.append((e, d)))
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        host.unhealthy_releases.add(_spec().release_id)
        res = _manager(tmp_path, host).apply(_spec())
        assert not res.ok and res.rolled_back
        live = (tmp_path / "venv").resolve()
        assert live.name.startswith("legacy-"), "the previous release must be live again"
        assert host.restarts == 2  # new release, then the rollback
        assert incidents and incidents[0][0] == "update_rolled_back"
        assert incidents[0][1]["restored_healthy"] is True

    def test_crash_loop_is_rolled_back(self, tmp_path, monkeypatch):
        monkeypatch.setattr("navig.update.slots._record_incident", lambda e, **d: None)
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        host.crashloop_releases.add(_spec().release_id)
        res = _manager(tmp_path, host).apply(_spec())
        assert not res.ok and res.rolled_back
        assert "crash loop" in (res.error or "")

    def test_second_apply_moves_previous_and_prunes(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        mgr = _manager(tmp_path, host, keep=2)
        assert mgr.apply(_spec("r1-20261219000001")).ok
        assert mgr.apply(_spec("r2-20261219000002")).ok
        res = mgr.apply(_spec("r3-20261219000003"))
        assert res.ok
        assert host.live_release() == "r3-20261219000003"
        assert (tmp_path / "previous").resolve().name == "r2-20261219000002"
        names = sorted(p.name for p in mgr.list_releases())
        assert names == ["r2-20261219000002", "r3-20261219000003"], names

    def test_no_restart_leaves_daemon_on_old_code(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        res = _manager(tmp_path, host).apply(_spec(), restart=False)
        assert res.ok and host.restarts == 0
        assert res.stale_units == ["navig-agent"]

    def test_concurrent_apply_is_refused(self, tmp_path):
        import fcntl

        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        mgr = _manager(tmp_path, host)
        with open(mgr.lock_path, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = mgr.apply(_spec())
        assert not res.ok and "another update is running" in (res.error or "")

    def test_patched_in_place_files_block_unless_allowed(self, tmp_path):
        _legacy_runtime(tmp_path)
        site = tmp_path / "venv" / "lib" / "python3.12" / "site-packages"
        (site / "navig").mkdir(parents=True)
        original = b"print('wheel')\n"
        digest = base64.urlsafe_b64encode(hashlib.sha256(original).digest()).rstrip(b"=").decode()
        (site / "navig" / "seam.py").write_bytes(b"print('patched by hand')\n")
        (site / "navig-3.34.0.dist-info").mkdir()
        (site / "navig-3.34.0.dist-info" / "RECORD").write_text(f"navig/seam.py,sha256={digest},15\n")
        host = FakeHost(tmp_path)
        mgr = _manager(tmp_path, host)
        assert mgr.patched_files() == ["navig/seam.py"]
        res = mgr.apply(_spec())
        assert not res.ok and "patched in place" in (res.error or "")
        res = mgr.apply(_spec(), allow_dropping_patches=True)
        assert res.ok and any("patched in place" in w for w in res.warnings)

    def test_hooks_run_and_failing_post_stage_aborts(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        calls = []
        original = host.__call__

        def runner(cmd, timeout=None, env=None, cwd=None):
            if cmd[0] == "/bin/sh":
                calls.append((cmd[2], env.get("NAVIG_STAGE_VENV")))
                return _cp(1, err="restore failed") if "fail" in cmd[2] else _cp()
            return original(cmd, timeout=timeout, env=env, cwd=cwd)

        mgr = SlotManager(tmp_path, uv="/fake/uv", runner=runner, probe=host.probe, sleep=host.sleep,
                          clock=host.clock, settle_s=4, poll_s=1, min_free_factor=0,
                          hooks={"post_stage": ["./restore.sh fail"]})
        res = mgr.apply(_spec())
        assert not res.ok and "hook:post_stage" in (res.error or "")
        assert calls and calls[0][1].endswith(_spec().release_id)
        assert not (tmp_path / "venv").is_symlink()

    def test_failed_update_keeps_the_previous_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setattr("navig.update.slots._record_incident", lambda e, **d: None)
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        mgr = _manager(tmp_path, host)
        assert mgr.apply(_spec("r1-20261219000001")).ok
        legacy = (tmp_path / "previous").resolve()
        host.unhealthy_releases.add("r2-20261219000002")
        res = mgr.apply(_spec("r2-20261219000002"))
        assert res.rolled_back
        assert host.live_release() == "r1-20261219000001"
        assert (tmp_path / "previous").resolve() == legacy, "the fallback chain must survive"

    def test_detached_update_unit_is_not_reported_stale(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        original = host._systemctl

        def systemctl(args):
            if args[0] == "list-units":
                return _cp(out="navig-agent.service x\nnavig-update-20261219-1.service y\n")
            return original(args)

        host._systemctl = systemctl
        assert _manager(tmp_path, host).stale_units() == []


    def test_hung_restart_still_rolls_back(self, tmp_path, monkeypatch):
        """Codex P1: a TimeoutExpired from systemctl must not escape the rollback boundary."""
        monkeypatch.setattr("navig.update.slots._record_incident", lambda e, **d: None)
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        original = host._systemctl
        hang = {"left": 1}

        def systemctl(args):
            if args[0] == "restart" and hang["left"]:
                hang["left"] -= 1
                raise subprocess.TimeoutExpired(["systemctl", "--user", "restart"], 120)
            return original(args)

        host._systemctl = systemctl
        res = _manager(tmp_path, host).apply(_spec())
        assert not res.ok and res.rolled_back
        assert "timed out" in (res.error or "")
        assert (tmp_path / "venv").resolve().name.startswith("legacy-"), "must not stay on the unverified slot"

    def test_failed_slot_is_discarded_so_the_same_release_can_be_retried(self, tmp_path, monkeypatch):
        """Codex P2: after a rollback the same wheelhouse id must be applicable again."""
        monkeypatch.setattr("navig.update.slots._record_incident", lambda e, **d: None)
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        mgr = _manager(tmp_path, host)
        host.unhealthy_releases.add(_spec().release_id)
        assert mgr.apply(_spec()).rolled_back
        assert not (tmp_path / "releases" / _spec().release_id).exists()
        host.unhealthy_releases.clear()  # the transient problem is fixed
        res = mgr.apply(_spec())
        assert res.ok, res.to_dict()
        assert host.live_release() == _spec().release_id

    def test_third_party_versions_are_preferences_and_moves_are_reported(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        host.dists += [
            {"name": "httpx", "version": "0.28.1", "direct_url": None, "requires": []},
            {"name": "pypdf", "version": "7.4.2", "direct_url": None, "requires": []},
        ]
        spec = _spec()
        spec.prefer = {"httpx": "0.28.1", "pypdf": "6.21.2"}
        res = _manager(tmp_path, host).apply(spec)
        assert res.ok, res.to_dict()
        assert host.lock_seen.splitlines() == ["httpx==0.28.1", "pypdf==6.21.2"]
        assert host.installs[0][-2] == "-r", "the resolved lock is installed, not a second resolve"
        assert res.warnings == ["1 third-party package(s) moved: pypdf 6.21.2 → 7.4.2"]

    def test_hung_resolve_leaves_no_half_slot(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)

        def runner(cmd, **kw):
            if "compile" in cmd:
                raise subprocess.TimeoutExpired(cmd, 600)
            return host(cmd, **kw)

        mgr = _manager(tmp_path, host)
        mgr._run = __import__("navig.update.slots", fromlist=["_guarded"])._guarded(runner)
        res = mgr.apply(_spec())
        assert not res.ok and "timed out" in (res.error or "")
        assert not (tmp_path / "releases" / _spec().release_id).exists()
        assert not (tmp_path / "venv").is_symlink()

    def test_rearmed_unit_is_not_reported_stale(self, tmp_path):
        _legacy_runtime(tmp_path)
        host = FakeHost(tmp_path)
        assert _manager(tmp_path, host, rearm_units=["navig-mail-watch"]).stale_units() == []
