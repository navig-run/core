"""tools/release.sh — the local release pipeline: its guards run for real, its order is pinned.

The org's GitHub Actions is billing-blocked, so the tag workflow never fires and this
script IS how a release ships (3.25.0 went out by hand, with no tag at all). Found on
2026-09-19 reading it as that pipeline: it never checked that ``pyproject.toml`` carries
the version it was told to release (``release.sh 3.26.0`` on a 3.25.0 tree would have
tagged v3.26.0 over a navig-3.25.0 wheel); it built AFTER tagging; it synced
``latest.json`` BEFORE the GitHub Release existed, so the hand path always recorded a null
``download_url``; its ``gh release create`` pasted a changelog block GitHub refuses over
125,000 chars (3.25.0's is 288 KB) and attached no asset; and it said the tag push
publishes, which it does not here.

Two kinds of test: the GUARDS are executed for real against a throwaway repo (they run
before anything that needs the network or a build, so a refusal is observable and cheap);
the ORDER of the irreversible steps is pinned at source level, because the script commits
to main and pushes tags.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

# Git Bash by full path, never a bare "bash": on Windows CreateProcess searches System32
# before PATH and finds the WSL launcher — see tests/fixtures/posix_shell.py.
from tests.fixtures.posix_shell import POSIX_SHELL as BASH
from tests.fixtures.posix_shell import needs_posix_shell as needs_bash

_CORE = Path(__file__).resolve().parents[2]
_SCRIPT = _CORE / "tools" / "release.sh"


@pytest.fixture(scope="module")
def src() -> str:
    return _SCRIPT.read_text(encoding="utf-8")


def _commands(src: str) -> list[str]:
    """Non-comment lines, so a comment MENTIONING an old name is not a hit."""
    return [ln for ln in src.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=True,
    ).stdout.strip()


@pytest.fixture()
def release_repo(tmp_path: Path) -> Path:
    """A clone of a bare origin, on main, with the three files the guards read and the
    real tools copied in — release.sh cds to its own parent's parent."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    core = tmp_path / "core"
    core.mkdir()
    _git("init", "-q", "-b", "main", cwd=core)
    _git("config", "user.email", "t@navig.local", cwd=core)
    _git("config", "user.name", "navig-test", cwd=core)
    _git("remote", "add", "origin", str(origin), cwd=core)
    (core / "tools").mkdir()
    for name in ("release.sh", "changelog_assemble.py", "_version_sync.py"):
        shutil.copy(_CORE / "tools" / name, core / "tools" / name)
    (core / "pyproject.toml").write_text('[project]\nname = "navig"\nversion = "3.25.0"\n', encoding="utf-8")
    (core / "latest.json").write_text('{"version": "3.25.0"}\n', encoding="utf-8")
    (core / "CHANGELOG.md").write_text(
        "# C\n\n## [Unreleased]\n\n### Fixed\n- **pending.**\n\n## [3.25.0] \u2014 2026-09-03\n\n### Added\n- **released.**\n",
        encoding="utf-8",
    )
    _git("add", "-A", cwd=core)
    _git("commit", "-qm", "base", cwd=core)
    _git("push", "-q", "-u", "origin", "main", cwd=core)
    return core


def _release(core: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [BASH, str(core / "tools" / "release.sh"), *args], cwd=str(core), capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=120, env=env,
    )


# ── the guards, executed ─────────────────────────────────────────────────────


@needs_bash
def test_refuses_a_version_pyproject_does_not_carry(release_repo: Path) -> None:
    r = _release(release_repo, "3.26.0")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "pyproject.toml says 3.25.0, not 3.26.0" in r.stdout
    assert "version_bump.py" in r.stdout, "the fix is named"
    assert _git("log", "--format=%s", "-1", cwd=release_repo) == "base", "refused means no commit"
    assert _git("tag", "-l", cwd=release_repo) == ""


@needs_bash
def test_refuses_a_tag_that_already_exists(release_repo: Path) -> None:
    _git("tag", "-a", "v3.25.0", "-m", "x", cwd=release_repo)
    r = _release(release_repo, "3.25.0")
    assert r.returncode == 1 and "tag v3.25.0 already exists locally" in r.stdout
    _git("tag", "-d", "v3.25.0", cwd=release_repo)
    _git("tag", "-a", "v3.25.0", "-m", "x", cwd=release_repo)
    _git("push", "-q", "origin", "v3.25.0", cwd=release_repo)
    _git("tag", "-d", "v3.25.0", cwd=release_repo)
    r = _release(release_repo, "3.25.0")
    assert r.returncode == 1 and "already exists on origin" in r.stdout, "a remote-only tag is a tag"


@needs_bash
def test_refuses_off_main_and_a_dirty_tree(release_repo: Path) -> None:
    (release_repo / "wip.txt").write_text("x\n", encoding="utf-8")
    _git("add", "wip.txt", cwd=release_repo)
    r = _release(release_repo, "3.25.0")
    assert r.returncode == 1 and "uncommitted changes" in r.stdout
    _git("commit", "-qm", "wip", cwd=release_repo)
    _git("checkout", "-qb", "feat/x", cwd=release_repo)
    r = _release(release_repo, "3.25.0")
    assert r.returncode == 1 and "must be on main" in r.stdout


@needs_bash
def test_an_unknown_option_is_refused_not_ignored(release_repo: Path) -> None:
    r = _release(release_repo, "3.25.0", "--pubilsh")
    assert r.returncode == 1 and "Unknown option: --pubilsh" in r.stdout


# ── the irreversible steps, at source level ──────────────────────────────────


def test_build_and_verify_come_before_the_tag_and_the_notes_before_both(src: str) -> None:
    cmds = "\n".join(_commands(src))
    notes = cmds.index('changelog_assemble.py --release-notes "$VERSION"')
    build = cmds.index('"$PYTHON" -m build\n')
    wheel_check = cmds.index('dist/navig-"$VERSION"-*.whl')
    verify = cmds.index("verify-install.mjs")
    tag = cmds.index('git tag -a "$TAG"')
    assert notes < build < wheel_check < verify < tag, (
        "compose the body (a missing block stops here) -> build -> prove the wheel carries "
        "the version -> real-install smoke -> only then tag"
    )


def test_the_version_guard_is_the_pyproject_version(src: str) -> None:
    cmds = "\n".join(_commands(src))
    assert 'if [[ "$PYPROJECT_VERSION" != "$VERSION" ]]' in cmds
    assert cmds.index("PYPROJECT_VERSION=") < cmds.index("git pull --ff-only"), "before anything touches the tree"


def test_latest_json_is_recorded_after_the_release_exists(src: str) -> None:
    cmds = "\n".join(_commands(src))
    release = cmds.index("gh release create")
    record = cmds.index('_version_sync.py --version "$VERSION" --released-at')
    assert release < record, "download_url is only real once the asset it names exists"
    assert cmds.count("git push origin main") == 2, "the release commit, then the manifest commit"


def test_the_release_attaches_the_artifacts_and_uses_the_one_body(src: str) -> None:
    cmds = "\n".join(_commands(src))
    line = next(ln for ln in cmds.splitlines() if "gh release create" in ln and "--notes-file" in ln)
    assert re.search(r"--generate-notes dist/\*;? ", line + " "), "assets attached, so latest.json can verify one"
    assert "--generate-notes" in line, "the PR list appended after our body, as release.yml's action does"
    assert "awk " not in cmds, "the body comes from the one writer, not a second extractor"


def test_nothing_public_happens_without_publish(src: str) -> None:
    """Without --publish the script used to push main, push the tag and create the GitHub
    Release, then print the upload command: a public version nobody could install."""
    cmds = "\n".join(_commands(src))
    stop = cmds.index('if [[ "$PUBLISH" != "true" ]]')
    block = cmds[stop : cmds.index("\nfi", stop)]
    assert "exit 0" in block
    assert cmds.index("verify-install.mjs") < stop, "the dry run still builds and verifies"
    for public in ("git push", "git tag -a", "twine upload", "gh release create"):
        assert cmds.index(public) > stop, f"{public} runs before the --publish stop"


def test_publish_is_explicit_and_the_workflow_claim_is_honest(src: str) -> None:
    cmds = "\n".join(_commands(src))
    assert "twine upload --skip-existing dist/*" in cmds
    assert "publish.yml" not in cmds
    assert not re.search(r"\bdevelop\b", cmds), "there is no develop branch; releases cut from main"
    assert "billing-blocked" in src, "say why this script publishes instead of the tag workflow"



def test_the_steps_the_tag_workflow_also_runs_tolerate_losing_the_race(src: str) -> None:
    """Pushing the tag starts release.yml, which uploads to PyPI, creates the release and
    commits latest.json too. Losing to it must not strand the hand release half-done."""
    cmds = "\n".join(_commands(src))
    assert "twine upload --skip-existing dist/*" in cmds
    assert cmds.index('gh release view "$TAG"') < cmds.index("gh release create")
    assert cmds.index("git pull --rebase -X theirs origin main") > cmds.index("_version_sync.py --version")


def test_every_release_commit_names_the_main_branch_guard_exception(src: str) -> None:
    """The release runs on main, where the installed pre-commit guard refuses any commit
    without NAVIG_ALLOW_MAIN_COMMIT=1 — a bare `git commit` here strands the release."""
    commits = [ln.strip() for ln in _commands(src) if "git commit" in ln]
    assert len(commits) == 2
    assert all(c.startswith("NAVIG_ALLOW_MAIN_COMMIT=1 git commit") for c in commits), commits


def test_the_bump_shortcuts_leave_tagging_to_release_sh() -> None:
    """release.sh refuses a tag that already exists, so a shortcut that tags and pushes
    first strands the release after its tag is public and before anything is built."""
    scripts = json.loads((_CORE / "package.json").read_text(encoding="utf-8"))["scripts"]
    bumps = {k: v for k, v in scripts.items() if k.startswith("release:") and "--commit" in v}
    assert bumps, "the release shortcuts this guards still exist"
    for name, cmd in bumps.items():
        assert "--tag" not in cmd.split() and "--push" not in cmd.split(), name

@needs_bash
def test_the_script_parses() -> None:
    res = subprocess.run([BASH, "-n", str(_SCRIPT)], capture_output=True, timeout=30)
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")


def test_the_site_snapshots_are_regenerated_into_the_tagged_commit(src: str) -> None:
    """latest.json names the new version from step 2 on, and the snapshot guard
    (test_site_snapshot_matches_release.py) fails until the committed snapshots carry the
    same navigVersion. Left as a post-release step, the tagged commit was always red."""
    cmds = "\n".join(_commands(src))
    cli = cmds.index("node scripts/build-cli-reference.mjs")
    bay = cmds.index("node scripts/build-bay-catalog.mjs")
    commit = cmds.index("NAVIG_ALLOW_MAIN_COMMIT=1 git commit")
    tag = cmds.index('git tag -a "$TAG"')
    assert cli < commit and bay < commit < tag, "regenerated before the release commit"
    assert "NAVIG_COMMANDS_LOCAL=1" in cmds[cli - 200 : cli], (
        "the release tree's own manifest — the tag it would fetch is not pushed yet"
    )
    staged = cmds[bay:commit]
    for snapshot in ("cli-reference.generated.json", "bay-catalog.generated.json",
                     "navig/data/bay-catalog.json"):
        assert snapshot in staged, f"{snapshot} is not staged into the release commit"
