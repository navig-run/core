"""Tests for orphaned-worktree detection + ``navig repo prune``.

An orphan is a physical dir under ``.dev/worktrees/`` that git no longer tracks
— what ``git worktree remove`` leaves behind on Windows when a live handle blocks
the delete. It is invisible to ``git worktree list`` (and so to the rest of
``stale``); ``prune`` cleans it. Throwaway git repos under tmp_path only.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig.commands.repo import (
    _orphan_kind,
    collect_stale,
    orphan_worktree_dirs,
    repo_app,
)

runner = CliRunner()


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git("init", "-b", "main", cwd=root)
    _git("config", "user.email", "test@navig.local", cwd=root)
    _git("config", "user.name", "navig-test", cwd=root)
    (root / "f.txt").write_text("x\n", encoding="utf-8")
    _git("add", "f.txt", cwd=root)
    _git("commit", "-m", "base", cwd=root)
    return root


def _registered_worktree(root: Path, slug: str, branch: str) -> Path:
    wt = root / ".dev" / "worktrees" / slug
    _git("worktree", "add", str(wt), "-b", branch, cwd=root)
    return wt


def _orphan_dir(root: Path, name: str, *, checkout: bool = False) -> Path:
    """A physical dir under .dev/worktrees that git does NOT track."""
    d = root / ".dev" / "worktrees" / name
    d.mkdir(parents=True)
    (d / "note.txt").write_text("leftover\n", encoding="utf-8")
    if checkout:
        (d / ".git").write_text("gitdir: /dangling\n", encoding="utf-8")
    return d


# ── detection ────────────────────────────────────────────────────────────────


def test_no_orphans_when_worktrees_home_absent(repo: Path) -> None:
    assert orphan_worktree_dirs(repo) == []


def test_orphan_detected_and_registered_excluded(repo: Path) -> None:
    _registered_worktree(repo, "live", "feat/live")
    _orphan_dir(repo, "dead-shell")
    _orphan_dir(repo, "dead-checkout", checkout=True)

    orphans = orphan_worktree_dirs(repo)
    assert {o["name"] for o in orphans} == {"dead-checkout", "dead-shell"}  # 'live' excluded
    by_name = {o["name"]: o for o in orphans}
    assert by_name["dead-checkout"]["checkout"] is True
    assert by_name["dead-shell"]["checkout"] is False


def test_collect_stale_includes_orphan_dirs(repo: Path) -> None:
    _orphan_dir(repo, "leftover")
    data = collect_stale(repo)
    assert [o["name"] for o in data["orphan_dirs"]] == ["leftover"]


def test_entries_and_kind_are_honest_about_content(repo: Path) -> None:
    """A stripped-.git leftover that still holds a heavy tree must NOT read as empty."""
    _orphan_dir(repo, "shell")  # 1 entry (note.txt)
    (repo / ".dev" / "worktrees" / "empty").mkdir(parents=True)  # 0 entries
    heavy = repo / ".dev" / "worktrees" / "heavy"  # looks like a real checkout
    for sub in ("core", "apps", "plugins", "docs"):
        (heavy / sub).mkdir(parents=True)

    by_name = {o["name"]: o for o in orphan_worktree_dirs(repo)}
    assert by_name["empty"]["entries"] == 0
    assert _orphan_kind(by_name["empty"]) == "[dim]empty[/dim]"
    assert by_name["shell"]["entries"] == 1
    assert _orphan_kind(by_name["shell"]) == "[dim]leftover[/dim]"
    assert by_name["heavy"]["entries"] >= 4
    assert "checkout" in _orphan_kind(by_name["heavy"])  # honest: heavy dir flagged, not "empty"


# ── prune ────────────────────────────────────────────────────────────────────


def test_prune_dry_run_lists_without_deleting(repo: Path) -> None:
    d = _orphan_dir(repo, "junk")
    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["dry_run"] is True
    assert [o["name"] for o in data["orphans"]] == ["junk"]
    assert data["removed"] == []
    assert d.exists()  # untouched by a dry run


def test_prune_yes_deletes_orphans(repo: Path) -> None:
    d1 = _orphan_dir(repo, "junk1")
    d2 = _orphan_dir(repo, "junk2", checkout=True)
    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--yes", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert set(data["removed"]) == {"junk1", "junk2"}
    assert data["skipped"] == []
    assert not d1.exists() and not d2.exists()


def test_prune_never_touches_a_registered_worktree(repo: Path) -> None:
    live = _registered_worktree(repo, "live", "feat/live")
    _orphan_dir(repo, "junk")
    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--yes", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["removed"] == ["junk"]
    assert live.exists()  # registered worktree survives the prune
    out = subprocess.run(
        ["git", "worktree", "list"], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout
    assert "live" in out  # still a tracked worktree


def _link_dir(link: Path, target: Path) -> None:
    """A directory link: a symlink where allowed, else (Windows) a junction."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        pass
    try:
        import _winapi  # noqa: PLC0415 — Windows only
    except ImportError:
        pytest.skip("cannot create a directory link here")
    _winapi.CreateJunction(str(target), str(link))


def test_prune_refuses_a_linked_worktrees_home(repo: Path, tmp_path: Path) -> None:
    """Review #515: a .dev/worktrees linked to another directory made that target the
    approved parent, so `prune --yes` deleted data outside the repository."""
    outside = tmp_path / "outside"
    victim = outside / "precious"
    victim.mkdir(parents=True)
    (victim / "data.txt").write_text("keep\n", encoding="utf-8")
    (repo / ".dev").mkdir()
    _link_dir(repo / ".dev" / "worktrees", outside)

    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--yes"])
    assert result.exit_code == 1, result.output
    assert (victim / "data.txt").read_text(encoding="utf-8") == "keep\n"


def test_prune_reports_clean_when_nothing_orphaned(repo: Path) -> None:
    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["orphans"] == [] and data["removed"] == []


# ── safety: never delete a live worktree without --force ──────────────────────


def _live_worktree_orphan(root: Path, name: str, *, dirty: bool = True) -> Path:
    """A .dev/worktrees dir that is its OWN live git repo (uncommitted work at risk)."""
    d = root / ".dev" / "worktrees" / name
    d.mkdir(parents=True)
    _git("init", "-b", "wtbranch", cwd=d)
    _git("config", "user.email", "test@navig.local", cwd=d)
    _git("config", "user.name", "navig-test", cwd=d)
    (d / "base.txt").write_text("base\n", encoding="utf-8")
    _git("add", "base.txt", cwd=d)
    _git("commit", "-m", "base", cwd=d)  # born branch
    if dirty:
        (d / "work.txt").write_text("uncommitted work\n", encoding="utf-8")  # untracked -> dirty
    return d


def test_prune_skips_live_worktree_without_force(repo: Path) -> None:
    live = _live_worktree_orphan(repo, "live-wt")
    _orphan_dir(repo, "dead")  # a plain dead leftover
    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--yes", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["removed"] == ["dead"]  # dead leftover deleted...
    assert any(  # ...but the live worktree is preserved with a clear reason
        s["name"] == "live-wt" and "live worktree" in s["reason"] for s in data["skipped"]
    )
    assert live.is_dir()  # its uncommitted work is untouched


def test_prune_dry_run_leaves_git_worktree_metadata_alone(repo: Path) -> None:
    """The dry run prints "nothing deleted"; it must not run the mutating
    `git worktree prune` that unregisters stale worktrees."""
    import shutil

    gone = _registered_worktree(repo, "gone", "feat/gone")
    shutil.rmtree(gone)  # its admin record is now prunable
    admin = repo / ".git" / "worktrees" / "gone"
    assert admin.is_dir()

    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--json"])
    assert result.exit_code == 0, result.output
    assert admin.is_dir(), "a dry run pruned git's worktree metadata"

    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert not admin.exists()


def test_prune_skips_a_bare_repo_without_force(repo: Path) -> None:
    """`rev-parse --show-toplevel` fails in a bare repo (no work tree), which used to read
    as a plain leftover — and a bare repo's refs and objects can be the only copy of
    committed work. It must be kept unless --force."""
    bare = repo / ".dev" / "worktrees" / "archive"
    bare.parent.mkdir(parents=True, exist_ok=True)
    _git("init", "--bare", "-b", "main", str(bare), cwd=repo)
    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--yes", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["removed"] == []
    assert any(s["name"] == "archive" and "bare repo" in s["reason"] for s in data["skipped"])
    assert (bare / "HEAD").is_file()


def test_prune_force_deletes_live_worktree(repo: Path) -> None:
    live = _live_worktree_orphan(repo, "live-wt")
    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--yes", "--force", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["removed"] == ["live-wt"]
    assert not live.exists()


def test_prune_dry_run_marks_live_vs_dead(repo: Path) -> None:
    _live_worktree_orphan(repo, "live-wt")
    _orphan_dir(repo, "dead")
    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    by_name = {o["name"]: o for o in data["orphans"]}
    assert by_name["live-wt"]["live"] is not None  # flagged as a live worktree
    assert by_name["live-wt"]["live"]["branch"] == "wtbranch"
    assert by_name["live-wt"]["live"]["dirty"] is True
    assert by_name["dead"]["live"] is None  # dead leftover — safe
    assert data["removed"] == []  # dry run deletes nothing


# ── _rmtree_force retries transient (Windows scanner) locks ───────────────────


def test_rmtree_force_retries_then_succeeds(tmp_path: Path, monkeypatch) -> None:
    import shutil as _shutil

    from navig.commands.repo import _rmtree_force

    d = tmp_path / "x"
    d.mkdir()
    real = _shutil.rmtree
    calls = {"n": 0}

    def flaky(path, **kw):
        calls["n"] += 1
        if calls["n"] < 3:
            raise OSError("in use")  # transient lock on the first two tries
        real(path, **kw)

    monkeypatch.setattr(_shutil, "rmtree", flaky)
    assert _rmtree_force(d, attempts=3, base_delay=0) is None
    assert calls["n"] == 3 and not d.exists()


def test_rmtree_force_budget_outlasts_a_scanner_handle() -> None:
    """The default budget must cover the ~10 s a Windows scanner holds a fresh
    checkout: `repo remove` reported a leftover after 1.5 s, and `repo prune`
    deleted the same dir ~10 s later, twice in one day. Pin the shape, not the
    exact numbers: capped exponential, one sleep fewer than the tries, and a
    total wait of at least ten seconds."""
    from navig.commands.repo import _RMTREE_ATTEMPTS, _rmtree_backoff

    sleeps = _rmtree_backoff()
    assert len(sleeps) == _RMTREE_ATTEMPTS - 1
    assert sleeps == sorted(sleeps)  # never shrinks
    assert max(sleeps) <= 5.0  # capped — a stuck tree is reported, not waited on forever
    assert sum(sleeps) >= 10.0
    assert _rmtree_backoff(attempts=1) == []  # a single try sleeps nowhere


def test_rmtree_force_gives_up_after_attempts(tmp_path: Path, monkeypatch) -> None:
    import shutil as _shutil

    from navig.commands.repo import _rmtree_force

    d = tmp_path / "y"
    d.mkdir()

    def always_fail(path, **kw):
        raise OSError("locked")

    monkeypatch.setattr(_shutil, "rmtree", always_fail)
    err = _rmtree_force(d, attempts=2, base_delay=0)
    assert err and "locked" in err
    assert d.exists()  # left in place for a later retry


# ── navig repo remove: reliable single-worktree cleanup ───────────────────────


def test_remove_deletes_registered_worktree(repo: Path) -> None:
    wt = _registered_worktree(repo, "gone", "feat/gone")
    assert wt.is_dir()
    result = runner.invoke(repo_app, ["remove", "gone", "--repo", str(repo), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["removed"] is True
    assert not wt.exists()
    out = subprocess.run(
        ["git", "worktree", "list"], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout
    assert "gone" not in out  # unregistered too


def test_remove_rejects_non_worktree(repo: Path) -> None:
    result = runner.invoke(repo_app, ["remove", "nope", "--repo", str(repo)])
    assert result.exit_code == 1
    assert "not a registered worktree" in result.output.lower()


def test_remove_refuses_dirty_without_force(repo: Path) -> None:
    wt = _registered_worktree(repo, "dirty", "feat/dirty")
    (wt / "f.txt").write_text("modified\n", encoding="utf-8")  # tracked change -> dirty
    result = runner.invoke(repo_app, ["remove", "dirty", "--repo", str(repo)])
    assert result.exit_code == 1
    assert wt.is_dir()  # uncommitted work preserved
    forced = runner.invoke(repo_app, ["remove", "dirty", "--repo", str(repo), "--force", "--json"])
    assert forced.exit_code == 0, forced.output
    assert not wt.exists()


def test_remove_refuses_a_slug_that_escapes_the_worktrees_home(repo: Path, tmp_path: Path) -> None:
    """Review #518: an absolute slug made Path drop .dev/worktrees, so a registered
    SIBLING worktree was removed — with --force, its uncommitted work too."""
    sibling = tmp_path / "sibling"
    _git("worktree", "add", str(sibling), "-b", "feat/sibling", cwd=repo)
    (sibling / "f.txt").write_text("modified\n", encoding="utf-8")
    for slug in (str(sibling), "../../../sibling", "a/b"):
        result = runner.invoke(repo_app, ["remove", slug, "--repo", str(repo), "--force"])
        assert result.exit_code == 1, f"{slug}: {result.output}"
        assert "invalid worktree slug" in result.output.lower(), result.output
    assert (sibling / "f.txt").read_text(encoding="utf-8") == "modified\n"


@pytest.mark.parametrize("code", [124, 125])
@pytest.mark.parametrize("asked", ["worktree list", "status --porcelain", "ls-files --stage"])
def test_remove_keeps_a_worktree_it_could_not_check(
    repo: Path, monkeypatch, asked: str, code: int
) -> None:
    """Reviews #700 / #1091: a listing that timed out (124) or failed to start (125) came
    back as [] — read as "unregistered" — and the uncommitted work was deleted. Every
    question the removal asks git must refuse when it gets no answer."""
    from navig.commands import repo as repo_mod

    wt = _registered_worktree(repo, "dirty", "feat/dirty")
    (wt / "f.txt").write_text("modified\n", encoding="utf-8")
    real_git = repo_mod._git

    def flaky(args, cwd, timeout=None):
        if " ".join(args[:2]) == asked:
            return subprocess.CompletedProcess(args, code, stdout="", stderr="no answer")
        return real_git(args, cwd, timeout=timeout)

    monkeypatch.setattr(repo_mod, "_git", flaky)
    result = runner.invoke(repo_app, ["remove", "dirty", "--repo", str(repo)])
    assert result.exit_code == 1, result.output
    assert "could not verify" in result.output.lower()
    assert (wt / "f.txt").read_text(encoding="utf-8") == "modified\n"  # work preserved
    assert (wt / ".git").is_file()


def _registered(repo: Path) -> str:
    return subprocess.run(
        ["git", "worktree", "list"], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout


@pytest.mark.parametrize("pruned_since", [False, True], ids=["still-listed", "already-pruned"])
def test_an_interrupted_remove_is_finished_by_running_it_again(
    repo: Path, monkeypatch, pruned_since: bool
) -> None:
    """2026-12-28: `repo remove` was killed halfway nine times. The .git marker was gone, most
    files were still there, and the second run was refused, so the folder stayed for good."""
    from navig.commands import repo as repo_mod

    wt = _registered_worktree(repo, "half", "feat/half")
    (wt / "deep").mkdir()
    (wt / "deep" / "f.txt").write_text("x\n", encoding="utf-8")
    _git("add", "deep/f.txt", cwd=wt)
    _git("commit", "-m", "deep", cwd=wt)

    def killed(path, *_a, **_k):
        (Path(path) / "f.txt").unlink()  # got one file in, then the process died
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(repo_mod, "_rmtree_force", killed)
        assert runner.invoke(repo_app, ["remove", "half", "--repo", str(repo)]).exit_code != 0
    assert (wt / "deep" / "f.txt").exists() and not (wt / ".git").exists()
    if pruned_since:  # another session's cleanup dropped git's record in between
        _git("worktree", "prune", cwd=repo)
        assert "half" not in _registered(repo)

    result = runner.invoke(repo_app, ["remove", "half", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert not wt.exists()
    assert "half" not in _registered(repo)
    _git("branch", "-D", "feat/half", cwd=repo)  # nothing holds the branch any more


def test_remove_refuses_an_unregistered_folder_that_is_its_own_repository(repo: Path) -> None:
    """Finishing an interrupted removal must not become a way to delete a clone."""
    own = repo / ".dev" / "worktrees" / "clone"
    own.mkdir(parents=True)
    _git("init", cwd=own)
    result = runner.invoke(repo_app, ["remove", "clone", "--repo", str(repo), "--force"])
    assert result.exit_code == 1
    assert "not a registered worktree" in result.output.lower()
    assert (own / ".git").is_dir()


def test_remove_refuses_submodules_without_force(repo: Path) -> None:
    """git refuses these too: work inside a submodule is invisible to the outer status."""
    wt = _registered_worktree(repo, "subs", "feat/subs")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True, text=True, check=True
    ).stdout.strip()
    _git("update-index", "--add", "--cacheinfo", f"160000,{sha},sub", cwd=wt)
    _git("commit", "-m", "submodule", cwd=wt)
    (wt / "sub").mkdir()
    result = runner.invoke(repo_app, ["remove", "subs", "--repo", str(repo)])
    assert result.exit_code == 1 and "submodules" in result.output
    assert (wt / ".git").is_file()


# ── how far behind main each worktree's base is ───────────────────────────────


def _commit_on_main(root: Path, name: str) -> None:
    (root / name).write_text("x\n", encoding="utf-8")
    _git("add", name, cwd=root)
    _git("commit", "-m", f"add {name}", cwd=root)


def test_collect_stale_reports_how_far_behind_each_worktree_is(repo: Path) -> None:
    """'Last commit 5 days ago' says when it was touched; `behind` says how much of main it
    has never seen. Measured on the real repo: worktrees 900 and 1,178 commits behind, still
    running scripts that had been fixed for days."""
    from navig.commands.repo import collect_stale

    _registered_worktree(repo, "old", "feat/old")
    for i in range(3):
        _commit_on_main(repo, f"m{i}.txt")
    _registered_worktree(repo, "fresh", "feat/fresh")  # branched from the new tip

    by_slug = {Path(w["path"]).name: w for w in collect_stale(repo)["worktrees"]}
    assert by_slug["old"]["behind"] == 3
    assert by_slug["fresh"]["behind"] == 0


def test_behind_is_computed_from_the_worktree_head_not_a_stash(repo: Path) -> None:
    """The first version read `dirty_ref`'s sha — a `stash create` commit, produced only when
    the tree is dirty — so every CLEAN worktree showed '?'. A clean worktree must count."""
    from navig.commands.repo import collect_stale

    _registered_worktree(repo, "clean", "feat/clean")
    _commit_on_main(repo, "after.txt")
    (w,) = collect_stale(repo)["worktrees"]
    assert not w["dirty"]
    assert w["behind"] == 1, w


def test_behind_is_none_not_zero_when_it_cannot_be_computed(repo: Path) -> None:
    """'0 behind' is a claim; when the merge base is unknown the honest value is None and
    the table shows '?'."""
    from navig.commands.repo import worktree_behind

    assert worktree_behind(repo, None, "main") is None
    assert worktree_behind(repo, "0" * 40, "main") is None


# ── stale surfaces a never-worked worktree without a sweep ──────────────────


def test_collect_stale_flags_a_worktree_whose_branch_was_never_committed_to(repo: Path) -> None:
    """`stale`'s "last commit" is the branch TIP date — for a branch cut from main and never
    touched, that is when it was created, reading as recent activity. The reflog is the only
    record of "was this worked on". collect_stale carries the flag so `stale` shows an unused
    worktree without anyone running `sweep`."""
    from navig.commands.repo import collect_stale

    _registered_worktree(repo, "idle", "feat/idle")   # created, never committed to
    (w,) = [x for x in collect_stale(repo)["worktrees"] if Path(x["path"]).name == "idle"]
    assert w["never_committed"] is True
    assert w["age_days"] is not None and w["age_days"] >= 0


def test_never_committed_age_is_the_branch_creation_not_the_base_commit_date(
    repo: Path,
) -> None:
    """A branch cut TODAY from a months-old commit has been idle for ~0 days. The age must
    come from the reflog entry, not the referenced commit's committer date."""
    import os

    from navig.commands.repo import collect_stale

    old = "1600000000 +0000"  # 2020-09-13
    env = {**os.environ, "GIT_COMMITTER_DATE": old, "GIT_AUTHOR_DATE": old}
    (repo / "old.txt").write_text("old\n", encoding="utf-8")
    subprocess.run(["git", "add", "old.txt"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "old base"], cwd=str(repo), env=env,
        check=True, capture_output=True,
    )
    _registered_worktree(repo, "fresh-from-old", "feat/fresh-from-old")
    (w,) = [x for x in collect_stale(repo)["worktrees"]
            if Path(x["path"]).name == "fresh-from-old"]
    assert w["never_committed"] is True
    assert w["age_days"] is not None and w["age_days"] < 1, w["age_days"]


def test_a_worked_worktree_is_not_flagged_never_committed(repo: Path) -> None:
    from navig.commands.repo import collect_stale

    wt = _registered_worktree(repo, "worked", "feat/worked")
    (wt / "x.txt").write_text("x\n", encoding="utf-8")
    _git("add", "x.txt", cwd=wt)
    _git("commit", "-m", "work", cwd=wt)
    (w,) = [x for x in collect_stale(repo)["worktrees"] if Path(x["path"]).name == "worked"]
    assert w["never_committed"] is False
    assert w["age_days"] is None


def test_stale_table_labels_a_never_worked_worktree(repo: Path) -> None:
    _registered_worktree(repo, "idle", "feat/idle")
    result = runner.invoke(repo_app, ["stale", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert "never worked" in result.output, result.output


# ── an UNVERIFIABLE dir is kept, never deleted ───────────────────────────────
#
# `_git` reports a timeout (124), a vanished cwd (125) and any transient
# failure as an ordinary non-zero result, and a non-zero `rev-parse` used to be
# read as "plain leftover folder" — so deleting what could not be identified was
# the DEFAULT path. Measured 2026-10-10: `prune --yes` deleted three dirs, two of
# them another session's, and nothing could tell afterwards whether they held
# uncommitted work.


def _timeout_the_probe(monkeypatch, target: Path) -> None:
    """Make `rev-parse` time out for ONE directory — a lock on that checkout.

    Scoped to the target's cwd on purpose: `_require_root` also probes with
    rev-parse, and failing it there makes prune refuse the whole run ("not a git
    repository") instead of exercising the skip.
    """
    from navig.commands import repo as repo_mod

    real_git = repo_mod._git
    want = target.resolve()

    def flaky(args, cwd, timeout=None):
        try:
            same = Path(cwd).resolve() == want
        except OSError:
            same = False
        if args and args[0] == "rev-parse" and same:
            return subprocess.CompletedProcess(args, 124, stdout="", stderr="timed out")
        return real_git(args, cwd, timeout=timeout)

    monkeypatch.setattr(repo_mod, "_git", flaky)


def test_prune_keeps_a_dir_the_git_probe_could_not_read(repo: Path, monkeypatch) -> None:
    # A marker whose gitdir still EXISTS: there is something there, we just could
    # not read it. Deleting it on a timeout is the data-loss path.
    d = _orphan_dir(repo, "uncertain")
    (d / ".git").write_text(f"gitdir: {repo / '.git'}\n", encoding="utf-8")
    _timeout_the_probe(monkeypatch, d)

    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--yes", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert d.is_dir(), "an unidentifiable directory was deleted"
    assert any(
        s["name"] == "uncertain" and "could not verify" in s["reason"] for s in data["skipped"]
    ), data["skipped"]


def test_prune_force_deletes_the_unverifiable_dir(repo: Path, monkeypatch) -> None:
    d = _orphan_dir(repo, "uncertain")
    (d / ".git").write_text(f"gitdir: {repo / '.git'}\n", encoding="utf-8")
    _timeout_the_probe(monkeypatch, d)

    result = runner.invoke(
        repo_app, ["prune", "--repo", str(repo), "--yes", "--force", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["removed"] == ["uncertain"]
    assert not d.exists()


def test_a_stale_marker_with_no_gitdir_stays_deletable(repo: Path) -> None:
    # The COMMON leftover: `git worktree remove` + `prune` dropped the metadata
    # and left the `.git` file behind. Refusing it would turn prune into a no-op.
    d = _orphan_dir(repo, "stale", checkout=True)  # gitdir: /dangling (gone)
    result = runner.invoke(repo_app, ["prune", "--repo", str(repo), "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["removed"] == ["stale"]
    assert not d.exists()
