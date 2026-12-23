"""Tests for ``navig repo`` — cross-worktree conflict radar + stale-work report.

Builds throwaway git repos under tmp_path; never touches the real checkout.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from navig.commands.repo import (
    collect_conflicts,
    collect_stale,
    list_worktrees,
    lock_state,
    pair_conflicts,
)


def _git(*args: str, cwd: Path) -> str:
    res = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    )
    return res.stdout


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git("init", "-b", "main", cwd=root)
    _git("config", "user.email", "test@navig.local", cwd=root)
    _git("config", "user.name", "navig-test", cwd=root)
    (root / "f.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
    _git("add", "f.txt", cwd=root)
    _git("commit", "-m", "base", cwd=root)
    return root


def _add_worktree(root: Path, slug: str, branch: str) -> Path:
    wt = root / ".dev" / "worktrees" / slug
    _git("worktree", "add", str(wt), "-b", branch, cwd=root)
    return wt


def test_list_worktrees_flags_primary_and_sibling(repo: Path, tmp_path: Path) -> None:
    _add_worktree(repo, "inside", "feat/inside")
    sibling = tmp_path / "sibling-wt"
    _git("worktree", "add", str(sibling), "-b", "feat/sibling", cwd=repo)

    wts = {wt["path"].name: wt for wt in list_worktrees(repo)}
    assert wts["repo"]["is_primary"] and not wts["repo"]["is_sibling"]
    assert not wts["inside"]["is_primary"] and not wts["inside"]["is_sibling"]
    assert wts["sibling-wt"]["is_sibling"]


def test_conflicting_committed_edits_detected(repo: Path) -> None:
    wt = _add_worktree(repo, "wt1", "feat/one")
    (wt / "f.txt").write_text("WT1\nline2\nline3\n", encoding="utf-8")
    _git("commit", "-am", "wt1 edit", cwd=wt)
    (repo / "f.txt").write_text("MAIN\nline2\nline3\n", encoding="utf-8")
    _git("commit", "-am", "main edit", cwd=repo)

    data = collect_conflicts(repo)
    assert len(data["pairs"]) == 1
    pair = data["pairs"][0]
    assert pair["status"] == "conflict"
    assert "f.txt" in pair["files"]


def test_disjoint_edits_are_clean(repo: Path) -> None:
    wt = _add_worktree(repo, "wt2", "feat/two")
    (wt / "g.txt").write_text("new file\n", encoding="utf-8")
    _git("add", "g.txt", cwd=wt)
    _git("commit", "-m", "wt2 new file", cwd=wt)
    (repo / "f.txt").write_text("MAIN\nline2\nline3\n", encoding="utf-8")
    _git("commit", "-am", "main edit", cwd=repo)

    data = collect_conflicts(repo)
    assert [p["status"] for p in data["pairs"]] == ["clean"]


def test_uncommitted_dirty_state_is_seen(repo: Path) -> None:
    """The clash-beating case: conflict visible while still uncommitted."""
    wt = _add_worktree(repo, "wt3", "feat/three")
    (wt / "f.txt").write_text("WT3-DIRTY\nline2\nline3\n", encoding="utf-8")  # no commit
    (repo / "f.txt").write_text("MAIN\nline2\nline3\n", encoding="utf-8")
    _git("commit", "-am", "main edit", cwd=repo)

    committed_only = collect_conflicts(repo, include_dirty=False)
    assert [p["status"] for p in committed_only["pairs"]] == ["clean"]

    with_dirty = collect_conflicts(repo, include_dirty=True)
    pair = with_dirty["pairs"][0]
    assert pair["status"] == "conflict"
    assert "f.txt" in pair["files"]
    # simulation must never touch the worktree
    assert (wt / "f.txt").read_text(encoding="utf-8").startswith("WT3-DIRTY")


def test_pair_conflicts_no_common_history(repo: Path) -> None:
    _git("checkout", "--orphan", "orphan", cwd=repo)
    (repo / "o.txt").write_text("x\n", encoding="utf-8")
    _git("add", "o.txt", cwd=repo)
    _git("commit", "-m", "orphan", cwd=repo)
    assert pair_conflicts(repo, "main", "orphan")["status"] == "no-base"
    _git("checkout", "main", cwd=repo)


def test_collect_stale_reports_branch_stash_and_worktree(repo: Path) -> None:
    _git("branch", "feat/leftover", cwd=repo)
    _git("checkout", "feat/leftover", cwd=repo)
    (repo / "f.txt").write_text("LEFTOVER\nline2\nline3\n", encoding="utf-8")
    _git("commit", "-am", "leftover work", cwd=repo)
    _git("checkout", "main", cwd=repo)

    (repo / "f.txt").write_text("stash me\nline2\nline3\n", encoding="utf-8")
    _git("stash", cwd=repo)

    _add_worktree(repo, "wt4", "feat/four")

    data = collect_stale(repo)
    names = {b["name"] for b in data["unmerged_branches"]}
    assert "feat/leftover" in names
    leftover = next(b for b in data["unmerged_branches"] if b["name"] == "feat/leftover")
    assert leftover["ahead"] == 1
    assert len(data["stashes"]) == 1
    assert [Path(wt["path"]).name for wt in data["worktrees"]] == ["wt4"]
    assert data["lock"] is None
    assert lock_state(data["lock"])["state"] == "free"


def _backdate_lock(repo: Path, name: str, minutes: float = 60) -> None:
    """Age git's worktree lock file past the dead-add grace period."""
    import os
    import time

    locked = repo / ".git" / "worktrees" / name / "locked"
    old = time.time() - minutes * 60
    os.utime(locked, (old, old))


def test_stale_does_not_call_a_fresh_initializing_lock_a_dead_add(repo: Path) -> None:
    """A running `git worktree add` wears the same "initializing" lock for its whole
    checkout. A fresh one is not evidence the add died, so `stale` must report it as a
    lock and must not hand another session the --force remove of a live checkout."""
    from typer.testing import CliRunner

    from navig.commands.repo import collect_stale, repo_app

    adding = repo / ".dev" / "worktrees" / "adding"
    _git("worktree", "add", str(adding), "-b", "feat/adding", cwd=repo)
    _git("worktree", "lock", "--reason", "initializing", str(adding), cwd=repo)

    by_name = {Path(w["path"]).name: w for w in collect_stale(repo)["worktrees"]}
    assert by_name["adding"]["locked"] == "initializing"
    assert by_name["adding"]["dead_add"] is False

    result = CliRunner().invoke(repo_app, ["stale", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "dead add" not in flat
    assert "--force" not in flat
    assert "locked: initializing" in flat


def test_stale_names_a_path_based_fix_for_a_dead_add_outside_dev_worktrees(
    repo: Path,
) -> None:
    """`repo remove <slug>` only resolves under .dev/worktrees. A dead add anywhere else
    (a sibling checkout) must get the path-based git commands, never a basename slug that
    is refused or removes a same-named managed worktree."""
    from typer.testing import CliRunner

    from navig.commands.repo import repo_app

    sibling = repo.parent / "sibling-dead"
    _git("worktree", "add", str(sibling), "-b", "feat/sibling-dead", cwd=repo)
    _git("worktree", "lock", "--reason", "initializing", str(sibling), cwd=repo)
    _backdate_lock(repo, "sibling-dead")

    result = CliRunner().invoke(repo_app, ["stale", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "navig repo remove sibling-dead" not in flat
    assert "git worktree unlock" in flat and "git worktree remove --force" in flat


def test_stale_flags_a_worktree_whose_add_died_and_names_the_fix(repo: Path) -> None:
    """`git worktree list` shows a partial checkout from a dead add as a normal worktree;
    `stale` must not. The lock reason is carried in the JSON, the table marks the row, and
    the nudge names the exact command. A lock with any other reason is reported as a lock,
    never as a dead add."""
    from typer.testing import CliRunner

    from navig.commands.repo import collect_stale, repo_app

    dead = repo / ".dev" / "worktrees" / "dead-add"
    _git("worktree", "add", str(dead), "-b", "feat/dead-add", cwd=repo)
    _git("worktree", "lock", "--reason", "initializing", str(dead), cwd=repo)
    _backdate_lock(repo, "dead-add")
    held = repo / ".dev" / "worktrees" / "held"
    _git("worktree", "add", str(held), "-b", "feat/held", cwd=repo)
    _git("worktree", "lock", "--reason", "reviewing", str(held), cwd=repo)

    by_name = {Path(w["path"]).name: w for w in collect_stale(repo)["worktrees"]}
    assert by_name["dead-add"]["dead_add"] is True
    assert by_name["dead-add"]["locked"] == "initializing"
    assert by_name["held"]["dead_add"] is False
    assert by_name["held"]["locked"] == "reviewing"

    result = CliRunner().invoke(repo_app, ["stale", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())  # Rich wraps at the console width
    assert "dead add" in flat
    assert "navig repo remove dead-add --force" in flat
    assert "locked: reviewing" in flat


def test_git_timeout_degrades_to_a_failed_result_instead_of_raising(monkeypatch):
    """A timed-out git call must not abort the command mid-flight.

    ``repo remove`` unregisters the worktree, then makes sure the directory is
    gone. While ``git worktree remove`` raised ``TimeoutExpired`` (deleting a JS
    worktree's node_modules takes far longer than the query budget), the command
    crashed *after* git had already unregistered it — leaving behind exactly the
    orphan dir it exists to prevent. Degrading to a failed result keeps the
    caller's own ``_rmtree_force`` recovery reachable.
    """
    from navig.commands import repo as repo_mod

    class _HangingPopen:
        """A child that never finishes: communicate() times out, the kill/wait calls
        `terminate_process_tree_sync` makes are accepted and do nothing."""

        pid = None
        returncode = None

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd=["git", "worktree", "remove"], timeout=timeout)

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

        def wait(self, timeout=None) -> int:
            return 0

    monkeypatch.setattr(repo_mod.subprocess, "Popen", _HangingPopen)
    res = repo_mod._git(["worktree", "remove", "wt"], ".", timeout=300)

    assert res.returncode == 124  # conventional timeout exit code, not an exception
    assert "timed out after 300s" in res.stderr
    assert res.stdout == ""  # callers read .stdout unconditionally


def test_remove_runs_the_deletion_on_the_longer_timeout(tmp_path, monkeypatch):
    """`repo remove` must not delete a checkout on the 15s *query* budget.

    That budget is what broke it: a worktree carrying node_modules takes longer
    than 15s to delete on Windows, so the call blew up mid-command.
    """
    from navig.commands import repo as repo_mod

    root = tmp_path
    wt_dir = root / ".dev" / "worktrees" / "wt"
    wt_dir.mkdir(parents=True)

    calls: list[dict] = []
    registered = {"yes": True}

    def fake_list_worktrees(_root, *, strict=False):
        # The re-list after a removal asks for STRICT parsing: a silent partial list is how
        # a half-removed worktree used to look deleted (2026-10-30, outpost).
        strict_calls.append(strict)
        return [{"path": wt_dir, "branch": "feat/x"}] if registered["yes"] else []

    def fake_git(args, cwd, timeout=None):
        calls.append({"args": args, "timeout": timeout})
        if args[:2] == ["worktree", "remove"]:
            registered["yes"] = False  # git unregisters the worktree
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(repo_mod, "_require_root", lambda repo=None: root)
    strict_calls: list[bool] = []
    monkeypatch.setattr(repo_mod, "list_worktrees", fake_list_worktrees)
    monkeypatch.setattr(repo_mod, "_git", fake_git)

    repo_mod.remove_cmd(slug="wt", repo=None, force=False, json_out=True)

    removal = next(c for c in calls if c["args"][:2] == ["worktree", "remove"])
    assert removal["timeout"] == repo_mod._GIT_DELETE_TIMEOUT
    assert repo_mod._GIT_DELETE_TIMEOUT > repo_mod._GIT_TIMEOUT
    assert strict_calls and strict_calls[-1] is True, (
        f"the removal must re-list strictly, not trust a partial list (got {strict_calls})"
    )


def test_a_squash_merged_branch_fragment_is_not_counted_as_waiting(repo: Path) -> None:
    """A squash merge copies the branch's fragment onto main, yet the local branch stays
    `--no-merged` and the three-dot diff still lists the fragment as added. Work already
    on the base tree is not "user-facing work waiting"."""
    from navig.commands.repo import branch_fragments

    frag_dir = repo / "core" / "changelog.d"
    frag_dir.mkdir(parents=True)
    _git("checkout", "-qb", "feat/landed", cwd=repo)
    (frag_dir / "landed.fixed.md").write_text("- **Landed.**\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "feat: landed", cwd=repo)
    _git("checkout", "-q", "main", cwd=repo)
    _git("merge", "-q", "--squash", "feat/landed", cwd=repo)
    _git("commit", "-qm", "feat: landed (#1)", cwd=repo)

    assert branch_fragments(repo, "main", "feat/landed") == 0


def test_stale_counts_the_changelog_fragments_an_unmerged_branch_carries(repo: Path) -> None:
    """A fragment is the cheapest honest signal that a branch carries user-facing work.
    Counted three-dot and added-only, scoped to core/changelog.d/: a fragment main already
    holds is not the branch's, a README is not a fragment, and a branch with none says
    nothing at all."""
    from typer.testing import CliRunner

    from navig.commands.repo import branch_fragments, collect_stale, repo_app

    frag_dir = repo / "core" / "changelog.d"
    frag_dir.mkdir(parents=True)
    (frag_dir / "README.md").write_text("# contract\n", encoding="utf-8")
    (frag_dir / "on-main.fixed.md").write_text("- **On main.**\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "main carries one fragment", cwd=repo)

    _git("checkout", "-qb", "feat/noted", cwd=repo)
    (frag_dir / "noted.added.md").write_text("- **Noted.**\n", encoding="utf-8")
    (frag_dir / "noted-too.fixed.md").write_text("- **Noted too.**\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "feat: noted (two fragments)", cwd=repo)

    _git("checkout", "-q", "main", cwd=repo)
    _git("checkout", "-qb", "feat/silent", cwd=repo)
    (repo / "f.txt").write_text("changed\n", encoding="utf-8")
    _git("commit", "-qam", "chore: silent", cwd=repo)
    _git("checkout", "-q", "main", cwd=repo)

    assert branch_fragments(repo, "main", "feat/noted") == 2
    assert branch_fragments(repo, "main", "feat/silent") == 0
    assert branch_fragments(repo, "main", "no/such/branch") == 0, "a hint, never a gate"

    by_name = {b["name"]: b for b in collect_stale(repo)["unmerged_branches"]}
    assert by_name["feat/noted"]["fragments"] == 2
    assert by_name["feat/silent"]["fragments"] == 0

    result = CliRunner().invoke(repo_app, ["stale", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "2 changelog fragments" in flat and "user-facing work waiting" in flat
    silent_row = next(ln for ln in result.output.splitlines() if "feat/silent" in ln)
    assert "fragment" not in silent_row


# -- the primary checkout ----------------------------------------------------
#
# It is skipped by the worktree loop (it is nobody's leftover work), which made it the
# one tree `stale` never described — and the tree every file in the repo is read from.
# Measured 2026-10-26: it sat on `fix/live-decider-doctor-msstore`, 219 commits behind
# `origin/main`, while a session listed that checkout's files as current and nearly
# reported two modules as missing.


def _leave_the_repo_on_a_branch_that_never_saw_main(repo: Path, name: str) -> str:
    """Cut *name* at the first commit, then move `main` — and `origin/main` — forward."""
    _git("branch", name, cwd=repo)
    (repo / "f.txt").write_text("on main\nline2\nline3\n", encoding="utf-8")
    _git("commit", "-qam", "main moves on", cwd=repo)
    _git("update-ref", "refs/remotes/origin/main", "refs/heads/main", cwd=repo)
    _git("checkout", "-q", name, cwd=repo)
    return _git("rev-parse", "HEAD", cwd=repo).strip()


def test_the_stale_report_says_how_far_the_main_checkout_lags(repo: Path) -> None:
    head = _leave_the_repo_on_a_branch_that_never_saw_main(repo, "fix/other-session")

    data = collect_stale(repo)
    main = data["main_checkout"]

    assert main["branch"] == "fix/other-session"
    assert main["on_default"] is False, "a foreign branch is the report's subject"
    assert main["behind"] == 1, "exactly what this checkout has never seen"
    assert main["path"] == str(repo)
    assert data["base_ref"] == "origin/main", "measured against the remote, not local main"
    assert head, "the fixture left a real HEAD behind"


def test_a_current_main_checkout_is_reported_as_current(repo: Path) -> None:
    """Zero-behind must be a measured zero, not a missing key the caller prints as '?'."""
    _git("update-ref", "refs/remotes/origin/main", "refs/heads/main", cwd=repo)

    main = collect_stale(repo)["main_checkout"]
    assert main["on_default"] is True
    assert main["behind"] == 0
    assert main["dirty"] is False


def test_the_dirty_flag_needs_no_stash_object_of_a_shared_tree(monkeypatch, repo: Path) -> None:
    """`dirty_ref` answers with `git stash create` — a commit of every dirty file — and the
    primary checkout on a bad day holds hundreds. The flag is all this report needs, so it
    must come from `status` alone."""
    import navig.commands.repo as repo_mod

    calls: list[str] = []
    real = repo_mod._git

    def spy(*args, **kwargs):
        if args and isinstance(args[0], list):
            calls.append(" ".join(str(part) for part in args[0][:2]))
        return real(*args, **kwargs)

    monkeypatch.setattr(repo_mod, "_git", spy)
    (repo / "f.txt").write_text("uncommitted\n", encoding="utf-8")

    main = repo_mod.collect_stale(repo)["main_checkout"]
    assert main["dirty"] is True
    # `stash list` is this report's own stash section; only `stash create` writes objects.
    assert not [c for c in calls if c == "stash create"], f"created objects: {calls}"
    assert any(c.startswith("status --porcelain") for c in calls), "dirty came from status"


def test_the_command_tells_you_not_to_read_a_stale_checkout(repo: Path) -> None:
    from typer.testing import CliRunner

    from navig.commands.repo import repo_app

    _leave_the_repo_on_a_branch_that_never_saw_main(repo, "fix/stale")

    result = CliRunner().invoke(repo_app, ["stale", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "files read from it are NOT current" in flat
    assert "1 commit(s) behind origin/main" in flat
    assert "read current code from origin/main or a fresh worktree" in flat


def test_the_advice_names_the_base_it_measured_not_origin_main(tmp_path: Path) -> None:
    """The lag is measured against origin/<default> resolved from origin/HEAD, so the
    advice must point there too. A repo whose default is `trunk` was told to read code
    from `origin/main` — a ref it may not have, and never the one that was checked."""
    from typer.testing import CliRunner

    from navig.commands.repo import repo_app

    root = tmp_path / "trunk-repo"
    root.mkdir()
    _git("init", "-b", "trunk", cwd=root)
    _git("config", "user.email", "test@navig.local", cwd=root)
    _git("config", "user.name", "navig-test", cwd=root)
    (root / "f.txt").write_text("base\n", encoding="utf-8")
    _git("add", "f.txt", cwd=root)
    _git("commit", "-qm", "base", cwd=root)
    _git("branch", "fix/old", cwd=root)
    (root / "f.txt").write_text("trunk moves on\n", encoding="utf-8")
    _git("commit", "-qam", "trunk moves on", cwd=root)
    _git("update-ref", "refs/remotes/origin/trunk", "refs/heads/trunk", cwd=root)
    _git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk", cwd=root)
    _git("checkout", "-q", "fix/old", cwd=root)

    result = CliRunner().invoke(repo_app, ["stale", "--repo", str(root)])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "1 commit(s) behind origin/trunk" in flat
    assert "read current code from origin/trunk or a fresh worktree" in flat
    assert "origin/main" not in flat


def test_an_unmeasurable_lag_is_never_reported_as_even(repo: Path) -> None:
    """`worktree_behind` returns None when there is no merge base — "could not measure",
    which its contract says the caller must not print as a number. The checkout is on
    main, so nothing else is wrong; the one honest sentence is that the lag is unknown."""
    from typer.testing import CliRunner

    from navig.commands.repo import repo_app

    empty_tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git's well-known empty tree
    unrelated = _git("commit-tree", empty_tree, "-m", "no shared history", cwd=repo).strip()
    _git("update-ref", "refs/remotes/origin/main", unrelated, cwd=repo)

    main = collect_stale(repo)["main_checkout"]
    assert main["on_default"] is True
    assert main["behind"] is None, "no merge base: unmeasured, not zero"

    result = CliRunner().invoke(repo_app, ["stale", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "could not be measured" in flat
    assert "even with" not in flat


def test_a_current_checkout_gets_no_stale_warning(repo: Path) -> None:
    from typer.testing import CliRunner

    from navig.commands.repo import repo_app

    _git("update-ref", "refs/remotes/origin/main", "refs/heads/main", cwd=repo)

    result = CliRunner().invoke(repo_app, ["stale", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "files read from it are NOT current" not in flat
    assert "Main checkout on main" in flat
