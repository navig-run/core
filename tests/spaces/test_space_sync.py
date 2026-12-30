"""``navig space sync``: nothing is lost, and a concurrent write is never overwritten.

The host end runs for real as a separate Python process fed over stdin, exactly as over SSH.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import sys
import tarfile
from pathlib import Path

import pytest

from navig.spaces import sync as engine
from navig.spaces import sync_agent as agent


def _host_end(root: Path) -> engine.HostEnd:
    code = shlex.split(engine.BOOTSTRAP)[2]
    return engine.HostEnd([sys.executable, "-c", code], str(root), program=Path(agent.__file__).read_bytes(), timeout=60)


@pytest.fixture
def pair(tmp_path: Path):
    local, host = tmp_path / "local", tmp_path / "host"
    local.mkdir()
    host.mkdir()
    end = _host_end(host)
    state = tmp_path / "state" / "base.json"

    def run(**kw):
        return engine.sync(local, end, state, **kw)

    return local, host, run, state


def _put(root: Path, rel: str, text: str, mtime: float | None = None) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def _kept(root: Path, rel: str) -> list[str]:
    return [p.read_text(encoding="utf-8") for p in (root / ".backup" / "sync").glob(f"*/{rel}")]


def test_first_run_copies_both_ways_and_second_run_is_idle(pair):
    local, host, run, _ = pair
    _put(local, "ops/food.md", "a")
    _put(host, "journal/день.md", "б")
    assert run().clean
    assert (host / "ops/food.md").read_text() == "a"
    assert (local / "journal/день.md").read_text(encoding="utf-8") == "б"
    assert run().plan.changes == 0


def test_first_run_leaves_differing_files_alone_until_told(pair):
    local, host, run, _ = pair
    _put(local, "a.md", "mine", 2_000)
    _put(host, "a.md", "theirs", 1_000)
    result = run()
    assert result.plan.unresolved == ["a.md"] and not result.clean
    assert (local / "a.md").read_text() == "mine" and (host / "a.md").read_text() == "theirs"
    assert run(prefer="newest").clean
    assert (host / "a.md").read_text() == "mine"
    assert _kept(host, "a.md") == ["theirs"]


def test_edits_travel_and_a_conflict_keeps_the_losing_version(pair):
    local, host, run, _ = pair
    for name in ("l.md", "h.md", "both.md"):
        _put(local, name, "0")
    run()
    _put(local, "l.md", "1")
    _put(host, "h.md", "2")
    _put(local, "both.md", "mine")
    _put(host, "both.md", "theirs")
    result = run()
    assert result.plan.conflicts == ["both.md"]
    assert (host / "l.md").read_text() == "1" and (local / "h.md").read_text() == "2"
    assert (local / "both.md").read_text() == "theirs"
    assert _kept(local, "both.md") == ["mine"]


def test_a_deletion_is_kept_aside_and_an_edit_beats_a_deletion(pair):
    local, host, run, _ = pair
    _put(local, "keep.md", "k")
    _put(local, "old.md", "bye")
    _put(local, "edited.md", "0")
    run()
    (local / "old.md").unlink()
    (local / "edited.md").unlink()
    _put(host, "edited.md", "1")
    run()
    assert not (host / "old.md").exists() and _kept(host, "old.md") == ["bye"]
    assert (local / "edited.md").read_text() == "1"
    assert run().plan.changes == 0


def test_a_wiped_side_is_not_obeyed(pair):
    local, host, run, _ = pair
    for i in range(30):
        _put(local, f"n/{i}.md", str(i))
    run()
    for path in (local / "n").iterdir():
        path.unlink()
    with pytest.raises(engine.SyncError, match="nothing was changed"):
        run()
    assert len(list((host / "n").iterdir())) == 30


def test_an_emptied_small_space_is_not_obeyed(pair):
    local, host, run, _ = pair
    _put(local, "a.md", "1")
    run()
    (host / "a.md").unlink()
    with pytest.raises(engine.SyncError, match="nothing was changed"):
        run()
    assert (local / "a.md").exists()
    run(allow_deletes=True)
    assert _kept(local, "a.md") == ["1"]


@pytest.mark.parametrize("moved", ["host", "local"])
def test_another_folder_is_a_first_run_not_a_deletion(pair, tmp_path, moved):
    local, host, run, state = pair
    for name in ("a.md", "b.md"):
        _put(local, name, name)
    run()
    other = tmp_path / "other"
    _put(other, "b.md", "b.md")  # not empty, so only the record can tell
    here, there = (local, other) if moved == "host" else (other, host)
    result = engine.sync(here, _host_end(there), state)
    assert result.plan.retire_local == result.plan.retire_host == []
    assert (here / "a.md").exists() and (there / "a.md").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
@pytest.mark.parametrize(("sent", "want"), [(0o755, 0o755), (0o600, 0o600), (0o666, 0o644), (0o4777, 0o755)])
def test_a_new_file_gets_its_permissions_within_the_umask(tmp_path, sent, want):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("run.sh")
        info.size, info.mode = 1, sent
        tar.addfile(info, io.BytesIO(b"x"))
    buf.seek(0)
    before = os.umask(0o022)
    try:
        agent.put(tmp_path.resolve(), {"run.sh": {"expect": None}}, buf, "s")
    finally:
        os.umask(before)
    assert (tmp_path / "run.sh").stat().st_mode & 0o7777 == want


def test_trackers_merge_rows_from_both_sides(pair):
    local, host, run, _ = pair
    head = "date,weight_kg,notes\n"
    _put(local, "metrics.csv", head + "2026-01-01,90,\n")
    run()
    _put(local, "metrics.csv", head + "2026-01-01,90,typed here\n2026-01-02,89,\n")
    _put(host, "metrics.csv", "date,weight_kg,notes,hrv\n2026-01-01,91,,50\n2026-01-03,88,,\n")
    assert run().clean
    want = "date,weight_kg,notes,hrv\n2026-01-01,91,typed here,50\n2026-01-02,89,,\n2026-01-03,88,,\n"
    assert (local / "metrics.csv").read_text() == (host / "metrics.csv").read_text() == want
    assert run().plan.changes == 0


@pytest.mark.parametrize("bad", ["", "nonsense\n1\n", "date,weight_kg\n2026-01-01,1,2,3\n"])
def test_a_damaged_tracker_stops_the_merge(bad):
    good = b"date,weight_kg\n2026-01-01,90\n"
    with pytest.raises(engine.SyncError):
        engine.merge_rows("metrics.csv", good, bad.encode())
    with pytest.raises(engine.SyncError):
        engine.merge_rows("metrics.csv", bad.encode(), good)


def test_a_write_after_the_scan_is_refused_not_overwritten(tmp_path):
    root = tmp_path.resolve()
    _put(root, "metrics.csv", "tapped on Telegram")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("metrics.csv")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"old"))
    buf.seek(0)
    reply = agent.put(root, {"metrics.csv": {"expect": "0" * 64}}, buf, "s")
    assert reply == {"written": [], "refused": ["metrics.csv"]}
    assert (root / "metrics.csv").read_text() == "tapped on Telegram"
    assert [p.name for p in root.iterdir()] == ["metrics.csv"]  # no temp file left


def test_a_refused_change_is_retried_on_the_next_run(pair, monkeypatch):
    local, host, run, _ = pair
    _put(local, "a.md", "0")
    run()
    _put(local, "a.md", "1")
    real = engine.HostEnd.call
    monkeypatch.setattr(
        engine.HostEnd, "call",
        lambda s, r, p=None: {"written": [], "refused": list(r["entries"])} if r["op"] == "put" else real(s, r, p),
    )
    assert run().refused == ["a.md"]
    monkeypatch.undo()
    assert run().clean and (host / "a.md").read_text() == "1"


def test_machine_local_files_never_travel(pair):
    local, host, run, _ = pair
    for rel in (".git/config", ".local/credentials/k.txt", ".navig/state/x.json", "contacts.db", "contacts.db-wal", "events.jsonl"):
        _put(local, rel, "x")
    _put(local, ".navig/plans/CURRENT_PHASE.md", "p")
    run()
    assert [p.relative_to(host).as_posix() for p in host.rglob("*") if p.is_file()] == [".navig/plans/CURRENT_PHASE.md"]


@pytest.mark.parametrize("rel", ["../x", "a/../../x", "/etc/x", "C:/x", "a\\b", "", "a//b"])
def test_paths_that_leave_the_space_are_refused(tmp_path, rel):
    with pytest.raises(ValueError):
        agent.target(tmp_path.resolve(), rel)


def test_unreadable_is_not_deleted():
    base = {"a.md": "1", "dir/b.md": "2"}
    here = {"files": {"a.md": ["1", 0], "dir/b.md": ["2", 0]}, "skipped": []}
    plan = engine.build_plan(base, here, {"files": {}, "skipped": ["a.md", "dir"]})
    assert plan.changes == 0 and plan.skipped == ["a.md", "dir/b.md"]


def test_names_windows_cannot_hold_are_skipped():
    host = {"files": {n: ["1", 0] for n in ("a:b.md", "con.md", "X.md", "x.md", "ok.md")}, "skipped": []}
    assert engine.build_plan({}, {"files": {}, "skipped": []}, host).pull == ["ok.md"]


def test_an_unreadable_record_or_dead_host_changes_nothing(pair):
    local, host, run, state = pair
    _put(local, "a.md", "1")
    state.parent.mkdir()
    state.write_text("{broken")
    with pytest.raises(engine.SyncError, match="unreadable"):
        run()
    state.unlink()
    host.rmdir()
    with pytest.raises(engine.SyncError, match="no such space folder"):
        run()
    assert not state.exists()


@pytest.mark.parametrize("bad", ["-oProxyCommand=x", "a b", ""])
def test_ssh_destination_cannot_be_an_option(bad):
    with pytest.raises(engine.SyncError):
        engine.HostEnd.over_ssh(bad, "~/x")


def test_cli_remembers_the_host_and_reports_json(pair, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands.space import space_app

    local, host, _, _ = pair
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    (local / ".navig").mkdir()
    (local / ".navig" / "space.json").write_text('{"id": "body", "name": "Body", "version": "1.0.0"}')
    _put(local, "a.md", "1")
    asked = []

    def _end(destination, root):
        asked.append(destination)
        return _host_end(host)

    monkeypatch.setattr(engine.HostEnd, "over_ssh", _end)
    first = CliRunner().invoke(space_app, ["sync", str(local), "--host", "brain", "--json"])
    assert first.exit_code == 0, first.output
    assert "a.md" in json.loads(first.stdout)["sent"]
    second = CliRunner().invoke(space_app, ["sync", str(local), "--json"])
    assert second.exit_code == 0 and json.loads(second.stdout)["sent"] == []
    assert asked == ["brain", "brain"]


def test_an_edit_made_right_after_a_merge_is_not_lost(pair, monkeypatch):
    local, host, run, _ = pair
    head = "date,weight_kg\n"
    _put(local, "metrics.csv", head + "2026-01-01,90\n")
    run()
    _put(local, "metrics.csv", head + "2026-01-01,90\n2026-01-02,89\n")
    _put(host, "metrics.csv", head + "2026-01-01,90\n2026-01-03,88\n")
    real = agent.put

    def put_then_edit(root, *args, **kwargs):
        reply = real(root, *args, **kwargs)
        if Path(root) == local.resolve() and "metrics.csv" in reply["written"]:
            with open(local / "metrics.csv", "a", encoding="utf-8", newline="") as fh:
                fh.write("2026-01-04,87\n")
        return reply

    monkeypatch.setattr(agent, "put", put_then_edit)
    run()
    monkeypatch.setattr(agent, "put", real)
    assert "2026-01-04,87" in (local / "metrics.csv").read_text()
    run()
    assert (local / "metrics.csv").read_text() == (host / "metrics.csv").read_text()
    assert "2026-01-04,87" in (host / "metrics.csv").read_text()


def test_rows_that_share_a_key_are_all_kept():
    head = "date,weight_kg,notes\n"
    local = head + "2026-01-01,90,morning\n2026-01-01,91,evening\n2026-01-02,89,\n"
    host = head + "2026-01-01,90,morning\n2026-01-01,92,night\n2026-01-02,,late\n"
    merged = engine.merge_rows("metrics.csv", local.encode(), host.encode())
    assert merged.decode().splitlines() == [
        "date,weight_kg,notes", "2026-01-01,90,morning", "2026-01-01,92,night", "2026-01-01,91,evening",
        "2026-01-02,89,late",
    ]
    assert engine.merge_rows("metrics.csv", merged, merged) == merged


def test_a_folder_that_became_a_link_is_not_a_deleted_folder(pair, tmp_path):
    local, host, run, _ = pair
    _put(local, "photos/a.txt", "a")
    _put(local, "keep.md", "k")
    run()
    (local / "photos").rename(tmp_path / "moved")
    try:
        (local / "photos").symlink_to(tmp_path / "moved", target_is_directory=True)
    except OSError:
        import _winapi

        _winapi.CreateJunction(str(tmp_path / "moved"), str(local / "photos"))
    assert run().plan.skipped == ["photos/a.txt"]
    assert (host / "photos/a.txt").read_text() == "a"
    assert run().plan.retire_host == []


def test_a_file_that_became_a_link_is_not_a_deleted_file(pair, tmp_path):
    local, host, run, _ = pair
    path = _put(local, "a.md", "a")
    _put(local, "keep.md", "k")
    run()
    path.rename(tmp_path / "a.md")
    try:
        path.symlink_to(tmp_path / "a.md")
    except OSError:
        pytest.skip("this account cannot create symlinks")
    run()
    assert (host / "a.md").read_text() == "a"


def test_a_folder_replaced_by_a_file_and_back_settles(pair):
    local, host, run, _ = pair
    _put(local, "a/deep/b.md", "b")
    _put(local, "keep.md", "k")
    run()
    (host / "a/deep/b.md").unlink()
    (host / "a/deep").rmdir()
    (host / "a").rmdir()
    _put(host, "a", "now a file")
    run()
    assert run().clean
    assert (local / "a").read_text() == "now a file"
    assert _kept(local, "a/deep/b.md") == ["b"]
    (host / "a").unlink()
    _put(host, "a/c.md", "c")
    run()
    assert run().clean
    assert (local / "a/c.md").read_text() == "c"
    assert run().plan.changes == 0
