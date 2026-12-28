"""A restore must never destroy the deployment it is supposed to be saving.

`restore_snapshot` used to send one command::

    rm -rf <target> && mv <snapshot> <target>

which deletes the live deployment *before* knowing whether it can be replaced. Three
ways that loses a site, all reachable:

* **the snapshot is not there.** The state file is local and the snapshots are remote,
  so they drift — a pruned snapshot, a restored `~/.navig`, a different host. `rm -rf`
  runs first, `mv` then fails, and the deployment is gone with nothing to put back.
* **`mv` fails for any other reason** (permissions, full disk): same outcome.
* **`mv` CONSUMES the snapshot.** After one successful rollback the snapshot no longer
  exists, but `last_deploy_<app>.json` still names it. Running `navig deploy rollback`
  a second time — the obvious thing to do when the first did not fix it — deletes the
  deployment and then fails. Nothing is left.

The existing tests asserted only the returned `(success, message)` tuple, never the
command, so the shape was never examined by anything.

These tests pin the sequence itself, and then run the generated script against a real
temporary filesystem so the safety properties are demonstrated rather than asserted.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

from navig.deploy.models import BackupConfig, SnapshotRecord
from navig.deploy.rollback import RollbackManager
from tests.fixtures.posix_shell import POSIX_SHELL, needs_posix_shell

SNAP = "/var/backups/myapp/20240101"


def _result(returncode: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    r = MagicMock()
    r.returncode = returncode
    r.stdout = stdout
    r.stderr = stderr
    return r


def _manager(tmp_path: Path, remote: MagicMock, *, target: str = "/var/www/myapp") -> RollbackManager:
    return RollbackManager(
        backup_cfg=BackupConfig(enabled=True, remote_path="/var/backups", keep_last=5),
        deploy_target=target,
        app_name="myapp",
        server_config={"host": "example.com"},
        remote_ops=remote,
        cache_dir=tmp_path,
        dry_run=False,
    )


def _script(tmp_path: Path, **kw) -> str:
    remote = MagicMock()
    remote.execute_command.return_value = _result(0)
    _manager(tmp_path, remote, **kw).restore_snapshot(
        SnapshotRecord(path=SNAP, created_at="20240101")
    )
    return remote.execute_command.call_args[0][0]


# ── the sequence itself ─────────────────────────────────────────────────────────


def test_the_snapshot_is_checked_before_anything_is_removed(tmp_path: Path) -> None:
    script = _script(tmp_path)

    guard = script.index(f"if [ ! -e {SNAP} ]")
    first_removal = script.index("rm -rf")
    assert guard < first_removal, "the existence check must come first"


def test_the_deployment_is_never_deleted_outright(tmp_path: Path) -> None:
    """`rm -rf <target>` as the first act is the whole bug."""
    script = _script(tmp_path)

    # nothing removes the target itself before the copy succeeds — only the staging dir
    before_copy = script.split("cp -a")[0]
    assert "rm -rf /var/www/myapp;" not in before_copy
    assert "rm -rf /var/www/myapp " not in before_copy
    assert 'mv /var/www/myapp "$st/old"' in script


def test_the_copy_completes_before_the_live_target_is_moved(tmp_path: Path) -> None:
    """Moving the target first left the site missing/partial for the whole copy."""
    script = _script(tmp_path)

    copy = script.index(f'cp -a {SNAP} "$st/new"')
    setaside = script.index('mv /var/www/myapp "$st/old"')
    assert copy < setaside


def test_staging_is_private_to_this_invocation(tmp_path: Path) -> None:
    """A fixed `<target>.navig-rollback-tmp` was `rm -rf`'d whoever owned it."""
    script = _script(tmp_path)

    assert "mktemp -d /var/www/myapp.navig-rollback.XXXXXX" in script
    assert "navig-rollback-tmp" not in script


def test_restore_gets_a_long_timeout(tmp_path: Path) -> None:
    """The 30 s SSH default would kill a large copy mid-way."""
    remote = MagicMock()
    remote.execute_command.return_value = _result(0)
    _manager(tmp_path, remote).restore_snapshot(SnapshotRecord(path=SNAP, created_at="20240101"))

    assert remote.execute_command.call_args.kwargs["timeout"] >= 600


def test_the_snapshot_is_copied_not_moved(tmp_path: Path) -> None:
    """`mv` consumes the snapshot; a second rollback then has nothing."""
    script = _script(tmp_path)

    assert f'cp -a {SNAP} "$st/new"' in script
    assert f"mv {SNAP}" not in script


def test_paths_are_shell_quoted(tmp_path: Path) -> None:
    script = _script(tmp_path, target="/var/www/my app")

    assert "'/var/www/my app'" in script
    assert "/var/www/my app " not in script.replace("'/var/www/my app'", "")


# ── failure modes are distinguishable ───────────────────────────────────────────


def test_a_missing_snapshot_reports_the_deployment_is_untouched(tmp_path: Path) -> None:
    remote = MagicMock()
    remote.execute_command.return_value = _result(RollbackManager._EXIT_SNAPSHOT_MISSING)

    ok, msg = _manager(tmp_path, remote).restore_snapshot(
        SnapshotRecord(path=SNAP, created_at="20240101")
    )

    assert ok is False
    assert "no longer exists" in msg
    assert "left untouched" in msg


def test_a_failed_copy_reports_the_deployment_is_untouched(tmp_path: Path) -> None:
    remote = MagicMock()
    remote.execute_command.return_value = _result(
        RollbackManager._EXIT_COPY_FAILED, stderr="No space left on device"
    )

    ok, msg = _manager(tmp_path, remote).restore_snapshot(
        SnapshotRecord(path=SNAP, created_at="20240101")
    )

    assert ok is False
    assert "left untouched" in msg
    assert "No space left on device" in msg


def test_a_failed_swap_reports_the_deployment_was_put_back(tmp_path: Path) -> None:
    remote = MagicMock()
    remote.execute_command.return_value = _result(RollbackManager._EXIT_SWAP_FAILED)

    ok, msg = _manager(tmp_path, remote).restore_snapshot(
        SnapshotRecord(path=SNAP, created_at="20240101")
    )

    assert ok is False
    assert "put back" in msg


def test_a_failed_setaside_reports_the_deployment_is_untouched(tmp_path: Path) -> None:
    remote = MagicMock()
    remote.execute_command.return_value = _result(
        RollbackManager._EXIT_SETASIDE_FAILED, stderr="Permission denied"
    )

    ok, msg = _manager(tmp_path, remote).restore_snapshot(
        SnapshotRecord(path=SNAP, created_at="20240101")
    )

    assert ok is False
    assert "left untouched" in msg


def test_success_still_reports_the_snapshot_it_restored(tmp_path: Path) -> None:
    remote = MagicMock()
    remote.execute_command.return_value = _result(0)

    ok, msg = _manager(tmp_path, remote).restore_snapshot(
        SnapshotRecord(path=SNAP, created_at="20240101")
    )

    assert ok is True
    assert SNAP in msg


# ── executed against a real filesystem ──────────────────────────────────────────

# By full path, resolved once: a bare "bash" on Windows is the WSL launcher (System32 wins
# over PATH), which would run this RESTORE script against WSL-translated paths.
_SH = POSIX_SHELL
needs_sh = needs_posix_shell


def _run(tmp_path: Path, *, target: Path, snapshot: Path) -> subprocess.CompletedProcess:
    """Generate the real restore script for these paths and execute it."""
    remote = MagicMock()
    remote.execute_command.return_value = _result(0)
    RollbackManager(
        backup_cfg=BackupConfig(enabled=True, remote_path=str(tmp_path), keep_last=5),
        deploy_target=str(target),
        app_name="myapp",
        server_config={},
        remote_ops=remote,
        cache_dir=tmp_path,
        dry_run=False,
    ).restore_snapshot(SnapshotRecord(path=str(snapshot), created_at="20240101"))
    script = remote.execute_command.call_args[0][0]
    return subprocess.run([_SH, "-c", script], capture_output=True, text=True, timeout=30)


@needs_sh
def test_restore_really_replaces_the_deployment(tmp_path: Path) -> None:
    target = tmp_path / "site"
    target.mkdir()
    (target / "index.html").write_text("BROKEN", encoding="utf-8")
    snapshot = tmp_path / "snap"
    snapshot.mkdir()
    (snapshot / "index.html").write_text("GOOD", encoding="utf-8")

    proc = _run(tmp_path, target=target, snapshot=snapshot)

    assert proc.returncode == 0, proc.stderr
    assert (target / "index.html").read_text(encoding="utf-8") == "GOOD"
    assert not list(tmp_path.glob("site.navig-rollback*")), "staging must be cleaned up"


@needs_sh
def test_a_preexisting_staging_dir_is_not_destroyed(tmp_path: Path) -> None:
    """A leftover from an interrupted rollback may hold the only intact live tree."""
    target = tmp_path / "site"
    target.mkdir()
    (target / "index.html").write_text("BROKEN", encoding="utf-8")
    snapshot = tmp_path / "snap"
    snapshot.mkdir()
    (snapshot / "index.html").write_text("GOOD", encoding="utf-8")
    leftover = tmp_path / "site.navig-rollback-tmp"
    leftover.mkdir()
    (leftover / "index.html").write_text("RECOVERY COPY", encoding="utf-8")

    proc = _run(tmp_path, target=target, snapshot=snapshot)

    assert proc.returncode == 0, proc.stderr
    assert (target / "index.html").read_text(encoding="utf-8") == "GOOD"
    assert (leftover / "index.html").read_text(encoding="utf-8") == "RECOVERY COPY"


@needs_sh
def test_the_snapshot_survives_so_rollback_can_be_run_again(tmp_path: Path) -> None:
    """The old `mv` left nothing behind; the second rollback then deleted the site."""
    target = tmp_path / "site"
    target.mkdir()
    (target / "index.html").write_text("BROKEN", encoding="utf-8")
    snapshot = tmp_path / "snap"
    snapshot.mkdir()
    (snapshot / "index.html").write_text("GOOD", encoding="utf-8")

    assert _run(tmp_path, target=target, snapshot=snapshot).returncode == 0
    assert snapshot.exists(), "snapshot must survive a restore"

    # second rollback: still works, still leaves the site in place
    assert _run(tmp_path, target=target, snapshot=snapshot).returncode == 0
    assert (target / "index.html").read_text(encoding="utf-8") == "GOOD"


@needs_sh
def test_a_missing_snapshot_leaves_the_deployment_intact(tmp_path: Path) -> None:
    """The catastrophic case: the old command deleted the site, then failed."""
    target = tmp_path / "site"
    target.mkdir()
    (target / "index.html").write_text("LIVE SITE", encoding="utf-8")

    proc = _run(tmp_path, target=target, snapshot=tmp_path / "gone")

    assert proc.returncode == RollbackManager._EXIT_SNAPSHOT_MISSING
    assert (target / "index.html").read_text(encoding="utf-8") == "LIVE SITE"


@needs_sh
def test_the_old_command_would_have_destroyed_the_site(tmp_path: Path) -> None:
    """Demonstrate the regression this replaces, so the risk is not theoretical."""
    target = tmp_path / "site"
    target.mkdir()
    (target / "index.html").write_text("LIVE SITE", encoding="utf-8")
    missing = tmp_path / "gone"

    old = f"rm -rf '{target}' && mv '{missing}' '{target}'"
    proc = subprocess.run([_SH, "-c", old], capture_output=True, text=True, timeout=30)

    assert proc.returncode != 0        # the restore "failed"…
    assert not target.exists()         # …and took the deployment with it


@needs_sh
def test_the_snapshot_round_trips_permissions_and_timestamps(tmp_path: Path) -> None:
    """`cp -r` resets every mtime; a backup that does not round-trip is not a backup."""
    target = tmp_path / "site"
    target.mkdir()
    script = target / "run.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    subprocess.run([_SH, "-c", f"chmod 755 '{script}'; touch -t 202001010000 '{script}'"], check=True)
    before = script.stat()

    remote = MagicMock()
    remote.execute_command.return_value = _result(0)
    mgr = RollbackManager(
        backup_cfg=BackupConfig(enabled=True, remote_path=str(tmp_path / "backups"), keep_last=5),
        deploy_target=str(target),
        app_name="myapp",
        server_config={},
        remote_ops=remote,
        cache_dir=tmp_path,
        dry_run=False,
    )
    record = mgr.create_snapshot()
    # run the generated cp for real (the second call is the copy, the first is mkdir)
    for call in remote.execute_command.call_args_list:
        subprocess.run([_SH, "-c", call[0][0]], capture_output=True, timeout=30)

    copied = Path(record.path) / "run.sh"
    assert copied.exists(), "snapshot did not contain the file"
    assert int(copied.stat().st_mtime) == int(before.st_mtime), "timestamps must survive"
    assert copied.stat().st_mode == before.st_mode


@needs_sh
def test_restore_onto_a_host_with_no_current_deployment(tmp_path: Path) -> None:
    """First deploy failed outright: there is no target to set aside."""
    target = tmp_path / "site"
    snapshot = tmp_path / "snap"
    snapshot.mkdir()
    (snapshot / "index.html").write_text("GOOD", encoding="utf-8")

    proc = _run(tmp_path, target=target, snapshot=snapshot)

    assert proc.returncode == 0, proc.stderr
    assert (target / "index.html").read_text(encoding="utf-8") == "GOOD"


# ── which snapshots are kept, and which one is remembered ───────────────────────


@needs_posix_shell
def test_pruning_keeps_the_newest_snapshots_whatever_their_folder_time(tmp_path: Path) -> None:
    """`cp -a` gives a snapshot the time of the folder it copied, so `ls -t` deleted the
    snapshot this very deploy had just taken."""
    base = tmp_path / "backups" / "myapp"
    names = ["20260101_000000", "20260102_000000", "20260103_000000", "20260104_000000"]
    for age, name in enumerate(names):  # the newest snapshot copies the longest-untouched site
        (base / name).mkdir(parents=True)
        stamp = 1_700_000_000 - age * 86_400
        os.utime(base / name, (stamp, stamp))
    (base / "notes").mkdir()  # not a snapshot: never ours to delete

    remote = MagicMock()
    remote.execute_command.side_effect = lambda script, _server, timeout=None: subprocess.run(
        [_SH, "-c", script], capture_output=True, text=True, encoding="utf-8"
    )
    RollbackManager(
        backup_cfg=BackupConfig(
            enabled=True, remote_path=(tmp_path / "backups").as_posix(), keep_last=2
        ),
        deploy_target="/srv/app", app_name="myapp", server_config={"host": "h"},
        remote_ops=remote, cache_dir=tmp_path,
    ).prune_old_snapshots()

    assert sorted(p.name for p in base.iterdir()) == [*names[2:], "notes"]


def _at(tmp_path: Path, host: str, target: str = "/srv/app") -> RollbackManager:
    return RollbackManager(
        backup_cfg=BackupConfig(enabled=True), deploy_target=target, app_name="myapp",
        server_config={"host": host}, remote_ops=MagicMock(), cache_dir=tmp_path,
    )


def test_each_host_and_folder_remembers_its_own_snapshot(tmp_path: Path) -> None:
    """A staging deploy used to replace the record production's rollback needs."""
    production = SnapshotRecord(path="/b/prod", created_at="1")
    _at(tmp_path, "prod").save_state(production)
    _at(tmp_path, "staging").save_state(SnapshotRecord(path="/b/staging", created_at="2"))
    _at(tmp_path, "prod", "/srv/other").save_state(SnapshotRecord(path="/b/other", created_at="3"))

    assert _at(tmp_path, "prod").load_state() == production
    assert _at(tmp_path, "prod", "/srv/app/").load_state() == production  # same folder
    assert _at(tmp_path, "elsewhere").load_state() is None


def test_a_record_written_by_an_earlier_version_is_still_found(tmp_path: Path) -> None:
    (tmp_path / "last_deploy_myapp.json").write_text(
        '{"path": "/b/old", "created_at": "0"}', encoding="utf-8"
    )
    manager = _at(tmp_path, "prod")
    assert manager.load_state().path == "/b/old"
    manager.save_state(SnapshotRecord(path="/b/new", created_at="1"))
    assert _at(tmp_path, "prod").load_state().path == "/b/new"
