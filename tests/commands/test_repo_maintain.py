"""``navig repo maintain`` on throwaway repositories."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from navig import repo_maintain as rm


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=none", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q")
    (root / "a").write_text("1", encoding="utf-8")
    git(root, "add", "a")
    git(root, "commit", "-qm", "one")
    git(root, "worktree", "add", "-q", "--detach", str(tmp_path / "wt"))
    (tmp_path / "wt" / "b").write_text("2", encoding="utf-8")
    git(tmp_path / "wt", "add", "b")
    git(tmp_path / "wt", "commit", "-qm", "only in the detached worktree")
    return root, tmp_path


def run(root, base, **kw):
    options = {"apply": True, "dest": base / "bundles", "copy_to": str(base / "offsite"),
               "keep": 2, "local_only": False}
    return rm.maintain(root, **{**options, **kw})


def test_report_changes_nothing(repo):
    root, base = repo
    result = run(root, base, apply=False)
    assert result["code"] == 0 and result["report"]["detached"] == 1
    assert not (base / "bundles").exists()
    assert not git(root, "for-each-ref", "refs/keep")


def test_bundle_copy_pin_and_compaction(repo):
    root, base = repo
    head = git(base / "wt", "rev-parse", "HEAD")
    result = run(root, base)
    assert (result["code"], result["status"]) == (0, "ok"), result["notes"]
    assert result["pinned"] == ["refs/keep/wt/wt"]
    assert head in git(root, "bundle", "list-heads", result["copy"])


def test_failed_copy_means_no_compaction(repo, monkeypatch):
    root, base = repo
    monkeypatch.setattr(rm, "compact", lambda _root: pytest.fail("compacted"))
    blocker = base / "not-a-folder"
    blocker.write_text("x", encoding="utf-8")
    result = run(root, base, copy_to=str(blocker))
    assert result["code"] == 2 and result["bundle"]


@pytest.mark.parametrize("lock", ["index.lock", "refs/heads/x.lock"])
def test_a_repository_in_use_is_left_alone(repo, lock):
    root, base = repo
    (root / ".git" / lock).write_text("", encoding="utf-8")
    result = run(root, base)
    assert (result["code"], result["status"]) == (1, "busy")
    assert not (base / "bundles").exists()


def test_only_old_bundles_of_this_repository_are_pruned():
    names = [f"proj-2026010{i}-000000.bundle" for i in range(1, 6)]
    others = ["proj-old-20250101-000000.bundle", "proj-notes.txt"]
    assert rm.old_bundles(names + others, "proj", 2) == names[2::-1]


def test_compaction_never_prunes_fresh_objects(repo):
    root, base = repo
    (root / "loose").write_text("unreferenced", encoding="utf-8")
    blob = git(root, "hash-object", "-w", "loose")
    assert run(root, base)["code"] == 0
    assert git(root, "cat-file", "-t", blob) == "blob"


def test_two_repositories_with_one_name_keep_their_own_bundles(repo):
    root, base = repo
    other = base / "elsewhere" / "proj"
    other.mkdir(parents=True)
    git(other, "init", "-q")
    git(other, "commit", "-q", "--allow-empty", "-m", "other")
    mine = run(root, base, keep=1)
    theirs = run(other, base, keep=1)
    assert (mine["code"], theirs["code"]) == (0, 0), (mine["notes"], theirs["notes"])
    for result in (mine, theirs):
        assert Path(result["bundle"]).is_file() and Path(result["copy"]).is_file()
