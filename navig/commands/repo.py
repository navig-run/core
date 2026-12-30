"""``navig repo`` — multi-agent repository coordination (conflict radar + agent lock).

Several agents (Claude Code sessions, humans) may work on one repo in
parallel. Two hazards follow:

1. **Cross-worktree merge conflicts** surface only at merge time — after
   both agents already built on top of colliding edits.
2. **A shared main checkout** can eat uncommitted work when one agent moves
   HEAD (checkout / rebase / reset) under another agent's feet.

``navig repo`` makes both visible early — read-only, nothing is modified:

* ``navig repo conflicts`` — simulates a three-way merge between every pair
  of worktrees **in memory** (``git merge-tree --write-tree``, git >= 2.38),
  *including uncommitted changes* (captured via ``git stash create``, which
  writes objects only and never touches the working tree).
* ``navig repo stale`` — everything an agent may have left behind: extra
  worktrees, branches not merged into the default branch, stashes, sibling
  checkouts outside the repo, and the current agent-lock holder.
* ``navig repo sweep`` — the one mutating verb here besides ``prune``/``remove``:
  deletes local branches whose work is PROVABLY already on the remote default
  (ancestor tip, identical tree, or a MERGED PR that landed exactly that tip).
  Dry-run by default; everything unproven is kept and listed for a human.
* ``navig repo lock`` — inspect / release the main-checkout agent lock
  written by ``.claude/hooks/agent_lock.py`` (Claude Code PreToolUse hook).

The lock file is ``.dev/agent.lock`` at the repo root — JSON with
``session_id`` / ``claimed_at`` / ``updated_at`` / ``branch`` (where HEAD is) /
``expected_branch`` (where the holder last switched it; its commits are refused when
HEAD has moved to another branch since — additive, may be absent). A lock older
than ``LOCK_TTL_MINUTES`` (no refresh) counts as stale and may be taken
over. **Keep the schema + TTL in sync with .claude/hooks/agent_lock.py.**
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import Literal, overload

import typer

repo_app = typer.Typer(
    help="Multi-agent repo coordination: cross-worktree conflict radar, "
    "stale-work report, main-checkout agent lock",
    no_args_is_help=True,
)

LOCK_TTL_MINUTES = 60  # keep in sync with .claude/hooks/agent_lock.py
LOCK_RELPATH = Path(".dev") / "agent.lock"
WORKTREES_RELDIR = Path(".dev") / "worktrees"  # sanctioned worktrees home
_GIT_TIMEOUT = 15  # seconds; local plumbing (queries) should be instant
# The `git status` that decides whether a worktree may be deleted walks the whole checkout,
# so it can blow far past the query budget on a busy Windows disk. A timeout here refuses
# the removal; it never lets one through.
_GIT_CLEAN_CHECK_TIMEOUT = 300
# `git worktree add` is not a query either — it CHECKS OUT the whole tree (13.6k files
# here). Measured 7.6-8.2 s on this machine with other sessions' gates running, and it
# went past 15 s under heavier load: the query budget killed it mid-checkout, `navig repo
# new` printed "timed out after 15s", and the worktree then finished populating anyway
# (the checkout is git's CHILD process, which a bare timeout kill never reached) — with
# git's own "initializing" lock left behind, so `navig repo remove` refused it hours
# later. Sized for a real tree.
_GIT_CHECKOUT_TIMEOUT = 300
# The executable `_git` runs. A seam for the timeout test: a batch/shell shim that
# spawns a child holding the inherited pipes is the exact shape of `worktree add`'s
# checkout child, and the only way to exercise it without a 13k-file checkout.
_GIT_EXE = "git"


# ── git plumbing ─────────────────────────────────────────────────────────────


def _git(
    args: list[str], cwd: Path | str, timeout: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a git command; never raises — failure is a non-zero result (callers check).

    A timeout is reported as a normal failed result (exit 124, the conventional
    timeout code) rather than an exception: these commands are cleanup plumbing,
    and a raised TimeoutExpired aborts mid-flight — which is precisely how
    ``repo remove`` used to leave a worktree unregistered but its directory on
    disk, the orphan it exists to prevent. Degrading lets the caller fall through
    to its own recovery (``_rmtree_force``).

    A ``cwd`` that is not a real directory is degraded the same way (exit 125).
    ``subprocess`` cannot start a child in a missing/invalid cwd — on Windows
    ``CreateProcess`` raises ``NotADirectoryError`` (WinError 267), and it does so
    BEFORE the command runs, so the timeout guard never sees it. This bites the
    ``repo`` commands two ways: probing a worktree whose folder is already gone
    (``stale`` reading a dangling worktree, ``prune`` re-checking an orphan dir
    that vanished), and a mangled ``--repo`` (a shell that stripped the
    backslashes off ``C:\\projects\\...`` → ``C:projects...``, an invalid
    drive-relative path). Both used to crash the whole CLI with WinError 267.

    We degrade rather than silently retry in the process cwd: for ``repo_root``
    that would resolve a bad ``--repo`` to whatever repo navig happens to sit in
    and operate on the WRONG one. A failed result instead surfaces as a clean
    "not inside a git repository" error, or a graceful skip at each caller.

    A timeout kills the process TREE, not just ``git``. Several git verbs do their
    real work in a child (``worktree add`` checks out via a child ``git``; a ``!``
    alias runs a shell), and ``subprocess.run(timeout=)`` kills only the pid it
    holds — so a timed-out ``worktree add`` reported failure while its orphaned
    child kept writing the checkout to completion, and left git's "initializing"
    lock behind for ``repo remove`` to trip over. Same class as the shell-spawn
    orphan (``navig.core.aio_subprocess``); same helper.
    """
    if cwd is None or not os.path.isdir(cwd):
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=125,
            stdout="",
            stderr=f"cwd is not a directory: {cwd!r}",
        )
    limit = timeout or _GIT_TIMEOUT
    try:
        proc = subprocess.Popen(
            [_GIT_EXE, *args],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",  # git porcelain is UTF-8; locale decoding mojibakes it
            errors="replace",
        )
    except OSError as exc:
        # Defence-in-depth for the microscopic isdir→CreateProcess race and for a
        # path is_dir() accepts but CreateProcess rejects (a broken junction, a
        # freshly-unlinked worktree): a cwd problem must never crash the CLI.
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=125,
            stdout="",
            stderr=f"git {' '.join(args)} failed to start: {exc}",
        )
    try:
        out, err = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        from navig.core.aio_subprocess import terminate_process_tree_sync  # noqa: PLC0415

        terminate_process_tree_sync(proc, grace=5.0)
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=124,
            stdout="",
            stderr=f"git {' '.join(args)} timed out after {limit}s (process tree killed)",
        )
    except OSError as exc:
        # A pipe that broke mid-read. "Never raises" still holds; don't leave the child.
        from navig.core.aio_subprocess import terminate_process_tree_sync  # noqa: PLC0415

        terminate_process_tree_sync(proc, grace=5.0)
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=125,
            stdout="",
            stderr=f"git {' '.join(args)} failed while running: {exc}",
        )
    return subprocess.CompletedProcess(
        args=["git", *args], returncode=proc.returncode, stdout=out, stderr=err
    )


def repo_root(cwd: Path | None = None) -> Path | None:
    """The MAIN working tree's root, even when ``cwd`` is inside a linked worktree.

    ``rev-parse --show-toplevel`` answers the worktree's OWN root from inside one, and
    every ``navig repo`` verb keys on the main tree's ``.dev/`` — its worktrees, its
    ``agent.lock``, its orphan pile. Anchored on the worktree, ``navig repo new b`` run
    from ``.dev/worktrees/a`` created ``.dev/worktrees/a/.dev/worktrees/b``: a worktree
    nested inside a worktree, invisible to ``navig repo stale`` at the main root, outside
    the lock's reach, and left behind when ``a`` is removed. ``--git-common-dir`` is the
    main repository's ``.git`` from anywhere; its parent is the main tree.

    The fallback keeps the old answer for shapes where the common dir is not a plain
    ``.git`` directory (a submodule's ``.git`` file points into the superproject's
    ``modules/``, and ``--path-format`` needs git 2.31+). The orphan classifier calls
    ``--show-toplevel`` directly on purpose — it WANTS the dead-vs-live distinction.
    """
    start = cwd or Path.cwd()
    res = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], start)
    if res.returncode == 0:
        common = Path(res.stdout.strip())
        if common.name == ".git" and common.is_dir():
            return common.parent
    res = _git(["rev-parse", "--show-toplevel"], start)
    if res.returncode != 0:
        return None
    return Path(res.stdout.strip())


# Env hints consulted only when the process cwd is NOT inside a git repo. A
# launched ``navig.exe`` does not always inherit the shell's directory: on
# Windows, PowerShell's Set-Location / Push-Location moves the *shell* location
# but leaves ``[Environment]::CurrentDirectory`` (what a child process inherits)
# untouched, and navig may be spawned from a daemon/workspace dir instead. An
# agent driving these commands from a subshell can point them at the repo via
# either var — Claude Code exports CLAUDE_PROJECT_DIR into tool/hook envs.
_REPO_ENV_HINTS = ("NAVIG_REPO", "CLAUDE_PROJECT_DIR")


def invocation_cwd() -> Path:
    """The directory the operator actually ran ``navig`` from.

    ``main.py`` chdir's into the active space before any command runs, stashing
    the real invocation directory in ``NAVIG_INVOCATION_CWD`` first. Falls back
    to the process cwd when the variable is absent (a direct ``repo_app`` call
    in tests, or an embedding caller).

    Kept as a re-export so existing importers (``commands/sync.py``) keep working;
    the canonical implementation is :func:`navig.platform.paths.invocation_cwd`.
    """
    from navig.platform.paths import invocation_cwd as _canonical  # noqa: PLC0415

    return _canonical()


def resolve_repo_root(repo: str | None = None) -> Path | None:
    """Resolve the target repo root, robust to an unreliable process cwd.

    Precedence:

    1. an explicit ``--repo`` path (the operator said so — if it is not a repo
       that is an error, never a reason to guess elsewhere). A RELATIVE one is
       resolved against the invocation dir, for the same reason as step 2;
    2. the directory the CLI was INVOKED from, when it is inside a git repo;
    3. the process cwd, when it is inside a git repo;
    4. the ``NAVIG_REPO`` / ``CLAUDE_PROJECT_DIR`` env hints, in that order.

    Returns None only when none of these lands inside a git repo.

    ⚠ Step 2 is not redundant with step 3, and leaving it out was a live bug.
    ``main.py`` chdir's to the ACTIVE SPACE during startup, so by the time a
    command runs, "the process cwd" is the space — not where the operator is
    standing. With a space that is not a repo (the default
    ``~/.navig-os/workspaces/my-workspace``), every ``navig repo`` command
    answered "Not inside a git repository" while the operator stood in one, and
    named the space as what it tried. With a space that IS a repo it is worse:
    the command silently operates on the SPACE's repo — precisely the
    "operator standing in repo B" case this precedence exists to prevent.
    ``main.py`` records the pre-chdir directory in ``NAVIG_INVOCATION_CWD``.
    """
    if repo:
        given = Path(repo)
        # A relative --repo means "relative to where I am typing" — the
        # invocation dir, not the space. Resolving it against the process cwd
        # was the same trap one line down, left behind when that was fixed:
        # `navig repo lock --repo .` still answered "Not inside a git
        # repository. tried ." to an operator standing in the repo.
        return repo_root(given if given.is_absolute() else invocation_cwd() / given)
    if (root := repo_root(invocation_cwd())) is not None:
        return root
    root = repo_root()  # process cwd (the active space, once main.py has chdir'd)
    if root is not None:
        return root
    for name in _REPO_ENV_HINTS:
        hint = os.environ.get(name)
        if hint and (found := repo_root(Path(hint))) is not None:
            return found
    return None


def _linked_worktree_root(cwd: Path) -> Path | None:
    """The worktree's own root when ``cwd`` is inside a LINKED worktree; None in the main tree.

    A linked worktree's ``--git-dir`` is ``<main>/.git/worktrees/<name>``, distinct from the
    shared ``--git-common-dir``; in the main checkout the two are the same directory.
    """
    res = _git(["rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir"], cwd)
    if res.returncode != 0:
        return None
    lines = res.stdout.splitlines()
    if len(lines) != 3:
        return None
    top, git_dir, common = (Path(p) for p in lines)
    if os.path.normcase(str(git_dir.resolve())) == os.path.normcase(str(common.resolve())):
        return None
    return top


def _is_within(child: Path, parent: Path) -> bool:
    """Case-insensitive containment check (Windows-safe)."""
    c = os.path.normcase(str(child.resolve()))
    p = os.path.normcase(str(parent.resolve()))
    return c == p or c.startswith(p + os.sep)


def _display_path(path: Path | str, root: Path) -> str:
    """Root-relative path for tables (keeps columns narrow); absolute otherwise."""
    p = Path(path)
    try:
        rel = p.resolve().relative_to(root.resolve())
        return str(rel)
    except ValueError:
        return str(p)


@overload
def list_worktrees(root: Path, *, strict: Literal[False] = False) -> list[dict]: ...
@overload
def list_worktrees(root: Path, *, strict: Literal[True]) -> list[dict] | None: ...
def list_worktrees(root: Path, *, strict: bool = False) -> list[dict] | None:
    """All worktrees of the repo, parsed from ``git worktree list --porcelain``.

    Each entry: ``path`` (Path), ``head`` (sha), ``branch`` (short name or
    None when detached), ``is_primary`` (the main checkout), ``is_sibling``
    (lives outside the primary checkout — forbidden by house rules), ``locked``
    (the lock reason — ``""`` for a lock with no reason — or None when unlocked).

    A failed listing (timeout 124, start failure 125, any non-zero exit) returns ``[]``
    — or ``None`` with *strict*, for callers where "absent" must not be inferred from
    "could not ask" (a removal deciding whether git unregistered a worktree).
    """
    res = _git(["worktree", "list", "--porcelain"], root)
    if res.returncode != 0:
        return None if strict else []
    worktrees: list[dict] = []
    current: dict = {}
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            if current:
                worktrees.append(current)
            current = {"path": Path(line[len("worktree ") :].strip())}
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            current["branch"] = ref.removeprefix("refs/heads/")
        elif line.strip() == "detached":
            current["branch"] = None
        elif line == "locked" or line.startswith("locked "):
            current["locked"] = line[len("locked") :].strip()
    if current:
        worktrees.append(current)
    for wt in worktrees:
        wt.setdefault("branch", None)
        wt.setdefault("locked", None)
        wt["is_primary"] = _is_within(wt["path"], root) and _is_within(root, wt["path"])
        wt["is_sibling"] = not wt["is_primary"] and not _is_within(wt["path"], root)
        wt["label"] = (
            wt["path"].name if not wt["is_primary"] else f"{wt['path'].name} (main checkout)"
        )
    return worktrees


def _relative_age(mtime: float, now: float) -> str:
    """Coarse human age (``3d ago``) from a mtime — no git call needed."""
    secs = max(0.0, now - mtime)
    for label, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{int(secs // size)}{label} ago"
    return "just now"


def orphan_worktree_dirs(root: Path, registered: list[dict] | None = None) -> list[dict]:
    """Physical dirs under ``.dev/worktrees/`` that git no longer tracks.

    On Windows ``git worktree remove`` frequently cannot delete the physical
    folder (a live process — antivirus, a file watcher, the navig daemon —
    holds a handle), so git unregisters the worktree but the directory is left
    behind. These are invisible to ``git worktree list`` — and therefore to the
    rest of ``stale`` — yet each can be a full multi-thousand-file checkout, so
    the pile silently grows across parallel sessions. ``navig repo prune``
    removes them.

    One entry per orphan: ``path``, ``name``, ``entries`` (count of top-level
    items — a full checkout has ~15, an empty shell 0; this is the honest disk
    signal, since ``git worktree remove`` often strips the ``.git`` marker but
    leaves a heavy ``core/``/``apps/`` tree behind), ``checkout`` (still has a
    ``.git`` marker), ``age`` (relative, from the folder mtime — git plumbing is
    unreliable on a dangling worktree). Registered worktree dirs are excluded.
    Sorted by name.
    """
    base = root / WORKTREES_RELDIR
    if not base.is_dir():
        return []
    if registered is None:
        registered = list_worktrees(root)
    reg = {os.path.normcase(str(Path(wt["path"]).resolve())) for wt in registered}
    now = datetime.now().timestamp()
    orphans: list[dict] = []
    try:
        children = sorted((p for p in base.iterdir() if p.is_dir()), key=lambda p: p.name)
    except OSError:
        return []
    for child in children:
        try:
            if os.path.normcase(str(child.resolve())) in reg:
                continue
            mtime = child.stat().st_mtime
            with os.scandir(child) as it:  # one syscall; NOT a recursive walk
                entries = sum(1 for _ in it)
        except OSError:
            continue
        orphans.append(
            {
                "path": str(child),
                "name": child.name,
                "entries": entries,
                "checkout": (child / ".git").exists(),
                "age": _relative_age(mtime, now),
            }
        )
    return orphans


def _orphan_kind(od: dict) -> str:
    """Rich-styled honesty label for an orphan dir, from its top-level entry count."""
    n = od.get("entries", 0)
    if n == 0:
        return "[dim]empty[/dim]"
    if n > 3:
        return f"[yellow]checkout (~{n} top-level)[/yellow]"
    return "[dim]leftover[/dim]"


def dirty_ref(wt_path: Path) -> tuple[str | None, bool]:
    """Capture a worktree's uncommitted state without touching anything.

    Returns ``(commit_ish_or_None, is_dirty)``. ``git stash create`` writes
    a dangling commit of the tracked dirty state (staged + unstaged) and
    leaves the working tree untouched; untracked files are not captured.
    """
    status = _git(["status", "--porcelain"], wt_path)
    is_dirty = bool(status.stdout.strip()) if status.returncode == 0 else False
    if not is_dirty:
        return None, False
    created = _git(["stash", "create"], wt_path)
    sha = created.stdout.strip() if created.returncode == 0 else ""
    return (sha or None), True


def pair_conflicts(root: Path, ref_a: str, ref_b: str) -> dict:
    """Simulate merging ``ref_a`` + ``ref_b`` in memory; report conflicts.

    Returns ``{"status": "clean"|"conflict"|"no-base"|"error", "files": [...]}``.
    """
    base = _git(["merge-base", ref_a, ref_b], root)
    if base.returncode != 0:
        return {"status": "no-base", "files": []}
    res = _git(
        ["merge-tree", "--write-tree", "--name-only", "--no-messages", ref_a, ref_b],
        root,
    )
    if res.returncode == 0:
        return {"status": "clean", "files": []}
    if res.returncode == 1:
        lines = [ln.strip() for ln in res.stdout.splitlines()[1:] if ln.strip()]
        # de-dupe, preserve order
        files = list(dict.fromkeys(lines))
        return {"status": "conflict", "files": files}
    return {"status": "error", "files": [], "detail": res.stderr.strip()[:300]}


def collect_conflicts(root: Path, include_dirty: bool = True) -> dict:
    """Pairwise merge simulation across all worktrees (optionally + dirty state).

    Two reductions drop work whose answer nobody can act on:

    * a pair whose sides are BOTH ancestors of the default branch has nothing left to
      merge: a pairwise ``merge-tree`` could still report a conflict between the two old
      tips, but the default branch already holds its resolution. So its ``git merge-tree`` never runs. Measured 2026-10-20 on
      this box (104 worktrees): ~5,300 per-pair subprocesses, over 9 minutes, and four
      sessions running it at once, so nobody could get a verdict;
    * two sides at the same commit are trivially clean.

    Squashed merges are deliberately NOT counted as "in default": ``--is-ancestor``
    returns false for them, so those pairs still merge — a false skip there would hide
    a real conflict, which is worse than a slow radar. The same conservatism covers
    dirty sides, whose ref is a ``stash create`` sha (never an ancestor).

    Surviving pairs run through a bounded pool; each is its own subprocess, so the
    concurrency mirrors ``navig.plugins.interpreters``. Result order is unchanged, and
    every pair still appears in ``pairs`` (a pruned one with a ``note``).

    How much that saves depends on the tree, and the honest limit is measured: on this
    box nearly every side is UNMERGED, so almost no pair is prunable, and a full run
    still exceeded 15 minutes while 12 other sessions' gates shared the machine. The
    pool bounds the cost of a pair, not the number of pairs — the remaining lever is
    scope (comparing only recently-touched worktrees, say), which is a product decision
    rather than a trick the radar can apply silently: a radar that quietly stops
    comparing half the tree is worse than a slow one.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: PLC0415

    worktrees = list_worktrees(root)
    sides: list[dict] = []
    for wt in worktrees:
        ref = wt["branch"] or wt.get("head")
        if not ref:
            continue
        entry = {**wt, "ref": ref, "dirty": False}
        if include_dirty:
            sha, is_dirty = dirty_ref(wt["path"])
            entry["dirty"] = is_dirty
            if sha:
                entry["ref"] = sha  # branch tip + uncommitted tracked changes
        sides.append(entry)

    default = default_branch(root)
    in_default: dict[str, bool] = {}

    def _is_in_default(ref: str) -> bool:
        if ref not in in_default:
            res = _git(["merge-base", "--is-ancestor", ref, default], root)
            in_default[ref] = res.returncode == 0
        return in_default[ref]

    # Plan first, then simulate only what needs simulating — the plan is what makes the
    # cost visible (``simulated`` / ``pruned`` land in the JSON).
    slots: list[tuple[dict, dict, str | None]] = []
    for a, b in combinations(sides, 2):
        if a["ref"] == b["ref"]:
            slots.append((a, b, "same commit"))
        elif _is_in_default(a["ref"]) and _is_in_default(b["ref"]):
            slots.append((a, b, f"both already in {default}"))
        else:
            slots.append((a, b, None))

    results: dict[int, dict] = {}
    todo = [(i, a, b) for i, (a, b, note) in enumerate(slots) if note is None]
    if todo:
        max_workers = min(8, len(todo))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(pair_conflicts, root, a["ref"], b["ref"]): i for i, a, b in todo
            }
            for future in as_completed(futures):
                results[futures[future]] = future.result()

    pairs = []
    for i, (a, b, note) in enumerate(slots):
        result = {"status": "clean", "files": [], "note": note} if note else results[i]
        pairs.append(
            {
                "a": a["label"],
                "b": b["label"],
                "branch_a": (a["branch"] or "detached") + (" +dirty" if a["dirty"] else ""),
                "branch_b": (b["branch"] or "detached") + (" +dirty" if b["dirty"] else ""),
                **result,
            }
        )
    return {
        "worktrees": _wt_json(worktrees),
        "pairs": pairs,
        "simulated": len(todo),
        "pruned": {
            "same_commit": sum(1 for _, _, note in slots if note == "same commit"),
            "in_default": sum(
                1 for _, _, note in slots if note is not None and note != "same commit"
            ),
        },
    }



def default_branch(root: Path) -> str:
    """The repo's default branch (origin/HEAD), falling back to ``main``."""
    res = _git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip().split("/", 1)[-1]
    return "main"


def merge_base_ref(root: Path, default: str) -> str:
    """The ref "merged into main" is judged against — the REMOTE default when one exists.

    ``collect_stale`` judged against the LOCAL default branch, and in a shared
    checkout that is precisely the ref that goes stale: measured twice in one
    week, local ``main`` sat 5 and then 107 PRs behind ``origin/main`` while
    agents merged through GitHub. Against a stale base every recently merged
    branch reads as "not merged" — harmless for a report, and fatal for the
    sweep built on it, which would keep debris forever. Merges land on the
    remote ref, so it is the only honest base. Falls back to the local branch
    when there is no remote at all (a fresh ``git init``).
    """
    remote = f"origin/{default}"
    res = _git(["rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}"], root)
    return remote if res.returncode == 0 else default


#: A worktree this many commits behind the default branch has missed days of merges —
#: on this repo main moves ~20 commits a day — and should rebase before any more work
#: lands on it. Above it the stale report and the session briefing say so.
WORKTREE_BEHIND_WARN = 50


#: A worktree whose branch was created this long ago and has NEVER received a commit is
#: unused, whatever the behind-count says. Behind-count alone misses this during a quiet
#: week: main may move only 30 commits in 14 days, and a worktree someone created and
#: never touched reads as "fresh" the whole time.
WORKTREE_UNUSED_DAYS = 14


def branch_never_committed(root: Path, name: str) -> tuple[bool, float | None]:
    """``(True, created_at)`` when the branch's reflog holds exactly its creation entry —
    no commit, rebase, reset or merge has ever moved it — else ``(False, None)``.

    The reflog is the only record of "was this branch ever worked on"; refs alone cannot
    tell a never-used branch from one whose commits were fast-forwarded into main. An
    EMPTY reflog (expired, or the branch was made by a path that wrote none) is unknown,
    and unknown must not read as "never committed" — measured: an eight-week-old finished
    worktree had zero reflog entries.

    ``created_at`` is the reflog ENTRY's time, read from the ``%gd`` selector
    (``refs/heads/x@{<unix>}`` under ``--date=unix``) — not ``%cd``, which is the
    referenced commit's date: a branch cut today from a six-month-old base would read as
    "never worked (180d)".
    """
    res = _git(
        ["reflog", "show", "--date=unix", "--format=%gd|%gs", f"refs/heads/{name}"], root
    )
    if res.returncode != 0:
        return False, None
    entries = [ln for ln in (res.stdout or "").splitlines() if ln.strip()]
    if len(entries) != 1:
        return False, None
    sel, subject = (entries[0].split("|", 1) + [""])[:2]
    if not subject.startswith("branch: Created"):
        return False, None
    # The creation time is the reflog ENTRY's own time, carried in the dated selector
    # (``feat/x@{<unix>}`` under --date=unix). ``%cd`` is the committer date of the commit
    # the branch was cut from — weeks old in a quiet repo, which made a minutes-old
    # worktree look abandoned to `repo sweep`.
    sel = sel.strip()
    if not (sel.endswith("}") and "@{" in sel):
        return True, None
    try:
        return True, float(sel[sel.rindex("@{") + 2 : -1])
    except ValueError:
        return True, None


def worktree_last_moved(path: Path) -> float | None:
    """Unix time of the newest entry in the worktree's OWN HEAD reflog, or ``None``.

    Every checkout, pull, reset and commit in that worktree writes one, so it is the
    closest thing git records to "someone was working here". ``None`` (no reflog, git
    failed) is unknown — a caller must treat it as possibly-in-use, never as idle.
    """
    res = _git(["reflog", "-1", "--date=unix", "--format=%gd"], Path(path))
    sel = (res.stdout or "").strip() if res.returncode == 0 else ""
    if not (sel.endswith("}") and "@{" in sel):
        return None
    try:
        return float(sel[sel.rindex("@{") + 2 : -1])
    except ValueError:
        return None


#: How long git's "initializing" worktree lock must have stood before ``stale`` reads it
#: as an add that DIED. A `worktree add` holds that very lock for its whole checkout
#: (budgeted at ``_GIT_CHECKOUT_TIMEOUT``), so a fresh one is an add still running —
#: calling it dead hands another session a ``--force`` remove of a live checkout.
DEAD_ADD_GRACE_MINUTES = 10


def worktree_lock_age_minutes(path: Path, now: float | None = None) -> float | None:
    """Minutes since git wrote *path*'s worktree lock file, or ``None`` when unknown.

    The lock lives in the worktree's admin dir, named by the ``gitdir:`` line of its
    ``.git`` file. Anything unreadable is unknown, never "old".
    """
    wt = Path(path)
    try:
        text = (wt / ".git").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text[len("gitdir:") :].strip())
    if not gitdir.is_absolute():
        gitdir = wt / gitdir
    try:
        mtime = (gitdir / "locked").stat().st_mtime
    except OSError:
        return None
    return ((now if now is not None else time.time()) - mtime) / 60


def add_looks_dead(path: Path) -> bool:
    """True only when an "initializing" lock is PROVABLY not a running ``worktree add``:
    it has stood for ``DEAD_ADD_GRACE_MINUTES`` and nothing is running from the worktree.
    Unknown age is not proof — the caller reports the lock, not a death."""
    age = worktree_lock_age_minutes(path)
    if age is None or age < DEAD_ADD_GRACE_MINUTES:
        return False
    return not live_processes_in(Path(path))


def _idle_verdict(path: Path, what: str, not_before: float | None = None) -> str | None:
    """``None`` (removable) once the worktree's HEAD has not moved for ``LOCK_TTL_MINUTES``,
    else why it is kept. Used where the behind-count caution does not apply — the worktree
    is provably not fresh — but a live session may still be sitting in it.

    *not_before* starts the idle window no earlier than an event git's reflog cannot see —
    a PR merged on GitHub just now over a commit made hours ago is not hours idle.
    """
    moved = worktree_last_moved(path)
    if moved is None:
        return f"{what}; cannot tell when it was last used — remove by hand if finished"
    if not_before is not None:
        moved = max(moved, not_before)
    idle_min = (time.time() - moved) / 60
    if idle_min < LOCK_TTL_MINUTES:
        return (
            f"{what}, used {idle_min:.0f} min ago — a session may still be in it; "
            f"removable after {LOCK_TTL_MINUTES} idle min"
        )
    return None


def worktree_behind(root: Path, head_sha: str | None, base: str) -> int | None:
    """Commits on *base* that the worktree at *head_sha* has never seen.

    ``rev-list --count merge-base(head, base)..base``. ``None`` when it cannot be
    computed (no sha, no merge base) — the caller must show "?" rather than 0, because
    "0 behind" is a claim and this would be a guess.
    """
    if not head_sha:
        return None
    mb = _git(["merge-base", head_sha, base], root)
    if mb.returncode != 0 or not mb.stdout.strip():
        return None
    cnt = _git(["rev-list", "--count", f"{mb.stdout.strip()}..{base}"], root)
    if cnt.returncode != 0 or not cnt.stdout.strip().isdigit():
        return None
    return int(cnt.stdout.strip())


def collect_stale(root: Path) -> dict:
    """Stale-work report: worktrees, unmerged branches, stashes, lock state."""
    default = default_branch(root)
    base = merge_base_ref(root, default)
    worktrees = list_worktrees(root)
    wt_branches = {wt["branch"] for wt in worktrees if wt["branch"]}
    extra_wts = []
    for wt in worktrees:
        if wt["is_primary"]:
            continue
        _sha, is_dirty = dirty_ref(wt["path"])
        age = _git(["log", "-1", "--format=%cr"], wt["path"])
        never_committed, created_at = (
            branch_never_committed(root, wt["branch"]) if wt.get("branch") else (False, None)
        )
        age_days = (
            round((time.time() - created_at) / 86400, 1)
            if never_committed and created_at else None
        )
        extra_wts.append(
            {
                "path": str(wt["path"]),
                "branch": wt["branch"],
                "dirty": is_dirty,
                "last_commit": age.stdout.strip() if age.returncode == 0 else "?",
                # How many commits on the default branch this worktree's base does not have.
                # "Last commit 5 days ago" says when someone last touched it; this says how
                # much of main it has never seen — including every safety fix merged since.
                # Measured 2026-09-19: two worktrees sat 900 and 1,178 commits behind, still
                # running the pre-#1447/#1459 scripts that killed other sessions' processes.
                # ⚠ Not dirty_ref's sha: that is a `stash create` commit, produced only when
                # the tree is dirty — a clean worktree gets None and would show "?". The
                # porcelain listing already carries the real HEAD.
                "behind": worktree_behind(root, wt.get("head"), base),
                # Whether this worktree's branch has ever received a commit. "Last commit
                # 5 days ago" is the branch's TIP date — for a never-worked branch that is
                # when it was cut from main, which reads as recent activity. The reflog is
                # the only record of "was this ever worked on": a branch with only its
                # creation entry, cut weeks ago, is an unused worktree even in a quiet week
                # when behind-count stays low. Surfaced so `stale` shows it without a sweep.
                "never_committed": never_committed,
                "age_days": age_days,
                # A worktree on the DEFAULT branch blocks the main checkout from ever
                # checking it out — `gh pr merge --delete-branch` inside a worktree leaves
                # one behind. `navig repo sweep --yes` removes it when clean.
                "holds_default": wt["branch"] == default,
                "sibling": wt["is_sibling"],
                "locked": wt.get("locked"),
                # git locks a worktree "initializing" for the length of `worktree add` and
                # clears it on the way out; one still wearing it long after, with nothing
                # running from it, belongs to an add that DIED (killed at a timeout, a
                # crashed session) - a partial checkout that `git worktree list` shows as
                # a normal worktree. A fresh one may be an add still checking out, so it
                # is reported as a lock and never handed the --force remove.
                "dead_add": (
                    wt.get("locked") == "initializing" and add_looks_dead(wt["path"])
                ),
            }
        )

    # The PRIMARY checkout is skipped by the loop above (it is not leftover work to
    # clean), and that skip is the hole this closes: a session reads files out of THIS
    # tree, so a `fix/…` branch sitting hundreds of commits behind origin/main reports
    # modules as missing. Measured 2026-10-26: the checkout was on
    # `fix/live-decider-doctor-msstore`, 219 commits behind, while a session listed that
    # tree's files as if they were current. `base` is already `origin/main`
    # (see merge_base_ref), so `behind` counts what this checkout has never seen.
    primary = next((wt for wt in worktrees if wt["is_primary"]), None)
    main_checkout = None
    if primary:
        # `dirty_ref` would `stash create` a dangling commit of every dirty file just to
        # learn a boolean — on a 248-file tree, for a flag. `status` alone answers it.
        status = _git(["status", "--porcelain"], primary["path"])
        main_checkout = {
            "path": str(primary["path"]),
            "branch": primary["branch"],
            "behind": worktree_behind(root, primary.get("head"), base),
            "on_default": bool(primary["branch"]) and primary["branch"] == default,
            "dirty": bool(status.stdout.strip()) if status.returncode == 0 else False,
        }

    branches: list[dict] = []
    res = _git(
        [
            "branch",
            "--no-merged",
            base,
            "--format=%(refname:short)|%(upstream:short)|%(upstream:track)",
        ],
        root,
    )
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            name, upstream, track = (line.split("|") + ["", ""])[:3]
            ahead = _git(["rev-list", "--count", f"{base}..{name}"], root)
            branches.append(
                {
                    "name": name,
                    "ahead": int(ahead.stdout.strip() or 0) if ahead.returncode == 0 else None,
                    "upstream": upstream or None,
                    "upstream_gone": "gone" in track,
                    "in_worktree": name in wt_branches,
                    # A changelog fragment is the cheapest honest signal that a branch
                    # carries USER-FACING work: every merged change leaves one, so an
                    # unmerged branch holding one is a release note nobody can read yet.
                    # "3 ahead" says nothing about what; "1 fragment" says it matters.
                    "fragments": branch_fragments(root, base, name),
                }
            )

    stashes: list[str] = []
    res = _git(["stash", "list", "--format=%gd · %cr · %gs"], root)
    if res.returncode == 0:
        stashes = [ln for ln in res.stdout.splitlines() if ln.strip()]

    return {
        "default_branch": default,
        "base_ref": base,
        "worktrees": extra_wts,
        "orphan_dirs": orphan_worktree_dirs(root, worktrees),
        "unmerged_branches": branches,
        "stashes": stashes,
        "main_checkout": main_checkout,
        "lock": read_lock(root),
    }


def branch_fragments(root: Path, base: str, branch: str) -> int:
    """Changelog fragments *branch* adds over its merge-base with *base*.

    Three-dot, added-only, scoped to ``core/changelog.d/``: fragments that main already
    holds (or that the branch deleted by assembling them) are not the branch's work. A
    failed diff (no such ref, no git) counts as none — this is a hint, never a gate.

    A fragment already present in *base*'s CURRENT tree is not waiting either: a squash
    merge copies it onto main while the local branch stays ``--no-merged``, and the
    three-dot diff (against the merge base) would still count it as unlanded work.
    """
    res = _git(
        ["diff", "--name-only", "--diff-filter=A", f"{base}...{branch}", "--", "core/changelog.d/"],
        root,
    )
    if res.returncode != 0:
        return 0
    on_base_res = _git(["ls-tree", "-r", "--name-only", base, "--", "core/changelog.d/"], root)
    on_base = (
        {ln.strip() for ln in on_base_res.stdout.splitlines() if ln.strip()}
        if on_base_res.returncode == 0 else set()
    )
    return sum(
        1
        for ln in res.stdout.splitlines()
        if ln.strip() and not ln.strip().endswith("/README.md") and ln.strip() not in on_base
    )


def _wt_json(worktrees: list[dict]) -> list[dict]:
    return [
        {
            "path": str(wt["path"]),
            "branch": wt["branch"],
            "primary": wt["is_primary"],
            "sibling": wt["is_sibling"],
        }
        for wt in worktrees
    ]


# ── agent lock ───────────────────────────────────────────────────────────────


def lock_path(root: Path) -> Path:
    return root / LOCK_RELPATH


def read_lock(root: Path) -> dict | None:
    """The parsed lock file, or None when absent/corrupt."""
    try:
        return json.loads(lock_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def current_session_id() -> str | None:
    """This Claude Code session's id, as the lock file records it.

    The agent-lock hook takes ``session_id`` from Claude Code's hook payload;
    the CLI has no payload, but the same id is exported into the tool
    environment. Any other caller — a human shell, CI, cron — has no session and
    gets None, which keeps them on the strict ``--force`` path.

    Claude Code versions differ in the variable they export
    (``CLAUDE_CODE_SESSION_ID`` or ``CLAUDE_SESSION_ID``, the same pair
    ``navig.core.host_lock`` accepts), so both are read.
    """
    for var in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID"):
        value = os.environ.get(var)
        if value:
            return value
    return None


def lock_is_ours(lock: dict | None) -> bool:
    """True when *lock* was claimed by THIS session.

    Releasing your own lock must not require ``--force``. Keying only on
    freshness meant the commonest release — you claimed it, you finished, the
    protocol asks you to leave nothing held — pushed the operator to ``--force``,
    the one flag whose entire purpose is overriding ANOTHER agent's live claim.
    Making the dangerous flag part of the routine path is how a foreign lock
    eventually gets destroyed, which is the failure the guard exists to prevent.
    """
    if not lock:
        return False
    ours = current_session_id()
    return bool(ours) and str(lock.get("session_id") or "") == ours


def lock_state(lock: dict | None, now: datetime | None = None) -> dict:
    """Classify a lock: ``{"state": "free"|"held"|"stale", "age_minutes": float|None, ...}``."""
    if not lock:
        return {"state": "free", "age_minutes": None}
    now = now or datetime.now(timezone.utc)
    try:
        updated = datetime.fromisoformat(lock.get("updated_at", ""))
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        age = (now - updated).total_seconds() / 60
    except ValueError:
        return {"state": "stale", "age_minutes": None, **_lock_meta(lock)}
    state = "stale" if age > LOCK_TTL_MINUTES else "held"
    return {"state": state, "age_minutes": round(age, 1), **_lock_meta(lock)}


def _lock_meta(lock: dict) -> dict:
    return {
        "session": str(lock.get("session_id", "?"))[:8],
        "branch": lock.get("branch"),
    }


# ── CLI commands ─────────────────────────────────────────────────────────────


def _resolution_hint(repo: str | None) -> str:
    """Name the path actually tried — never echo the flag back at the operator.

    "tried . — pass --repo <path>" was the whole message for someone who had
    just passed --repo, and a bare "." tells them nothing about where it went.
    """
    here = invocation_cwd()
    if repo:
        given = Path(repo)
        if given.is_absolute():
            return f"tried {given} — not a git repository (nor inside one)."
        return (
            f"tried {repo!r} → {here / given} (relative to where you ran navig) "
            "— not a git repository. Pass an absolute path, or set NAVIG_REPO / "
            "CLAUDE_PROJECT_DIR."
        )
    return (
        f"tried {here}, then {Path.cwd()} — neither is inside a git repository. "
        "Pass --repo <path>, or set NAVIG_REPO / CLAUDE_PROJECT_DIR."
    )


def _require_root(repo: str | None = None) -> Path:
    root = resolve_repo_root(repo)
    if root is None:
        from navig import console_helper as ch

        ch.error("Not inside a git repository.", _resolution_hint(repo))
        raise typer.Exit(1)
    return root


@repo_app.command("maintain")
def maintain_cmd(
    paths: list[str] = typer.Argument(None, help="Repositories (default: current directory)."),
    apply: bool = typer.Option(False, "--apply", help="Do it (default: report only)."),
    copy_to: str = typer.Option(
        None, "--copy-to", help="Second place for the bundle: a folder or host:path (ssh)."
    ),
    dest: str = typer.Option(None, "--dest", help="Bundle folder (default: navig backups/git)."),
    keep: int = typer.Option(4, "--keep", min=1, help="Bundles kept per repository."),
    local_only: bool = typer.Option(
        False, "--local-only", help="Compact even without a --copy-to copy."
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Bundle a repository, verify and copy the bundle, then compact it safely.

    Exit 0 all good, 1 failed or in use, 2 bundle made but the copy failed.
    """
    from rich.markup import escape

    from navig import console_helper as ch
    from navig import repo_maintain
    from navig.platform.paths import config_dir, resolve_user_path

    folder = Path(resolve_user_path(dest)) if dest else config_dir() / "backups" / "git"
    if copy_to and not repo_maintain._REMOTE.match(copy_to):
        copy_to = str(resolve_user_path(copy_to))
    targets = [Path(resolve_user_path(p)) for p in paths] if paths else [_require_root(None)]
    # One repository failing never stops the next.
    results = [
        repo_maintain.maintain(
            target, apply=apply, dest=folder, copy_to=copy_to, keep=keep, local_only=local_only
        )
        for target in targets
    ]
    if json_out:
        typer.echo(json.dumps({"applied": apply, "repos": results}, indent=2))
    else:
        table = ch.Table(box=None, show_header=True, padding=(0, 2))
        for name in ("Repository", "Status", "Refs", "Size"):
            table.add_column(name, no_wrap=True)
        table.add_column("Notes")
        for item in results:
            info = item.get("report") or {}
            notes = list(item["notes"])
            if not apply and info.get("busy"):
                notes += [f"in use: {reason}" for reason in info["busy"]]
            if item.get("copy"):
                notes.append(f"copy verified: {item['copy']}")
            elif item.get("bundle"):
                notes.append(f"bundle: {item['bundle']}")
            table.add_row(
                escape(item.get("name") or item["path"]),
                item["status"],
                str(info.get("refs", "-")),
                f"{info['size_kib'] / 1024:.1f} MiB" if info.get("size_kib") is not None else "-",
                escape("; ".join(notes)),
            )
        ch.console.print(table)
        if not apply:
            ch.info("report only - add --apply --copy-to <folder or host:path>")
    code = 1 if any(r["code"] == 1 for r in results) else max(r["code"] for r in results)
    if code:
        raise typer.Exit(code)


@repo_app.command("conflicts")
def conflicts_cmd(
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
    include_dirty: bool = typer.Option(
        True,
        "--dirty/--no-dirty",
        help="Include each worktree's uncommitted (tracked) changes in the simulation",
    ),
) -> None:
    """Simulate merges between every pair of worktrees; list conflicting files.

    Read-only (in-memory ``git merge-tree``). Exit code 2 when any pair
    conflicts — same convention as clash — so scripts and hooks can gate on it.
    Exit code 3 when a pair's simulation itself failed (e.g. a git without
    ``merge-tree --write-tree``): the radar did not run, so it is not "clean".
    """
    root = _require_root(repo)
    data = collect_conflicts(root, include_dirty=include_dirty)
    any_conflict = any(p["status"] == "conflict" for p in data["pairs"])
    errored = [p for p in data["pairs"] if p["status"] == "error"]
    exit_code = 2 if any_conflict else 3 if errored else 0

    if json_out:
        typer.echo(json.dumps(data, indent=2))
        raise typer.Exit(exit_code)

    from navig import console_helper as ch

    if len(data["worktrees"]) < 2:
        ch.info(
            "Single worktree — nothing to cross-check.",
            "Parallel agents should work in worktrees: "
            "git worktree add .dev/worktrees/<slug> -b <type>/<slug>",
        )
        raise typer.Exit(0)

    table = ch.create_table(
        "Cross-worktree merge simulation",
        [
            {"name": "Pair", "style": "cyan"},
            {"name": "Branches", "style": "white"},
            {"name": "Status", "style": "white"},
            {"name": "Conflicting files", "style": "red"},
        ],
    )
    for p in data["pairs"]:
        if p["status"] == "clean":
            status = "[green]● clean[/green]"
        elif p["status"] == "conflict":
            status = f"[red]✗ {len(p['files'])} conflict(s)[/red]"
        elif p["status"] == "no-base":
            status = "[yellow]no common history[/yellow]"
        else:
            status = "[yellow]error[/yellow]"
        table.add_row(
            f"{p['a']} ↔ {p['b']}",
            f"{p['branch_a']} ↔ {p['branch_b']}",
            status,
            ", ".join(p["files"][:6]) + ("…" if len(p["files"]) > 6 else ""),
        )
    ch.print_table(table)
    if any_conflict:
        ch.warning(
            "Conflicts brewing — coordinate before merge time.",
            "Rebase one side early, or split the overlapping files between agents.",
        )
        raise typer.Exit(2)
    if errored:
        ch.warning(
            f"The merge simulation failed for {len(errored)} pair(s) — not checked.",
            "`git merge-tree --write-tree` needs git 2.38 or newer; see the pairs marked error.",
        )
        raise typer.Exit(3)
    ch.dim("All worktree pairs merge cleanly · re-check anytime with: navig repo conflicts")


def _dirty_paths(porcelain: str) -> list[str]:
    """Tracked paths with uncommitted changes, from ``git status --porcelain -z``.

    NUL-delimited, so a name git would quote (non-ASCII, a tab) arrives raw — the same
    form ``diff --name-only -z`` gives the incoming side, which the collision check
    intersects with. A rename or copy entry ``R  new`` is followed by its source path as
    the next field; both sides matter, because both move on checkout.
    """
    out: list[str] = []
    fields = porcelain.split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        out.append(entry[3:])
        if entry[0] in "RC" or entry[1] in "RC":
            if i < len(fields):
                out.append(fields[i])
            i += 1
    return [p for p in out if p]


def sync_plan(root: Path) -> dict:
    """What `repo sync` would do, and why it may refuse. Pure inspection — no writes.

    Refusals, in order: the lock is held by a LIVE session (its uncommitted work is on
    that branch), an uncommitted file would be **overwritten** by the switch or the
    fast-forward, or the branch carries commits that are not on the remote (switching
    away would strand them).

    The dirty check is deliberately narrow. Refusing on *any* modified file sounds safe
    and is useless in practice: an editor that writes `.vscode/settings.json` on its own
    would block the sync forever, which is how the staleness this command exists to fix
    comes straight back. Git already refuses a checkout that would clobber local work, so
    the only thing worth blocking on is a real collision — a dirty file that the incoming
    commits also touch. Everything else git carries across untouched.
    """
    default = default_branch(root)
    lock = read_lock(root)
    st = lock_state(lock)
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], root).stdout.strip() or "?"
    dirty_res = _git(["status", "--porcelain", "-z", "--untracked-files=no"], root)
    dirty = bool(dirty_res.stdout.strip())

    plan: dict = {
        "root": str(root),
        "branch": branch,
        "default_branch": default,
        "dirty": dirty,
        "lock": st,
        "blocked": None,
        "actions": [],
    }
    if st["state"] == "held" and not lock_is_ours(lock):
        plan["blocked"] = (
            f"the main checkout is locked by session {st.get('session', '?')} on "
            f"{st.get('branch') or '?'} — that agent may be mid-edit"
        )
        return plan
    if dirty:
        changed = _dirty_paths(dirty_res.stdout)
        plan["dirty_files"] = changed
        incoming: set[str] = set()
        unknown = False
        for spec in (f"HEAD..{default}", f"{default}..origin/{default}"):
            res = _git(["diff", "--name-only", "-z", spec], root)
            if res.returncode != 0:
                unknown = True
                continue
            incoming.update(x for x in res.stdout.split("\0") if x)
        collisions = sorted(set(changed) & incoming)
        if collisions:
            shown = ", ".join(collisions[:3])
            more = f" (+{len(collisions) - 3} more)" if len(collisions) > 3 else ""
            plan["blocked"] = (
                f"{shown}{more} would be overwritten — commit or stash before syncing"
            )
            return plan
        if unknown:
            plan["blocked"] = (
                f"{branch} has uncommitted changes and the incoming diff could not be read "
                f"— commit or stash them first"
            )
            return plan
        plan["carried"] = changed
    if branch != default:
        unpushed = _git(["log", "--oneline", f"origin/{branch}..{branch}"], root)
        if unpushed.returncode != 0 or unpushed.stdout.strip():
            n = len([x for x in unpushed.stdout.splitlines() if x.strip()])
            plan["blocked"] = (
                f"{branch} has {n or 'unpushed'} commit(s) not on origin — push or land it first"
            )
            return plan
        plan["actions"].append(f"checkout {default}")
    plan["actions"].append("pull --ff-only")
    return plan


@repo_app.command("sync")
def sync_cmd(
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Say what would happen; change nothing."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Return the MAIN checkout to the default branch and fast-forward it.

    The installed navig runs from the main checkout, so a checkout parked on someone's
    feature branch means every `navig` command is older than `main` — the quiet failure
    this exists to end. It refuses (rather than forcing) whenever switching could cost
    work: a live lock, a dirty tree, or unpushed commits.
    """
    from navig import console_helper as ch

    root = _require_root(repo)
    # Refresh origin/<default> BEFORE planning: the collision check diffs against it, and
    # a stale tracking ref (the normal state this command repairs) hides every commit
    # pushed since the last fetch — the plan would call a colliding dirty file "carried",
    # and a live run would switch branches and then have `pull` abort half-way. Updates
    # remote-tracking refs only; the checkout is untouched, dry run included.
    fetch = _git(["fetch", "origin", default_branch(root)], root, timeout=60)
    fetch_error = (
        None if fetch.returncode == 0
        else (fetch.stderr or "").strip()[:300] or f"git fetch exited {fetch.returncode}"
    )
    plan = sync_plan(root)
    if fetch_error:
        plan["fetch_error"] = fetch_error
        if not json_out:
            ch.warning(
                "Could not refresh origin — the plan uses the last-fetched remote tip.",
                fetch_error,
            )

    if plan["blocked"]:
        if json_out:
            typer.echo(json.dumps({**plan, "synced": False}, indent=2))
            raise typer.Exit(1)
        ch.error(f"Not syncing: {plan['blocked']}")
        raise typer.Exit(1)

    if dry_run:
        if json_out:
            typer.echo(json.dumps({**plan, "synced": False, "dry_run": True}, indent=2))
            return
        ch.info(f"Would run in {root}: " + " · ".join(plan["actions"]))
        return

    default = plan["default_branch"]
    if plan["branch"] != default:
        res = _git(["checkout", default], root, timeout=120)
        if res.returncode != 0:
            ch.error(f"checkout {default} failed", res.stderr.strip()[:300])
            raise typer.Exit(1)
    res = _git(["pull", "--ff-only"], root, timeout=300)
    if res.returncode != 0:
        ch.error("pull --ff-only failed", res.stderr.strip()[:300])
        raise typer.Exit(1)
    head = _git(["log", "--oneline", "-1"], root).stdout.strip()

    if json_out:
        typer.echo(json.dumps({**plan, "synced": True, "head": head}, indent=2))
        return
    ch.success(f"{root.name} on {default} — {head}")


@repo_app.command("stale")
def stale_cmd(
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Report leftover agent work: worktrees, unmerged branches, stashes, lock."""
    root = _require_root(repo)
    data = collect_stale(root)

    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return

    from navig import console_helper as ch

    findings = 0

    # Before the tables: this is the row that matters when someone is about to TRUST a
    # file, and it is not work to clean up — it is a warning about the tree under their
    # hands. The worktrees below are where work should happen instead.
    main_checkout = data.get("main_checkout")
    if main_checkout:
        problems = []
        if not main_checkout.get("on_default"):
            problems.append(
                f"on {main_checkout.get('branch') or 'detached HEAD'}, not {data['default_branch']}"
            )
        behind = main_checkout.get("behind")
        if behind:
            problems.append(f"{behind} commit(s) behind {data['base_ref']}")
        if problems:
            findings += 1
            ch.warning(
                "The main checkout is stale — files read from it are NOT current",
                f"{main_checkout['path']} is {' and '.join(problems)}"
                + (" · another session may be working in it" if main_checkout.get("dirty") else ""),
            )
        elif behind is None:
            # worktree_behind's contract: None is "could not measure" (no merge base, no
            # origin ref) — never print it as "even with", which is a claim nobody made.
            ch.warning(
                f"Main checkout on {main_checkout.get('branch')} · lag behind "
                f"{data['base_ref']} could not be measured",
                # A fetch only helps when the base IS a remote ref; with no remote the
                # checkout simply shares no history with the local default.
                "fetch, then re-run: git fetch origin"
                if data["base_ref"].startswith("origin/")
                else f"this checkout shares no history with {data['base_ref']}",
            )
        else:
            ch.info(
                f"Main checkout on {main_checkout.get('branch')} · even with {data['base_ref']}",
                "dirty — another session may be working in it"
                if main_checkout.get("dirty")
                else None,
            )

    if data["worktrees"]:
        table = ch.create_table(
            "Extra worktrees",
            [
                {"name": "Path", "style": "cyan"},
                {"name": "Branch", "style": "white"},
                {"name": "State", "style": "white"},
                {"name": "Last commit", "style": "dim"},
                {"name": f"Behind {data['default_branch']}", "style": "white", "justify": "right"},
            ],
        )
        for wt in data["worktrees"]:
            findings += 1
            state = "[yellow]dirty[/yellow]" if wt["dirty"] else "[green]clean[/green]"
            behind = wt.get("behind")
            if behind is None:
                behind_cell = "[dim]?[/dim]"
            elif behind >= WORKTREE_BEHIND_WARN:
                behind_cell = f"[red]{behind} ⚠ rebase[/red]"
            else:
                behind_cell = f"[dim]{behind}[/dim]" if behind == 0 else str(behind)
            if wt["sibling"]:
                state += " [red]⚠ sibling outside repo[/red]"
            if wt.get("holds_default"):
                state += (
                    f" [red]⚠ holds {data['default_branch']} — the main checkout cannot "
                    f"check it out[/red]"
                )
            if wt.get("dead_add"):
                state += " [red]⚠ dead add (locked: initializing)[/red]"
            elif wt.get("locked") is not None:
                state += f" [dim]locked: {wt['locked'] or 'no reason given'}[/dim]"
            # A never-worked branch's "last commit" is just when it was cut from main, which
            # reads as recent activity. Say so where that value lives, so an unused worktree
            # is visible without running `sweep`.
            if wt.get("never_committed"):
                age = wt.get("age_days")
                activity = (
                    f"[yellow]never worked ({age:.0f}d)[/yellow]" if age is not None
                    else "[yellow]never worked[/yellow]"
                )
            else:
                activity = wt["last_commit"]
            table.add_row(
                _display_path(wt["path"], root),
                wt["branch"] or "detached",
                state,
                activity,
                behind_cell,
            )
        ch.print_table(table)

    if data.get("orphan_dirs"):
        table = ch.create_table(
            "Orphaned worktree dirs (.dev/worktrees — untracked by git)",
            [
                {"name": "Path", "style": "cyan"},
                {"name": "Kind", "style": "white"},
                {"name": "Age", "style": "dim"},
            ],
        )
        for od in data["orphan_dirs"]:
            findings += 1
            table.add_row(_display_path(od["path"], root), _orphan_kind(od), od.get("age") or "?")
        ch.print_table(table)

    if data["unmerged_branches"]:
        table = ch.create_table(
            f"Branches not merged into {data['default_branch']}",
            [
                {"name": "Branch", "style": "cyan"},
                {"name": "Ahead", "style": "white", "justify": "right"},
                {"name": "Upstream", "style": "dim"},
                {"name": "Note", "style": "white"},
            ],
        )
        for br in data["unmerged_branches"]:
            findings += 1
            note = []
            if br["upstream_gone"]:
                note.append("[yellow]remote gone (merged+deleted?)[/yellow]")
            if br["in_worktree"]:
                note.append("[dim]checked out in a worktree[/dim]")
            if br.get("fragments"):
                n = br["fragments"]
                note.append(
                    f"[cyan]{n} changelog fragment{'s' if n != 1 else ''} — user-facing work waiting[/cyan]"
                )
            table.add_row(
                br["name"],
                str(br["ahead"] if br["ahead"] is not None else "?"),
                br["upstream"] or "—",
                " ".join(note) or "—",
            )
        ch.print_table(table)

    if data["stashes"]:
        findings += len(data["stashes"])
        ch.info("Stashes", "\n".join(data["stashes"]))

    lock = lock_state(data["lock"])
    if lock["state"] == "free":
        ch.dim("agent lock: free")
    else:
        colour = "yellow" if lock["state"] == "stale" else "green"
        ch.info(
            f"agent lock: [{colour}]{lock['state']}[/{colour}] "
            f"by session {lock.get('session', '?')} "
            f"(age {lock.get('age_minutes', '?')}m, branch {lock.get('branch') or '?'})"
        )

    if findings == 0:
        ch.success("Nothing stale — no leftover worktrees, branches, or stashes.")
    else:
        nudge = (
            f"{findings} item(s) to review · merge or delete finished branches, "
            "drop obsolete stashes, remove finished worktrees (git worktree remove)"
        )
        if data["unmerged_branches"]:
            nudge += " · delete the provably-merged ones: navig repo sweep"
        if data.get("orphan_dirs"):
            nudge += " · clear orphaned dirs: navig repo prune"
        stale_main = data.get("main_checkout") or {}
        if stale_main and (not stale_main.get("on_default") or stale_main.get("behind")):
            # The ref the lag was MEASURED against — origin/<default> from origin/HEAD, or
            # the local default with no remote — never a hard-coded origin/main.
            nudge += (
                f" · read current code from {data['base_ref']} or a fresh worktree,"
                " not this checkout"
            )
        ch.dim(nudge)
        # Its own line, not a clause in the nudge: the nudge wraps at the console width
        # and a command split across two lines is a command the operator pastes broken.
        managed_home = (root / WORKTREES_RELDIR).resolve()
        for wt in data["worktrees"]:
            if wt.get("dead_add"):
                wt_path = Path(wt["path"])
                name = wt_path.name
                # `repo remove <slug>` resolves the slug under .dev/worktrees, so the
                # shortcut is only right for a direct child there; anywhere else it is
                # refused, or hits a managed worktree that happens to share the basename.
                if wt_path.resolve().parent == managed_home:
                    fix = f"Clear it: navig repo remove {name} --force"
                else:
                    fix = (
                        f"Clear it: git worktree unlock \"{wt_path}\"  then  "
                        f"git worktree remove --force \"{wt_path}\""
                    )
                ch.warning(
                    f"A worktree add died mid-checkout at {name} (partial tree, git lock left).",
                    fix,
                )


#: The retry budget of ``_rmtree_force``. Six tries with capped exponential
#: backoff (0.5 · 1 · 2 · 4 · 5 s) wait ~12.5 s in the worst case. The old budget
#: was three tries / 1.5 s, and it lost, repeatedly: ``navig repo remove`` on a
#: worktree checked out minutes earlier reported a leftover, and ``navig repo
#: prune --yes`` run ~10 s later deleted the same dir cleanly (Schema,
#: 2026-09-20, twice). A scanner's handle outlives 1.5 s; it does not outlive
#: 10 s. A successful delete still returns at once — the budget is only spent
#: while something actually holds the tree.
_RMTREE_ATTEMPTS = 6
_RMTREE_BASE_DELAY = 0.5
_RMTREE_MAX_DELAY = 5.0


def _rmtree_backoff(
    attempts: int = _RMTREE_ATTEMPTS,
    base_delay: float = _RMTREE_BASE_DELAY,
    max_delay: float = _RMTREE_MAX_DELAY,
) -> list[float]:
    """The sleeps between the tries of ``_rmtree_force`` — one fewer than the tries."""
    return [min(base_delay * (2**i), max_delay) for i in range(max(0, attempts - 1))]


def _rmtree_force(
    path: Path,
    attempts: int = _RMTREE_ATTEMPTS,
    base_delay: float = _RMTREE_BASE_DELAY,
    max_delay: float = _RMTREE_MAX_DELAY,
) -> str | None:
    """Delete a directory tree, clearing read-only bits and retrying transient locks.

    On Windows an antivirus / search indexer briefly holds a handle on a
    freshly checked-out worktree, so the first delete fails with "in use" even
    though nothing owns the dir for long (verified: dirs undeletable right after
    checkout delete cleanly minutes later, daemon still running). We clear
    read-only bits (git objects are RO) and retry with capped exponential
    backoff — see ``_RMTREE_ATTEMPTS`` for why the budget is ~12 s, not 1.5 s.
    Returns None on success, or the last error string — the folder stays, to
    be re-tried later once the transient holder is gone.
    """
    import shutil
    import stat
    import time

    from navig.platform.capabilities import is_windows  # noqa: PLC0415

    def _clear_ro(func, p, *_):  # onexc/onerror hook: chmod +w then retry the op
        os.chmod(p, stat.S_IWRITE)
        func(p)

    target = os.path.abspath(path)
    if is_windows() and not target.startswith("\\\\"):
        target = "\\\\?\\" + target  # nested node_modules pass the 260-character limit
    sleeps = _rmtree_backoff(attempts, base_delay, max_delay)
    last: str | None = None
    for i in range(max(1, attempts)):
        try:
            try:
                shutil.rmtree(target, onexc=lambda f, p, e: _clear_ro(f, p))  # py >= 3.12
            except TypeError:
                shutil.rmtree(target, onerror=lambda f, p, e: _clear_ro(f, p))  # py < 3.12
            return None
        except OSError as exc:
            last = getattr(exc, "strerror", None) or str(exc)
            if i < len(sleeps):
                time.sleep(sleeps[i])
    return last


def _unverifiable_or_plain(orphan: Path) -> dict | None:
    """Interpret a FAILED ``rev-parse``: a dead leftover, or one we could not read.

    ``_git`` reports a timeout (124), a vanished cwd (125) and any transient
    failure (antivirus holding the checkout) as an ordinary non-zero result, so
    treating every non-zero as "plain leftover folder" made the one thing prune
    must never do — delete what it could not identify — the default path. An
    entry that still HAS a ``.git`` marker whose gitdir exists means there is
    something there we could not read; that needs ``--force``. A marker whose
    gitdir is already gone is the common leftover (``git worktree remove`` plus
    ``git worktree prune`` removes the metadata and leaves the file behind) and
    stays deletable, as does a folder with no git marker at all.
    """
    marker = orphan / ".git"
    if not marker.exists():
        return None  # nothing git could read — a plain leftover folder
    target = marker
    try:
        if marker.is_file():
            line = marker.read_text(encoding="utf-8", errors="replace").strip()
            if not line.startswith("gitdir:"):
                return {"dirty": False, "branch": None, "unverified": True}
            target = Path(line[len("gitdir:"):].strip())
            if not target.is_absolute():
                target = orphan / target
    except OSError:
        # The marker is unreadable — that is a reason to keep, not to delete.
        return {"dirty": False, "branch": None, "unverified": True}
    if not target.exists():
        return None  # stale marker, its metadata already pruned — dead leftover
    return {"dirty": False, "branch": None, "unverified": True}


def _orphan_live_worktree(orphan: Path) -> dict | None:
    """Whether ``orphan`` is still a LIVE git worktree/repo of its own.

    The common orphan is a DEAD leftover — ``git worktree remove`` stripped its
    gitdir, so ``rev-parse --show-toplevel`` resolves up to the PARENT repo, not
    the dir itself: safe to delete, because any committed work lives on branch
    refs, never in the directory. A dir that IS its own live worktree/repo may
    hold uncommitted or unmerged work git would normally protect — prune refuses
    it without ``--force``.

    Returns ``{"dirty": bool, "branch": str|None}`` when live, else None, and
    ``{"unverified": True, ...}`` when git could not be asked at all — a state
    prune must refuse without ``--force``, because deleting an unidentifiable
    directory is exactly the data loss this check exists to prevent.
    """
    top = _git(["rev-parse", "--show-toplevel"], orphan)
    if top.returncode != 0:
        # A BARE repository has no work tree, so --show-toplevel fails there too — but
        # its refs and objects may be the only copy of committed work. Recognise one
        # whose git dir IS this folder (not a parent repo found by walking up).
        bare = _git(["rev-parse", "--is-bare-repository", "--absolute-git-dir"], orphan)
        lines = bare.stdout.splitlines() if bare.returncode == 0 else []
        if len(lines) >= 2 and lines[0].strip() == "true":
            try:
                is_self = Path(lines[1].strip()).resolve() == orphan.resolve()
            except OSError:
                is_self = False
            if is_self:
                br = _git(["symbolic-ref", "--short", "HEAD"], orphan)
                return {
                    "dirty": False,
                    "branch": br.stdout.strip() if br.returncode == 0 else None,
                    "bare": True,
                }
        return _unverifiable_or_plain(orphan)
    try:
        if Path(top.stdout.strip()).resolve() != orphan.resolve():
            return None  # resolved to the PARENT repo — a dead leftover
    except OSError:
        return None
    st = _git(["status", "--porcelain"], orphan)
    # symbolic-ref reports the branch even on an unborn branch (no commits yet);
    # it fails on a detached HEAD, which correctly yields branch=None.
    br = _git(["symbolic-ref", "--short", "HEAD"], orphan)
    return {
        "dirty": bool(st.stdout.strip()) if st.returncode == 0 else False,
        "branch": br.stdout.strip() if br.returncode == 0 else None,
    }


@repo_app.command("prune")
def prune_cmd(
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Actually delete (default: dry run — list only)"
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Delete even a live worktree/repo of its own (may hold uncommitted work)",
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Remove orphaned .dev/worktrees dirs that git no longer tracks.

    ``git worktree remove`` often can't delete a worktree's folder on Windows (a
    live handle blocks it), so git unregisters it and the directory lingers —
    invisible to ``git worktree list``, silently piling up across sessions. This
    runs ``git worktree prune`` (metadata) then deletes the leftover physical
    dirs. Dry-run by default; pass ``--yes`` to delete.

    SAFE by default: **committed work is never at risk** (prune deletes
    directories, not branch refs), and a dir that is still a live worktree/repo
    of its own — one that could hold uncommitted work git would protect — is
    SKIPPED unless ``--force``. Never touches a registered worktree, and never
    deletes anything outside ``.dev/worktrees/``.
    """
    root = _require_root(repo)
    base = (root / WORKTREES_RELDIR).resolve()
    # A symlinked/junctioned .dev or .dev/worktrees makes its EXTERNAL target the
    # "approved" parent below, so its children would read as orphans and be deleted —
    # data outside the repository. Refuse before enumerating anything.
    if os.path.normcase(str(base)) != os.path.normcase(str(root.resolve() / WORKTREES_RELDIR)):
        from navig import console_helper as ch

        ch.error(
            f"{WORKTREES_RELDIR.as_posix()} is a link to {base} — refusing to prune outside "
            "the repository.",
            "Replace the link with a real directory, or clean its target by hand.",
        )
        raise typer.Exit(1)
    if yes:
        # Drop dangling metadata first (idempotent) — but only for a real run: it
        # unregisters worktrees, and the dry run promises nothing is changed.
        _git(["worktree", "prune"], root)
    orphans = orphan_worktree_dirs(root)
    for od in orphans:
        od["live"] = _orphan_live_worktree(Path(od["path"]))  # dict when live, else None

    removed: list[str] = []
    skipped: list[dict] = []
    if yes:
        for od in orphans:
            p = Path(od["path"])
            # HARD SAFETY: only ever delete a direct child of .dev/worktrees/.
            if p.resolve().parent != base:
                skipped.append({"name": od["name"], "reason": "refused (outside .dev/worktrees)"})
                continue
            # SAFETY: never delete a live worktree/repo (uncommitted work) without --force.
            if od["live"] is not None and not force:
                if od["live"].get("unverified"):
                    # git could not tell us what this is (timeout/lock/transient
                    # failure) — that is a reason to KEEP it, never to delete it.
                    skipped.append(
                        {
                            "name": od["name"],
                            "reason": "could not verify (git probe failed) — use --force",
                        }
                    )
                    continue
                detail = od["live"].get("branch") or "detached"
                if od["live"].get("bare"):
                    detail = f"bare repo, {detail}"
                if od["live"].get("dirty"):
                    detail += ", uncommitted changes"
                skipped.append(
                    {"name": od["name"], "reason": f"live worktree ({detail}) — use --force"}
                )
                continue
            err = _rmtree_force(p)
            (
                removed.append(od["name"])
                if err is None
                else skipped.append({"name": od["name"], "reason": err})
            )

    if json_out:
        typer.echo(
            json.dumps(
                {"orphans": orphans, "removed": removed, "skipped": skipped, "dry_run": not yes},
                indent=2,
            )
        )
        return

    from navig import console_helper as ch

    if not orphans:
        ch.success("No orphaned worktree dirs — .dev/worktrees is clean.")
        return

    live_count = sum(1 for od in orphans if od["live"] is not None)

    if not yes:
        table = ch.create_table(
            f"Orphaned worktree dirs — {len(orphans)} (dry run)",
            [
                {"name": "Path", "style": "cyan"},
                {"name": "Kind", "style": "white"},
                {"name": "Safe?", "style": "white"},
                {"name": "Age", "style": "dim"},
            ],
        )
        for od in orphans:
            live = od["live"]
            if live is None:
                safe = "[green]dead leftover[/green]"
            elif live.get("unverified"):
                safe = "[red]UNKNOWN — needs --force[/red]"
            else:
                safe = "[red]LIVE — needs --force[/red]"
            table.add_row(
                _display_path(od["path"], root), _orphan_kind(od), safe, od.get("age") or "?"
            )
        ch.print_table(table)
        detail = (
            "Committed work is never at risk — prune deletes directories, not branch refs.\n"
            "Delete them with: navig repo prune --yes"
        )
        if live_count:
            detail += (
                f"\n{live_count} dir(s) will be SKIPPED unless you add --force "
                "(live worktrees, or ones git could not be asked about)."
            )
        ch.warning("Dry run — nothing deleted.", detail)
        return

    if removed:
        ch.success(f"Removed {len(removed)} orphaned dir(s).", ", ".join(removed))
    if skipped:
        has_unverified = any("could not verify" in s["reason"] for s in skipped)
        has_live = any("live worktree" in s["reason"] for s in skipped)
        has_locked = any(
            "live worktree" not in s["reason"]
            and "outside" not in s["reason"]
            and "could not verify" not in s["reason"]
            for s in skipped
        )
        hints = []
        if has_locked:
            hints.append(
                "Locked dirs: something still holds a file inside them — most often a "
                "shell/editor/terminal whose current directory is in the worktree (cd out "
                "of it), a dev server or process still running from it, or an "
                "antivirus/indexer briefly walking a fresh checkout. Close or cd out, then "
                "re-run (prune retries transient locks); a reboot clears stubborn ones."
            )
        if has_unverified:
            hints.append(
                "Unverifiable dirs: git could not read them (a lock, a timeout, or a "
                "transient failure) — re-run in a minute to let the probe succeed; use "
                "--force only if you know their contents are disposable."
            )
        if has_live:
            hints.append(
                "Live worktrees: re-run with --force only if their uncommitted work is disposable."
            )
        ch.warning(
            f"{len(skipped)} not removed.",
            "\n".join(f"{s['name']}: {s['reason']}" for s in skipped)
            + ("\n" + "\n".join(hints) if hints else ""),
        )
    if not removed and not skipped:
        ch.success("No orphaned worktree dirs — .dev/worktrees is clean.")


# ── merged-branch sweep ──────────────────────────────────────────────────────
#
# Branches accumulate faster than anyone sweeps them: measured in one repo,
# 8 → 20 in eleven days and 37 at the worst, of which 28 were provably already
# on main. Each was deleted by hand after proving it — and the proof is
# mechanical, so it belongs in a command rather than in a person's afternoon.

#: How many MERGED PRs the GitHub index reads. Merged is the only state that PROVES a
#: branch redundant, so this must reach every merged PR the repo has ever had — a branch
#: whose PR falls outside the window is kept as "no PR" forever, which is safe but is
#: exactly the debris sweep exists to clear. The first value here was 500 with the comment
#: "old enough that a branch merged months ago is still recognised"; by the time the repo
#: was landing ~20 PRs a day that was 25 days, and 138 remote refs — every one a merged PR
#: with a tip identical to its PR head — sat unrecognised for ten weeks. Measured: the
#: complete merged index (1,491 PRs) is 192 KB and 7.4 s; the old 500-of-all call was 2.7 s.
#: If a fetch returns exactly this many rows the index is TRUNCATED and the note says so.
_PR_INDEX_LIMIT = 10_000
#: Open PRs are annotation only ("kept — PR #n OPEN"); recent ones are enough.
_PR_OPEN_LIMIT = 300


def _gh_pr_rows(
    gh: str, root: Path, state: str, limit: int
) -> tuple[list[dict] | None, str | None]:
    """One ``gh pr list`` call → rows, or ``(None, why)``."""
    try:
        res = subprocess.run(
            [
                gh,
                "pr",
                "list",
                "--state",
                state,
                "--limit",
                str(limit),
                "--json",
                "headRefName,number,state,headRefOid,baseRefName,mergedAt",
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=120,
            encoding="utf-8",  # gh emits UTF-8 JSON; the locale page would mojibake a branch name
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"gh unavailable ({exc.__class__.__name__})"
    if res.returncode != 0:
        tail = (res.stderr.strip().splitlines() or ["gh failed"])[-1]
        return None, f"gh failed: {tail}"
    try:
        return json.loads(res.stdout or "[]"), None
    except json.JSONDecodeError:
        return None, "gh returned unreadable JSON"


def _iso_to_unix(value: object) -> float | None:
    """GitHub's ``2026-10-25T12:00:00Z`` as unix time, or ``None`` when absent/unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _github_pr_index(root: Path) -> tuple[dict[str, dict], str | None]:
    """``branch -> {number, state, head}`` — EVERY PR merged into the default branch, plus
    recent open ones — or
    ``({}, why)`` when unavailable.

    Newest first, so a branch reused across several PRs is judged by its latest.
    ``headRefOid`` is the sha the PR was merged AT — the detail that makes "merged PR" a
    proof rather than a hint: a branch that received commits after its PR merged has a tip
    that no longer matches, and must be kept.

    Absence of ``gh`` is not an error; the ``merged-pr`` class is simply not claimed and
    the caller says so. A truncated merged index is reported the same way: the caller
    prints the note, and the branches beyond the window are kept — the safe direction,
    but a visible one.
    """
    import shutil

    gh = shutil.which("gh")
    if not gh:
        return {}, "gh not installed — squash-merged branches cannot be recognised"
    merged, why = _gh_pr_rows(gh, root, "merged", _PR_INDEX_LIMIT)
    if merged is None:
        return {}, why
    open_rows, _why_open = _gh_pr_rows(gh, root, "open", _PR_OPEN_LIMIT)
    # A merged PR is a proof only when it merged INTO the default branch: a PR merged into
    # `develop` or a release branch at this exact tip says nothing about origin/<default>,
    # and treating it as proof let `sweep`/`land` force-delete work main never received.
    # A row that does not name its base cannot be checked, so it is not a proof either.
    default = default_branch(root)
    merged_to_default = [row for row in merged if row.get("baseRefName") == default]
    rows = merged_to_default + list(open_rows or [])  # merged first: proof beats annotation
    index: dict[str, dict] = {}
    for row in rows:
        head = row.get("headRefName")
        if head and head not in index:
            index[head] = {
                "number": row.get("number"),
                "state": row.get("state"),
                "head": row.get("headRefOid"),
                "merged_at": _iso_to_unix(row.get("mergedAt")),
            }
    note = None
    if len(merged) >= _PR_INDEX_LIMIT:
        note = (
            f"merged-PR index truncated at {_PR_INDEX_LIMIT} — branches whose PR is older "
            f"are KEPT, not deleted; raise _PR_INDEX_LIMIT"
        )
    return index, note


def _prove_merged(
    root: Path, ref: str, sha: str, base: str, base_tree: str, pr: dict | None
) -> str | None:
    """The proof that *ref* is already on *base*, or ``None`` if none holds.

    The three sufficient proofs, in the order :func:`collect_sweep` and
    :func:`collect_remote_sweep` apply them — this is the single place that
    logic lives, so ``land`` cannot drift from the sweep it must agree with:

    * ``ancestor`` — the tip is an ancestor of the base (every commit is there).
    * ``tree`` — the tip TREE is byte-identical to the base tree (squash-merged
      then rebased onto the merge parent: commits the base lacks, contents it has).
    * ``merged-pr`` — a MERGED PR whose head sha IS this exact tip. The sha is
      what makes it a proof: a branch reused after its PR landed has a tip that
      no longer matches, so this returns ``None`` and the branch is kept.
    """
    if _git(["merge-base", "--is-ancestor", ref, base], root).returncode == 0:
        return "ancestor"
    if base_tree and _git(["rev-parse", f"{ref}^{{tree}}"], root).stdout.strip() == base_tree:
        return "tree"
    if pr and pr.get("state") == "MERGED" and pr.get("head") == sha:
        return "merged-pr"
    return None


def delete_proven_branch(
    root: Path, name: str, proof: str, base: str, expected_sha: str | None = None
) -> tuple[bool, str | None]:
    """Delete a local branch the sweep has PROVEN is already on *base*.

    ``-d`` for a proven ancestor keeps git's own refusal as a second net; the other proofs
    are exactly the cases ``-d`` cannot see, so ``-D``. But ``-d`` has a second check the
    proof does not need: when the branch has an UPSTREAM, git also requires the tip to be
    merged into that upstream — and a stale ``origin/<branch>`` the local tip was rebased
    past makes it refuse a branch it admits is "merged to HEAD" (measured: the first live
    run removed the explore-media worktree and left its branch behind on exactly that
    message). The upstream is debris ``sweep --remote`` clears; the proof is against
    *base*. ``-d`` also judges against the checked-out branch (a stale local ``main``) or a
    LOCAL upstream, and its message is translated on non-English installs. So after ANY
    ``-d`` refusal, re-verify the ancestry against *base* ourselves — never parse git's
    diagnostic — and use ``-D`` only when it still holds.

    Never the DEFAULT branch, whatever the proof says. Local ``main`` is always "an
    ancestor of origin/main" once it is up to date, so every proof above holds for it —
    and a worktree left holding ``main`` (``gh pr merge --delete-branch`` run inside a
    worktree switches it there) is exactly what the finished-worktree sweep removes,
    after which this is called with the branch that worktree held. Refused here, at the
    one remover every caller shares, rather than at each call site.

    *expected_sha* is the full tip the proof was computed for. The callers classify every
    branch before deleting any, and in a repo other sessions use concurrently a branch can
    advance in between — ``-D`` by name would then remove a tip no proof ever covered. So
    the tip is re-read immediately before the delete and a moved branch is KEPT.

    Returns ``(deleted, error)``.
    """
    default = default_branch(root)
    if name == default:
        return False, f"refusing to delete the default branch '{default}'"
    if expected_sha:
        now = _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"], root)
        current = (now.stdout or "").strip() if now.returncode == 0 else ""
        if current != expected_sha:
            return False, (
                f"kept: {name} moved since it was classified "
                f"(was {expected_sha[:9]}, now {current[:9] or 'gone'}) — re-run to re-judge it"
            )
    flag = "-d" if proof == "ancestor" else "-D"
    res = _git(["branch", flag, name], root)
    if res.returncode == 0:
        return True, None
    err = (res.stderr or res.stdout).strip()
    if flag == "-d":
        if _git(["merge-base", "--is-ancestor", name, base], root).returncode == 0:
            res2 = _git(["branch", "-D", name], root)
            if res2.returncode == 0:
                return True, None
            err = (res2.stderr or res2.stdout).strip()
    return False, err


#: A prebuilt ``_github_pr_index`` result, so one ``sweep --remote`` reads the index once.
PrIndex = tuple[dict[str, dict], str | None]


def collect_sweep(
    root: Path, *, github: bool = True, fetch: bool = True, pr_lookup: PrIndex | None = None
) -> dict:
    """Classify every local branch: redundant (provably on the base) or kept.

    Three proofs, each independently sufficient:

    * ``ancestor`` — the tip is an ancestor of the base, so every commit is
      already there. Deleted with ``git branch -d``, git's own safe delete.
    * ``tree`` — the tip TREE is byte-identical to the base tree: a branch
      squash-merged and rebased onto the merge's parent has commits main lacks
      and contents main already has.
    * ``merged-pr`` — GitHub records a MERGED pull request whose head is this
      branch AND whose merged sha is the branch's current tip. A squash merge
      leaves the branch's commits off main's ancestry, so ancestry alone reads
      these as unmerged; the PR record is the proof.

    Everything else is KEPT, carrying its ahead-count and PR state so the
    operator can decide. PROTECTED branches are never classified at all: the
    default branch, and any branch checked out in any worktree, the primary
    included — deleting a checked-out branch is refused by git anyway, but the
    contract should not lean on that.

    The base is the REMOTE default (:func:`merge_base_ref`), refreshed by a
    best-effort fetch first. A fetch that fails leaves the cached ref in
    place, which can only UNDER-classify — a branch merged since the last
    fetch reads as unmerged and is kept. Never the other way round.

    *pr_lookup* is an index the caller already built; it replaces the GitHub fetch.
    """
    default = default_branch(root)
    fetched = False
    if fetch:
        fetched = _git(["fetch", "origin", default], root, timeout=60).returncode == 0
    base = merge_base_ref(root, default)
    base_tree = _git(["rev-parse", f"{base}^{{tree}}"], root).stdout.strip()

    protected = {default}
    for wt in list_worktrees(root):
        if wt["branch"]:
            protected.add(wt["branch"])

    pr_index: dict[str, dict] = {}
    github_note: str | None = None
    if github:
        pr_index, github_note = pr_lookup if pr_lookup is not None else _github_pr_index(root)

    res = _git(["branch", "--format=%(refname:short)"], root)
    names = (
        [ln.strip() for ln in res.stdout.splitlines() if ln.strip()] if res.returncode == 0 else []
    )

    redundant: list[dict] = []
    kept: list[dict] = []
    for name in names:
        if name in protected or name.startswith("("):
            continue
        sha = _git(["rev-parse", name], root).stdout.strip()
        short = sha[:9]
        pr = pr_index.get(name)
        pr_label = f"#{pr['number']} {pr['state']}" if pr else None

        # Judge the SHA, not the name: the delete is pinned to this exact tip, so the
        # proof must be about it too (the branch can move between the two).
        proof = _prove_merged(root, sha, sha, base, base_tree, pr) if sha else None
        if proof:
            redundant.append(
                {"name": name, "sha": short, "sha_full": sha, "proof": proof, "pr": pr_label}
            )
            continue

        ahead = _git(["rev-list", "--count", f"{base}..{name}"], root)
        kept.append(
            {
                "name": name,
                "sha": short,
                "ahead": int(ahead.stdout.strip() or 0) if ahead.returncode == 0 else None,
                "pr": pr_label,
                # A MERGED PR whose sha moved on: the branch was reused after landing.
                "note": (
                    "commits after its merged PR" if pr and pr.get("state") == "MERGED" else None
                ),
            }
        )

    # Worktrees whose checked-out branch is PROVABLY on the base. Their branches are
    # protected above (deleting a checked-out branch is impossible), which made a
    # worktree left behind after its work landed invisible to this command: measured,
    # one sat 904 commits behind main for eight weeks, provably merged, clean — finished
    # and forgotten. The same three proofs decide; a dirty tree is reported, never
    # removed (uncommitted work on top of a merged branch is still uncommitted work).
    finished: list[dict] = []
    base_sha = _git(["rev-parse", base], root).stdout.strip()
    for wt in list_worktrees(root):
        if wt["is_primary"] or not wt.get("branch"):
            continue
        name = wt["branch"]
        sha = wt.get("head") or _git(["rev-parse", name], root).stdout.strip()
        if not sha:
            continue
        pr = pr_index.get(name)
        pr_label = f"#{pr['number']} {pr['state']}" if pr else None
        proof = None
        if _git(["merge-base", "--is-ancestor", sha, base], root).returncode == 0:
            proof = "ancestor"
        elif base_tree and _git(["rev-parse", f"{sha}^{{tree}}"], root).stdout.strip() == base_tree:
            proof = "tree"
        elif pr and pr.get("state") == "MERGED" and pr.get("head") == sha:
            proof = "merged-pr"
        if proof is None:
            continue
        _s, is_dirty = dirty_ref(wt["path"])
        behind = worktree_behind(root, sha, base)
        # ⚠ "Merged" is not "finished". A brand-new worktree sits AT the base tip, so its
        # branch is trivially an ancestor with zero commits of its own — measured: five of
        # seven "finished" worktrees on the first run were other sessions' fresh ones, and
        # --yes would have deleted them. A fresh worktree and a fast-forward-merged one
        # are indistinguishable from refs alone once the reflog ages out; what separates
        # "active" from "abandoned" is whether main has moved past it. So --yes removes
        # only what is proven merged AND clean AND at least WORKTREE_BEHIND_WARN behind —
        # the threshold the briefing already uses for "missed days of merges". Anything
        # younger is listed with the reason and left alone.
        never, created_at = branch_never_committed(root, name)
        age_days = (time.time() - created_at) / 86400 if (never and created_at) else None
        # A worktree holding the DEFAULT branch is never fresh work: `navig repo new`
        # always cuts a feature branch, and committing on the default branch is refused
        # by the pre-commit guard. It is what `gh pr merge --delete-branch` leaves when
        # run inside a worktree (it switches that worktree to main) — measured twice in
        # one afternoon — and while it stands, the main checkout cannot `checkout main`
        # at all ("already used by worktree"). So the behind-count caution does not apply —
        # but a session may still be sitting in it (measured: one reset its main worktree
        # to origin/main minutes before a sweep would have removed it). So it must also be
        # IDLE: no HEAD movement for LOCK_TTL_MINUTES, the same line the agent lock draws
        # between a live session and a gone one. The removal takes the WORKTREE only: the
        # branch is the default one and `delete_proven_branch` refuses it.
        holds_default = name == default
        # The same holds for a tip GitHub records as a MERGED PR's head: a fresh worktree
        # sits at the base tip and was never any PR's head, so "may be fresh" is false of
        # it — yet it was the verdict (measured: #1557's worktree, merged at exactly its
        # tip, clean, kept as "only 5 behind — may be a fresh worktree"). Squash-merging is
        # the house default, so this is the COMMON finished shape, and the behind rule made
        # each one wait for 50 more merges. Same idle gate: the session that just merged may
        # still be in it. Without the GitHub index this never fires, so it can only keep more.
        merged_pr_tip = bool(pr and pr.get("state") == "MERGED" and pr.get("head") == sha)
        if merged_pr_tip and sha == base_sha:
            # ...except at the base tip itself. A fast-forward merge makes the PR head the
            # base tip, so a branch deleted and recreated under the same name from that
            # base has the same name AND sha as the merged PR — a sha does not identify a
            # branch incarnation. Only a branch whose own reflog shows it moved past its
            # creation can be the one that was merged; a lone "Created" entry (or none,
            # which is unknown) falls through to the fresh-worktree rules below.
            moves = _git(["reflog", "show", "--format=%gd", f"refs/heads/{name}"], root)
            entries = [ln for ln in (moves.stdout or "").splitlines() if ln.strip()]
            if moves.returncode != 0 or len(entries) < 2:
                merged_pr_tip = False
        if is_dirty:
            why_kept = "uncommitted changes — inspect, then: navig repo remove <slug> --force"
        elif holds_default:
            why_kept = _idle_verdict(Path(wt["path"]), f"holds {name}")
        elif merged_pr_tip:
            # The idle window starts at the MERGE, not at the last local commit: the
            # session that just merged may still be in a worktree whose HEAD is hours old.
            why_kept = _idle_verdict(
                Path(wt["path"]), f"merged as {pr_label}", not_before=pr.get("merged_at")
            )
        elif behind is None:
            why_kept = "cannot tell how far behind it is"
        elif behind >= WORKTREE_BEHIND_WARN:
            why_kept = None
        elif never and age_days is not None and age_days >= WORKTREE_UNUSED_DAYS:
            # Under the behind threshold, but the reflog says the branch has never moved
            # since it was created weeks ago: unused, not fresh.
            why_kept = None
        elif never and age_days is not None:
            why_kept = (
                f"created {age_days:.0f} day(s) ago and never committed to — "
                f"unused after {WORKTREE_UNUSED_DAYS}; remove by hand if abandoned"
            )
        else:
            why_kept = (
                f"only {behind} behind {base} — may be a fresh worktree; remove by hand if finished"
            )
        finished.append(
            {
                "path": str(wt["path"]),
                "slug": Path(wt["path"]).name,
                "branch": name,
                "sha": sha[:9],
                "sha_full": sha,
                "proof": proof,
                "pr": pr_label,
                "dirty": is_dirty,
                "behind": behind,
                "never_committed": never,
                "age_days": round(age_days, 1) if age_days is not None else None,
                "holds_default": holds_default,
                "merged_pr_tip": merged_pr_tip,
                "removable": why_kept is None,
                "why_kept": why_kept,
            }
        )

    return {
        "default_branch": default,
        "base_ref": base,
        "fetched": fetched,
        "github": github_note is None and github,
        "github_note": github_note,
        "protected": sorted(protected),
        "redundant": redundant,
        "kept": kept,
        "finished_worktrees": finished,
    }


#: How many remote refs one `git push --delete` carries. Well under any command-line
#: limit at realistic branch-name lengths, and small enough that a failed batch's
#: one-by-one retry stays short.
_REMOTE_DELETE_BATCH = 40


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _lease_delete_args(refs: list[dict], *, atomic: bool = False) -> list[str]:
    """``git push`` args that delete each ``origin/<name>`` ONLY if it is still at its
    classified ``sha_full``.

    The proof was computed for that sha. A ref that advanced afterwards (another session
    pushed, or ``--no-fetch`` judged a stale tracking ref) carries work no proof covered,
    and an unconditional ``--delete`` removed it. ``--force-with-lease=<ref>:<expect>``
    makes the remote refuse the update unless the ref still holds *expect*; ``--atomic``
    makes a batch all-or-nothing, so the one-by-one retry attributes every refusal.
    """
    leases = [f"--force-with-lease=refs/heads/{br['name']}:{br['sha_full']}" for br in refs]
    return [
        "push",
        *(["--atomic"] if atomic else []),
        *leases,
        "origin",
        "--delete",
        *[br["name"] for br in refs],
    ]


def collect_remote_sweep(
    root: Path, *, github: bool = True, fetch: bool = True, pr_lookup: PrIndex | None = None
) -> dict:
    """Classify every ``origin/*`` ref the same way :func:`collect_sweep` classifies locals.

    Why remote refs need their own sweep: ``gh pr merge --delete-branch`` run
    from a linked worktree merges the PR and then fails at its local
    checkout-main step — BEFORE deleting the remote branch — with a message
    that reads like harmless noise. One session accumulated 13 merged refs on
    origin this way while reporting each as cleaned. Locally nothing is left
    to see, so the local sweep cannot help.

    Same three proofs, same asymmetry (every failure keeps MORE). Protected:
    the default branch, and any remote ref whose NAME is a local branch that is
    not itself redundant — that is someone's in-flight work, pushed. A remote
    ref with no local branch at all is exactly the leaked case.

    The fetch prunes, so a ref already deleted on GitHub is not reported.

    The PR index (up to ``_PR_INDEX_LIMIT`` rows) is read ONCE and shared with the nested
    local sweep; a caller that already holds one passes it as *pr_lookup*.
    """
    default = default_branch(root)
    fetched = False
    if fetch:
        fetched = _git(["fetch", "--prune", "origin"], root, timeout=60).returncode == 0
    base = merge_base_ref(root, default)
    base_tree = _git(["rev-parse", f"{base}^{{tree}}"], root).stdout.strip()

    if github and pr_lookup is None:
        pr_lookup = _github_pr_index(root)
    local_sweep = collect_sweep(root, github=github, fetch=False, pr_lookup=pr_lookup)
    local_redundant = {br["name"] for br in local_sweep["redundant"]}
    res = _git(["branch", "--format=%(refname:short)"], root)
    local_names = (
        {ln.strip() for ln in res.stdout.splitlines() if ln.strip()}
        if res.returncode == 0
        else set()
    )

    pr_index: dict[str, dict] = {}
    github_note: str | None = None
    if github:
        pr_index, github_note = pr_lookup if pr_lookup is not None else _github_pr_index(root)

    res = _git(
        ["for-each-ref", "refs/remotes/origin", "--format=%(refname:short) %(objectname)"], root
    )
    rows = (
        [ln.split() for ln in res.stdout.splitlines() if ln.strip()] if res.returncode == 0 else []
    )

    protected = {default}
    redundant: list[dict] = []
    kept: list[dict] = []
    for ref, sha in rows:
        if not ref.startswith("origin/"):
            continue
        name = ref[len("origin/") :]
        if name in ("HEAD", default):
            continue
        if name in local_names and name not in local_redundant:
            protected.add(name)
            continue
        short = sha[:9]
        pr = pr_index.get(name)
        pr_label = f"#{pr['number']} {pr['state']}" if pr else None

        proof = _prove_merged(root, sha, sha, base, base_tree, pr)
        if proof:
            redundant.append(
                {"name": name, "sha": short, "sha_full": sha, "proof": proof, "pr": pr_label}
            )
            continue

        ahead = _git(["rev-list", "--count", f"{base}..{ref}"], root)
        kept.append(
            {
                "name": name,
                "sha": short,
                "ahead": int(ahead.stdout.strip() or 0) if ahead.returncode == 0 else None,
                "pr": pr_label,
                "note": (
                    "commits after its merged PR" if pr and pr.get("state") == "MERGED" else None
                ),
            }
        )

    return {
        "default_branch": default,
        "base_ref": base,
        "fetched": fetched,
        "github": github_note is None and github,
        "github_note": github_note,
        "protected": sorted(protected),
        "redundant": redundant,
        "kept": kept,
    }


@repo_app.command("sweep")
def sweep_cmd(
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Actually delete (default: dry run — list only)"
    ),
    no_github: bool = typer.Option(
        False, "--no-github", help="Skip the GitHub PR lookup (ancestry and tree proofs only)"
    ),
    no_fetch: bool = typer.Option(
        False, "--no-fetch", help="Judge against the cached remote ref without fetching first"
    ),
    remote: bool = typer.Option(
        False,
        "--remote",
        "-r",
        help="Also sweep origin/* refs (the branches `gh pr merge --delete-branch` leaves behind "
        "when run from a worktree); deleted with `git push origin --delete`",
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Delete local branches whose work is provably already on the default branch.

    Three proofs, any one sufficient: the tip is an ANCESTOR of ``origin/main``;
    the tip TREE is identical to it; or GitHub records a MERGED pull request
    that landed exactly this tip. Anything not proven is KEPT and listed with
    its ahead-count and PR state, so the decision that remains is a human one
    about real work — not a sweep of debris.

    SAFE by default: dry run until ``--yes``; the default branch and every
    branch checked out in a worktree are never touched; each deletion prints
    the sha it removed, and git's reflog keeps the commit reachable. A failed
    fetch or a missing ``gh`` can only make this keep MORE, never delete more.

    ``--remote`` extends the same proofs to ``origin/*``: the refs that
    ``gh pr merge --delete-branch`` leaves on GitHub when run from a linked
    worktree (it merges, then aborts at its local checkout step before the
    remote delete). A remote ref whose name is an unmerged local branch is
    someone's pushed work and is protected. GitHub keeps ``refs/pull/N/head``,
    so a deleted merged ref stays recoverable.
    """
    root = _require_root(repo)
    # One GitHub PR index for the whole run: it is up to _PR_INDEX_LIMIT rows plus the
    # open PRs, and a --remote sweep would otherwise fetch it three times.
    pr_lookup = _github_pr_index(root) if not no_github else None
    data = collect_sweep(root, github=not no_github, fetch=not no_fetch, pr_lookup=pr_lookup)
    remote_data = (
        collect_remote_sweep(
            root, github=not no_github, fetch=not no_fetch, pr_lookup=pr_lookup
        )
        if remote
        else None
    )

    deleted: list[dict] = []
    failed: list[dict] = []
    remote_deleted: list[dict] = []
    remote_failed: list[dict] = []
    wt_removed: list[dict] = []
    wt_failed: list[dict] = []
    if yes:
        for br in data["redundant"]:
            ok_del, err = delete_proven_branch(
                root, br["name"], br["proof"], data["base_ref"], br.get("sha_full")
            )
            (deleted if ok_del else failed).append({**br, "error": err})
        if remote_data:
            # ONE push per batch, not one per branch. The first complete index found 194
            # redundant origin/* refs; deleting them one push at a time is 194 network round
            # trips and 194 pre-push hook invocations (delete-only pushes skip the gate, but
            # each still starts a process). `git push --delete a b c …` takes them all in a
            # single ref-update; a batch that fails is retried one by one so a single bad
            # ref (raced away by another session's merge) cannot hide the rest.
            # Each delete is LEASED to the sha the proof covered (see _lease_delete_args),
            # and the batch is ATOMIC: a non-atomic push that the remote half-applies (a
            # hook rejecting one ref) returns non-zero with the rest already gone, and
            # their retries would then read as failures. A retry that fails is reconciled
            # against the remote: a ref that is no longer there is deleted, whoever
            # deleted it.
            for chunk in _chunks(remote_data["redundant"], _REMOTE_DELETE_BATCH):
                res = _git(_lease_delete_args(chunk, atomic=True), root, timeout=180)
                if res.returncode == 0:
                    remote_deleted.extend({**br, "error": None} for br in chunk)
                    continue
                for br in chunk:  # fall back to one at a time to attribute the failure
                    one = _git(_lease_delete_args([br]), root, timeout=60)
                    gone = one.returncode == 0
                    if not gone:
                        probe = _git(
                            ["ls-remote", "--heads", "origin", f"refs/heads/{br['name']}"],
                            root,
                            timeout=60,
                        )
                        gone = probe.returncode == 0 and not probe.stdout.strip()
                    (remote_deleted if gone else remote_failed).append(
                        {**br, "error": None if gone else one.stderr.strip()}
                    )
        # Finished worktrees: only the ones the collector marked removable (proven merged,
        # clean, ≥ WORKTREE_BEHIND_WARN behind). Removal goes through the SAME remover as
        # `navig repo remove` — never --force here, so git's own dirty check is a second net
        # under the collector's — and the branch follows only once the worktree is gone.
        for wt in data["finished_worktrees"]:
            if not wt["removable"]:
                continue
            out = remove_worktree(root, Path(wt["path"]), force=False)
            if out["removed"] and wt.get("holds_default"):
                # The worktree was the defect; the default branch it held stays.
                wt_removed.append({**wt, "branch_deleted": False, "error": None})
            elif out["removed"]:
                ok_del, err = delete_proven_branch(
                    root, wt["branch"], wt["proof"], data["base_ref"], wt.get("sha_full")
                )
                wt_removed.append({**wt, "branch_deleted": ok_del, "error": err})
            else:
                wt_failed.append(
                    {**wt, "error": out["refused"] or out["leftover_error"] or "not removed"}
                )

    if json_out:
        payload = {
            **data,
            "deleted": deleted,
            "failed": failed,
            "dry_run": not yes,
            "worktrees_removed": wt_removed,
            "worktrees_failed": wt_failed,
        }
        if remote_data:
            payload["remote"] = {
                **remote_data,
                "deleted": remote_deleted,
                "failed": remote_failed,
            }
        typer.echo(json.dumps(payload, indent=2))
        return

    from navig import console_helper as ch

    if not data["fetched"] and not no_fetch:
        ch.warning(
            "Could not fetch origin — judging against the cached remote ref.",
            "A branch merged since the last fetch will be kept, not deleted.",
        )
    if data["github_note"]:
        ch.dim(f"GitHub: {data['github_note']}")

    if data["redundant"]:
        title = (
            f"Redundant branches — {len(data['redundant'])} "
            f"({'deleted' if yes else 'dry run'}), judged against {data['base_ref']}"
        )
        table = ch.create_table(
            title,
            [
                {"name": "Branch", "style": "cyan"},
                {"name": "Proof", "style": "white"},
                {"name": "Was", "style": "dim"},
                {"name": "PR", "style": "dim"},
            ],
        )
        for br in data["redundant"]:
            table.add_row(br["name"], br["proof"], br["sha"], br["pr"] or "—")
        ch.print_table(table)

    if data["kept"]:
        table = ch.create_table(
            f"Kept — {len(data['kept'])} with work not on {data['base_ref']}",
            [
                {"name": "Branch", "style": "cyan"},
                {"name": "Ahead", "style": "white", "justify": "right"},
                {"name": "PR", "style": "white"},
                {"name": "Note", "style": "yellow"},
            ],
        )
        for br in data["kept"]:
            table.add_row(
                br["name"],
                str(br["ahead"] if br["ahead"] is not None else "?"),
                br["pr"] or "—",
                br["note"] or "",
            )
        ch.print_table(table)

    if data["finished_worktrees"]:
        removable = [w for w in data["finished_worktrees"] if w["removable"]]
        table = ch.create_table(
            f"Finished worktrees — {len(data['finished_worktrees'])} on a branch provably already on "
            f"{data['base_ref']} ({len(removable)} removable{', removed' if yes else ', dry run'})",
            [
                {"name": "Worktree", "style": "cyan"},
                {"name": "Branch", "style": "white"},
                {"name": "Proof", "style": "white"},
                {"name": "Behind", "style": "white", "justify": "right"},
                {"name": "Verdict", "style": "white"},
            ],
        )
        removed_by_slug = {w["slug"]: w for w in wt_removed}
        failed_by_slug = {w["slug"]: w["error"] for w in wt_failed}
        for w in data["finished_worktrees"]:
            if w["slug"] in removed_by_slug:
                r = removed_by_slug[w["slug"]]
                # "removed" must not hide a branch that survived — the first live run did.
                if w.get("holds_default"):
                    verdict = f"[green]removed[/green] [dim](worktree only; {w['branch']} kept)[/dim]"
                elif r["branch_deleted"]:
                    verdict = "[green]removed[/green]"
                else:
                    verdict = f"[green]removed[/green]; [yellow]branch kept: {r['error']}[/yellow]"
            elif w["slug"] in failed_by_slug:
                verdict = f"[red]not removed: {failed_by_slug[w['slug']]}[/red]"
            elif w["removable"] and w.get("holds_default"):
                verdict = (
                    f"[yellow]removable — holds {w['branch']}, so the main checkout "
                    f"cannot check it out[/yellow]"
                )
            elif w["removable"]:
                verdict = "[green]removable[/green]" if not yes else "[yellow]removable[/yellow]"
            else:
                verdict = f"[yellow]kept — {w['why_kept']}[/yellow]"
            table.add_row(
                w["slug"],
                w["branch"],
                w["proof"],
                str(w["behind"]) if w["behind"] is not None else "?",
                verdict,
            )
        ch.print_table(table)

    if remote_data:
        if remote_data["redundant"]:
            table = ch.create_table(
                f"Redundant REMOTE refs — {len(remote_data['redundant'])} "
                f"({'deleted' if yes else 'dry run'}), origin/* judged against {remote_data['base_ref']}",
                [
                    {"name": "origin/…", "style": "cyan"},
                    {"name": "Proof", "style": "white"},
                    {"name": "Was", "style": "dim"},
                    {"name": "PR", "style": "dim"},
                ],
            )
            for br in remote_data["redundant"]:
                table.add_row(br["name"], br["proof"], br["sha"], br["pr"] or "—")
            ch.print_table(table)
        if remote_data["kept"]:
            table = ch.create_table(
                f"Kept on origin — {len(remote_data['kept'])} with work not on {remote_data['base_ref']}",
                [
                    {"name": "origin/…", "style": "cyan"},
                    {"name": "Ahead", "style": "white", "justify": "right"},
                    {"name": "PR", "style": "white"},
                    {"name": "Note", "style": "yellow"},
                ],
            )
            for br in remote_data["kept"]:
                table.add_row(
                    br["name"],
                    str(br["ahead"] if br["ahead"] is not None else "?"),
                    br["pr"] or "—",
                    br["note"] or "",
                )
            ch.print_table(table)

    any_redundant = (
        bool(data["redundant"])
        or bool(remote_data and remote_data["redundant"])
        or any(w["removable"] for w in data["finished_worktrees"])
    )
    any_kept = (
        bool(data["kept"])
        or bool(remote_data and remote_data["kept"])
        or any(not w["removable"] for w in data["finished_worktrees"])
    )
    # A verdict must name what it did NOT judge. Without --remote the origin/* refs were
    # never examined, and "nothing redundant" read as a clean bill while 194 provably-merged
    # remote refs sat on origin (measured). Count them cheaply and say so.
    unjudged = ""
    if not remote:
        refs = _git(["for-each-ref", "--format=%(refname:short)", "refs/remotes/origin/"], root)
        # EXACT names: a suffix test also dropped `origin/release/main`. `origin/HEAD`
        # shortens to plain `origin` on current git.
        not_branches = {"origin", "origin/HEAD", f"origin/{data['default_branch']}"}
        n_remote = sum(
            1
            for ln in (refs.stdout or "").splitlines()
            if ln.strip() and ln.strip() not in not_branches
        )
        if n_remote:
            unjudged = f" ({n_remote} origin/* ref(s) not judged — add --remote)"
    if not any_redundant and not any_kept:
        ch.success(f"Nothing to sweep — only protected branches exist.{unjudged}")
        return
    if not any_redundant:
        ch.success(
            "Nothing redundant among local branches — every one carries work not on "
            f"{data['base_ref']}.{unjudged}"
        )
        return
    if not yes:
        ch.warning(
            "Dry run — nothing deleted.",
            "Every listed branch is provably on the base already. Delete them with: "
            f"navig repo sweep{' --remote' if remote else ''} --yes\n"
            "(each deletion prints its sha; the reflog — and GitHub's refs/pull/N/head — keep the commit)",
        )
        return
    if deleted:
        ch.success(
            f"Deleted {len(deleted)} redundant branch(es).",
            "\n".join(f"{d['name']}  (was {d['sha']}, {d['proof']})" for d in deleted),
        )
    if failed:
        ch.warning(
            f"{len(failed)} not deleted.",
            "\n".join(f"{f['name']}: {f['error']}" for f in failed),
        )
    if remote_deleted:
        ch.success(
            f"Deleted {len(remote_deleted)} redundant remote ref(s) on origin.",
            "\n".join(
                f"origin/{d['name']}  (was {d['sha']}, {d['proof']})" for d in remote_deleted
            ),
        )
    if remote_failed:
        ch.warning(
            f"{len(remote_failed)} remote ref(s) not deleted.",
            "\n".join(f"origin/{f['name']}: {f['error']}" for f in remote_failed),
        )


_BRANCH_TYPES = ("feat", "fix", "chore", "docs", "refactor")
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _new_base_ref(root: Path, default: str) -> str | None:
    """Base for a new worktree: prefer ``origin/<default>`` (latest), else local
    ``<default>``, else None (HEAD). Basing on ``origin/<default>`` — not the
    possibly-behind local checkout — is the whole point of ``new``."""
    for candidate in (f"origin/{default}", default):
        if _git(["rev-parse", "--verify", "--quiet", candidate], root).returncode == 0:
            return candidate
    return None


@repo_app.command("new")
def new_cmd(
    slug: str = typer.Argument(..., help="Kebab-case name, e.g. 'auth-fix' -> feat/auth-fix"),
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
    branch_type: str = typer.Option(
        "feat", "--type", "-t", help=f"Branch type: {'/'.join(_BRANCH_TYPES)}"
    ),
    from_ref: str = typer.Option(
        None, "--from", help="Base ref (default: latest origin/<default-branch>)"
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Create an isolated worktree under .dev/worktrees/ for a parallel session.

    The sanctioned way to run a second/third Claude session: each gets its own
    worktree (own HEAD), so they never collide with the main checkout. The branch
    is based on the LATEST ``origin/<default-branch>`` (fetched first) — not your
    possibly-behind local checkout — then the folder to open is printed. Never
    creates a sibling folder outside the repo.
    """
    from navig import console_helper as ch

    root = _require_root(repo)

    if not _SLUG_RE.match(slug):
        ch.error(
            f"Invalid slug: {slug!r}",
            "Use kebab-case — lowercase letters, digits, single hyphens (e.g. auth-fix).",
        )
        raise typer.Exit(1)
    if branch_type not in _BRANCH_TYPES:
        ch.error(f"Invalid --type {branch_type!r}.", f"One of: {', '.join(_BRANCH_TYPES)}")
        raise typer.Exit(1)

    branch = f"{branch_type}/{slug}"
    wt_dir = root / WORKTREES_RELDIR / slug
    if wt_dir.exists():
        ch.error(
            f"Path already exists: {_display_path(wt_dir, root)}",
            "Pick another slug, or clear leftovers with: navig repo prune",
        )
        raise typer.Exit(1)
    if _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], root).returncode == 0:
        ch.error(f"Branch already exists: {branch}", "Pick another slug or --type.")
        raise typer.Exit(1)

    default = default_branch(root)
    if from_ref is None:
        _git(["fetch", "origin", default], root)  # best-effort; offline is fine
    base = from_ref or _new_base_ref(root, default)

    add_args = ["worktree", "add", str(wt_dir), "-b", branch]
    if base:
        add_args.append(base)
    res = _git(add_args, root, timeout=_GIT_CHECKOUT_TIMEOUT)
    if res.returncode == 124:
        # The tree was killed, so the checkout is partial and git's "initializing" lock
        # is still on it. Say what is on disk and how to clear it — a bare "failed"
        # sent people to `git worktree list`, where it showed as a normal worktree.
        ch.error(
            f"git worktree add did not finish within {_GIT_CHECKOUT_TIMEOUT}s and was killed.",
            f"A PARTIAL checkout is at {wt_dir} (git lists it as locked: initializing).\n"
            f"Clear it with: navig repo remove {slug} --force   then retry.",
        )
        raise typer.Exit(1)
    if res.returncode != 0:
        ch.error("git worktree add failed.", (res.stderr or res.stdout).strip()[:300])
        raise typer.Exit(1)

    if json_out:
        typer.echo(
            json.dumps({"path": str(wt_dir), "branch": branch, "base": base or "HEAD"}, indent=2)
        )
        return

    ch.success(
        f"Worktree ready on {branch} (based on {base or 'HEAD'}).",
        f"Open a Claude Code session in this folder:\n  {wt_dir}\n"
        f"When done: merge {branch} to {default}, then: navig repo remove {slug}",
    )


def live_processes_in(wt_dir: Path, *, skip_pids: set[int] | None = None) -> list[dict]:
    """Processes that are RUNNING FROM *wt_dir* — a dev server, a test runner, a
    shell parked inside it.

    Matched by current directory OR by a command-line argument under the worktree
    (a `next dev` started from `apps/webapp`, a `ts-node src/schema-app.ts` whose
    cwd is the API folder — both live under the worktree). The current process and
    its ancestors are skipped: the shell that runs ``navig repo remove`` is usually
    parked somewhere, and it is not the one being protected.

    Best-effort: psutil is optional and a process can vanish or refuse to be read
    mid-walk; either way the answer is "what could be seen", never an exception.
    """
    try:
        import psutil  # noqa: PLC0415 - optional dependency
    except ImportError:
        return []
    needle = os.path.normcase(str(wt_dir.resolve()))
    # At a separator boundary: a bare prefix test counted `<slug>c/` as inside
    # `<slug>`, refusing a remove over a sibling worktree's processes.
    inside = lambda p: bool(p) and (  # noqa: E731
        os.path.normcase(p) == needle or os.path.normcase(p).startswith(needle + os.sep)
    )
    skip = set(skip_pids or ())
    if not skip:
        try:
            me = psutil.Process(os.getpid())
            skip = {me.pid, *(a.pid for a in me.parents())}
        except (psutil.Error, OSError):
            skip = {os.getpid()}
    found: list[dict] = []
    for proc in psutil.process_iter(["pid", "name"]):
        if proc.info["pid"] in skip:
            continue
        try:
            cwd = proc.cwd()
        except (psutil.Error, OSError):
            cwd = None
        try:
            args = proc.cmdline()
        except (psutil.Error, OSError):
            args = []
        if inside(cwd) or any(inside(a) for a in args):
            found.append({"pid": proc.info["pid"], "name": proc.info["name"] or "?",
                          "cwd": cwd, "hint": next((a for a in args if inside(a)), None)})
    return found


def _unsaved_work(wt_dir: Path) -> tuple[str, str | None] | None:
    """Why this worktree may not be deleted without ``--force`` as ``(why, hint)``, or None.

    The same two questions ``git worktree remove`` asks: modified or untracked files, and
    submodules (their state cannot be judged from here). A check that fails or times out
    is a refusal: "could not ask" never means "clean".
    """
    st = _git(
        ["status", "--porcelain", "--ignore-submodules=none"],
        wt_dir,
        timeout=_GIT_CLEAN_CHECK_TIMEOUT,
    )
    index = _git(["ls-files", "--stage"], wt_dir, timeout=_GIT_CLEAN_CHECK_TIMEOUT)
    for res in (st, index):
        if res.returncode != 0:
            why = (res.stderr or res.stdout).strip()[:300] or f"git exited {res.returncode}"
            return (
                f"could not verify it has no uncommitted work ({why})",
                "Nothing was deleted. Re-run once git responds.",
            )
    if st.stdout.strip():
        return (
            "it contains modified or untracked files",
            "Add --force to discard the worktree's uncommitted changes.",
        )
    if any(line.startswith("160000 ") for line in index.stdout.splitlines()):
        return "it contains submodules", "Add --force to delete them with the worktree."
    return None


def _is_unfinished_removal(root: Path, wt_dir: Path) -> bool:
    """A folder under ``.dev/worktrees/`` git no longer tracks and nothing could be lost from:
    what a removal that was interrupted after unregistering leaves. Same rule as ``prune``."""
    base = os.path.normcase(str((root / WORKTREES_RELDIR).resolve()))
    return (
        wt_dir.is_dir()
        and os.path.normcase(str(wt_dir.resolve().parent)) == base
        and _orphan_live_worktree(wt_dir) is None
    )


def remove_worktree(root: Path, wt_dir: Path, *, force: bool = False) -> dict:
    """Unregister a worktree and delete its folder — the mechanics behind ``navig repo
    remove``, shared with ``navig repo sweep`` so there is ONE remover.

    Returns ``{"removed": bool, "refused": str | None, "leftover_error": str | None,
    "hint": str | None}``. Never raises for a refusal; never removes a dirty worktree
    without *force*.

    **An interrupted removal is finished by running it again.** This used to run ``git
    worktree remove`` under a 300 s limit, and with a full node_modules on a busy disk
    that was too short: git was killed halfway with its ``.git`` marker already deleted,
    the folder stayed registered, and every later run was refused because the marker was
    gone (2026-12-28: twice in one session, seven more in the ledger). Now the questions
    are asked first, the marker goes next, and only then the files, with no time limit.
    From the moment the marker is gone the checks have passed, so a folder without one is
    a removal to finish.

    A lock git left behind is not a lock anyone holds. ``git worktree add`` locks the
    worktree with the reason "initializing" for the length of the checkout and clears it
    on the way out — so one that is still there belongs to an add that DIED (killed at a
    timeout, a crashed session) — but only once it is PROVABLY dead (:func:`add_looks_dead`:
    old enough, nothing running from it). A fresh one may be a ``worktree add`` still
    checking out, whose directory a remove would pull out from under it, so it is refused
    unless *force* says the caller knows the add is gone (``repo add`` says so on its own
    timeout). Uncommitted work is still guarded by the dirty check. Any OTHER reason is a person's deliberate
    ``git worktree lock``, and the honest answer is to name it, not to blame "uncommitted
    changes" for a refusal that has nothing to do with them.
    """
    key = os.path.normcase(str(wt_dir.resolve()))
    listed = list_worktrees(root, strict=True)
    if listed is None:
        # Absence from a listing we could not get proves nothing.
        return {
            "removed": False,
            "refused": "could not verify which worktrees are registered (listing them failed)",
            "leftover_error": None,
            "hint": "Nothing was deleted. Re-run once git responds: git worktree list",
        }
    by_key = {os.path.normcase(str(Path(w["path"]).resolve())): w for w in listed}
    if key not in by_key and not _is_unfinished_removal(root, wt_dir):
        return {
            "removed": False,
            "refused": "not a registered worktree",
            "leftover_error": None,
            "hint": "List them: git worktree list  ·  clean orphaned dirs: navig repo prune",
        }

    lock = by_key[key].get("locked") if key in by_key else None
    if lock == "initializing":
        if not force and not add_looks_dead(wt_dir):
            return {
                "removed": False,
                "refused": "still initializing — a `git worktree add` may be checking it out",
                "leftover_error": None,
                "hint": (
                    f"Re-run once the add finishes (a lock older than {DEAD_ADD_GRACE_MINUTES} "
                    "min with nothing running from it is cleared automatically), or add "
                    "--force if you know the add died."
                ),
            }
        _git(["worktree", "unlock", str(wt_dir)], root)
    elif lock is not None:
        return {
            "removed": False,
            "refused": f"locked (reason: {lock or 'none given'}); git refuses to remove it",
            "leftover_error": None,
            "hint": f"If that lock is yours: git worktree unlock {wt_dir}   then re-run.",
        }

    # A worktree with something RUNNING from it is somebody's live stack — a dev
    # server mid-proof, a test runner, a session parked in it. Git's dirty check
    # cannot see that (a committed tree with a server on it is "clean"), and on
    # 2026-09-20 one session's remove took another session's servers and folder
    # out from under a browser run. Name what is running; --force means "I know".
    if not force:
        live = live_processes_in(wt_dir)
        if live:
            named = ", ".join(f"{p['name']}[{p['pid']}]" for p in live[:6])
            more = f" (+{len(live) - 6} more)" if len(live) > 6 else ""
            return {"removed": False,
                    "refused": f"{len(live)} process(es) are running from it: {named}{more}",
                    "leftover_error": None,
                    "hint": ("Another session's dev server or test run is using this worktree. "
                             "Stop them (or let that session finish), then re-run — "
                             "or add --force if you are certain they are yours and disposable.")}

    marker = wt_dir / ".git"
    if marker.is_dir():
        return {
            "removed": False,
            "refused": "it is a repository of its own (or the main checkout), not a linked worktree",
            "leftover_error": None,
            "hint": None,
        }
    if marker.exists():
        unsaved = None if force else _unsaved_work(wt_dir)
        if unsaved:
            return {
                "removed": False,
                "refused": unsaved[0],
                "leftover_error": None,
                "hint": unsaved[1],
            }
        try:
            marker.unlink()
        except OSError as exc:
            return {
                "removed": False,
                "refused": f"its .git file could not be deleted ({exc.strerror or exc})",
                "leftover_error": None,
                "hint": "Nothing was deleted. Something holds the file open; re-run in a moment.",
            }

    leftover = _rmtree_force(wt_dir) if wt_dir.exists() else None
    _git(["worktree", "prune"], root)  # the marker is gone: this unregisters it
    # One logical identity: a worktree never owns a spaces.json row (the registry
    # write layer refuses new ones), but LEGACY rows exist — drop the removed path's
    # row without tombstoning it, so a future worktree with the same slug can
    # register again. Best-effort: registry trouble never fails a removal.
    if not wt_dir.exists():
        try:
            from navig.spaces import registry as _registry  # noqa: PLC0415

            _registry.forget(str(wt_dir), remember=False)
        except Exception:  # noqa: BLE001 — cleanup is best-effort by design; a locked
            pass           # registry just leaves a row the canonical reader already ignores
    return {
        "removed": not wt_dir.exists(),
        "refused": None,
        "leftover_error": leftover,
        "hint": None,
    }


@repo_app.command("remove")
def remove_cmd(
    slug: str = typer.Argument(..., help="Worktree slug under .dev/worktrees/"),
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
    force: bool = typer.Option(
        False,
        "--force",
        help="Discard uncommitted changes (git refuses a dirty worktree otherwise)",
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Reliably remove a .dev/worktrees/<slug> worktree — unregister + delete.

    ``git worktree remove`` frequently can't delete the folder on Windows (an
    antivirus / indexer briefly holds the fresh checkout), so it unregisters the
    worktree but leaves an orphaned directory behind — the whole reason the pile
    grows. This refuses a *dirty* worktree without ``--force``, so uncommitted
    work is protected, then deletes the folder, retrying with backoff.

    Interrupted halfway? Run the same command again: it carries on.
    """
    from navig import console_helper as ch

    root = _require_root(repo)
    # The slug names ONE direct child of .dev/worktrees/. An absolute path makes Path drop
    # the base, and `..`/separators walk out of it — either way a registered SIBLING
    # worktree passed the membership check and was removed (with --force, its work too).
    # Not _SLUG_RE: worktrees made by other tools may carry names `new` would not mint.
    base = root / WORKTREES_RELDIR
    wt_dir = base / slug
    if (
        not slug
        or slug in (".", "..")
        # Shape checks on the token as typed — never Path(slug): that is an
        # unresolved path (typed-path invariant), and here only the shape matters.
        or os.path.isabs(slug)
        or os.path.splitdrive(slug)[0]
        or any(sep in slug for sep in ("/", "\\"))
        or os.path.normcase(str(wt_dir.resolve().parent)) != os.path.normcase(str(base.resolve()))
    ):
        ch.error(
            f"Invalid worktree slug: {slug!r}",
            f"Name a folder directly under {WORKTREES_RELDIR.as_posix()}/ (see navig repo stale).",
        )
        raise typer.Exit(1)
    out = remove_worktree(root, wt_dir, force=force)
    if out["refused"]:
        ch.error(f"{slug}: {out['refused']}.", out["hint"] or "")
        raise typer.Exit(1)
    leftover = out["leftover_error"]

    if json_out:
        typer.echo(
            json.dumps(
                {"slug": slug, "removed": not wt_dir.exists(), "leftover_error": leftover}, indent=2
            )
        )
        return

    if not wt_dir.exists():
        ch.success(f"Removed worktree {slug}.")
    else:
        ch.warning(
            f"Unregistered {slug}, but its folder is still locked.",
            f"{leftover}\nSomething still holds a file inside it — most often a "
            "shell/editor/terminal whose current directory is in the worktree (cd out of "
            "it), a dev server still running from it, or an antivirus/indexer walking a "
            "fresh checkout. Close or cd out, then re-run `navig repo prune` "
            "(it retries transient locks).",
        )


def _worktree_for_branch(root: Path, branch: str) -> Path | None:
    """The worktree checked out on *branch*, or None."""
    for wt in list_worktrees(root):
        if wt.get("branch") == branch and not wt["is_primary"]:
            return Path(wt["path"])
    return None


def collect_land(root: Path, branch: str, *, github: bool = True, fetch: bool = True) -> dict:
    """Plan the teardown of one MERGED branch: proof, remote ref, worktree.

    Returns what ``land`` would do without doing it. ``proof`` is None when the
    branch is NOT provably on the base — the one case ``land`` refuses, because
    the whole point is to finish a *merged* branch, never to delete unmerged
    work. The proof is the same one :func:`collect_sweep` uses (via
    :func:`_prove_merged`), so ``land`` and ``sweep`` can never disagree about
    what "merged" means.
    """
    default = default_branch(root)
    fetched = False
    if fetch:
        # Prune too: a ref deleted on GitHub must not read as a leaked remote branch.
        fetched = _git(["fetch", "--prune", "origin", default], root, timeout=60).returncode == 0
    base = merge_base_ref(root, default)
    base_tree = _git(["rev-parse", f"{base}^{{tree}}"], root).stdout.strip()

    exists = _git(["rev-parse", "--verify", "--quiet", branch], root).returncode == 0
    sha = _git(["rev-parse", branch], root).stdout.strip() if exists else ""

    pr = None
    github_note: str | None = None
    if github:
        index, github_note = _github_pr_index(root)
        pr = index.get(branch)

    proof = _prove_merged(root, sha, sha, base, base_tree, pr) if exists and sha else None
    remote_ref = f"refs/remotes/origin/{branch}"
    if fetch and _git(["rev-parse", "--verify", "--quiet", remote_ref], root).returncode == 0:
        # The fetch above brought only the default branch. origin/<branch> may have gained
        # commits since the last fetch, and it is deleted on ITS OWN proof below, so read
        # its current tip. Best effort: a failure leaves the cached ref, and the lease on
        # the delete still refuses a tip that moved.
        _git(["fetch", "origin", f"+refs/heads/{branch}:{remote_ref}"], root, timeout=60)
    remote_probe = _git(["rev-parse", "--verify", "--quiet", remote_ref], root)
    remote_exists = remote_probe.returncode == 0
    remote_sha = (remote_probe.stdout or "").strip() if remote_exists else ""
    # The local proof says nothing about origin/<branch>: someone may have pushed work to
    # it after the merge. Its tip is deleted only when it is the proven local tip or holds
    # a proof of its own; otherwise the remote ref is KEPT.
    remote_proof = None
    if remote_sha:
        remote_proof = (
            "same tip"
            if remote_sha == sha and proof
            else _prove_merged(root, remote_sha, remote_sha, base, base_tree, pr)
        )
    wt = _worktree_for_branch(root, branch)
    # Uncommitted work on top of a MERGED branch is still uncommitted work — merge, then
    # start the next thing in the same folder, is an ordinary sequence. land used to remove
    # the worktree with `--force` without looking. Fail CLOSED: a status git could not
    # read counts as dirty, because the cost of a wrong "clean" here is someone's work.
    worktree_dirty = False
    if wt:
        st = _git(["status", "--porcelain"], wt)
        worktree_dirty = st.returncode != 0 or bool(st.stdout.strip())
    ahead = _git(["rev-list", "--count", f"{base}..{branch}"], root) if exists else None

    return {
        "branch": branch,
        "default_branch": default,
        "base_ref": base,
        "fetched": fetched,
        "exists": exists,
        "sha": sha[:9],
        "sha_full": sha,
        "proof": proof,
        "pr": (f"#{pr['number']} {pr['state']}" if pr else None),
        "remote_exists": remote_exists,
        "remote_sha": remote_sha[:9] or None,
        "remote_sha_full": remote_sha or None,
        "remote_proof": remote_proof,
        "worktree": str(wt) if wt else None,
        "worktree_dirty": worktree_dirty,
        "ahead":(int(ahead.stdout.strip() or 0) if ahead and ahead.returncode == 0 else None),
        "github_note": github_note,
    }


@repo_app.command("land")
def land_cmd(
    branch: str = typer.Argument(None, help="Branch to finish (default: the current branch)"),
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Actually tear down (default: dry run — show the plan)"
    ),
    no_github: bool = typer.Option(
        False, "--no-github", help="Skip the GitHub PR lookup (ancestry and tree proofs only)"
    ),
    no_fetch: bool = typer.Option(
        False, "--no-fetch", help="Judge against the cached remote ref without fetching first"
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Finish a MERGED branch completely: delete it locally, on origin, and its worktree.

    The merge-and-delete contract has four steps — merge, delete remote, delete
    local, remove worktree — and only the merge is reliable. ``gh pr merge
    --delete-branch`` run from a linked worktree merges, then FAILS its remote
    delete before it happens (it tries to check out the default branch, which a
    worktree holds); the local branch and worktree then linger. Measured: one
    session left a merged remote ref on four consecutive PRs, and 13 in a week
    elsewhere. This makes the other three steps one verb that always completes.

    It does NOT merge — merging is the reviewed, gated step, and folding it in
    would let an unreviewed branch be deleted. ``land`` REFUSES a branch that is
    not provably already on the base (ancestor tip · identical tree · a MERGED
    PR that landed exactly this tip — the same proofs :func:`collect_sweep` uses),
    so it can never delete unmerged code. Merge first (``gh pr merge`` / the PR UI),
    then ``land`` cleans up. Dry-run by default; the reflog keeps the local
    commit and ``refs/pull/N/head`` keeps the remote one, so ``--yes`` is
    recoverable either way.
    """
    from navig import console_helper as ch

    root = _require_root(repo)
    if not branch:
        branch = (_git(["branch", "--show-current"], root).stdout or "").strip()
        if not branch:
            ch.error("No branch given and HEAD is detached.", "Usage: navig repo land <branch>")
            raise typer.Exit(1)

    if branch == default_branch(root):
        ch.error(f"Refusing to land the default branch ({branch}).")
        raise typer.Exit(1)

    plan = collect_land(root, branch, github=not no_github, fetch=not no_fetch)

    done: dict[str, str] = {}
    failed: dict[str, str] = {}
    # Refused BEFORE step 1, so a dirty worktree never leaves a half-landed branch (remote
    # ref gone, worktree and local branch kept). Checked in dry run too — the plan shown
    # must be the plan that would run.
    refused = (
        f"its worktree ({_display_path(plan['worktree'], root)}) has uncommitted changes"
        if plan["exists"] and plan["proof"] and plan["worktree_dirty"]
        else None
    )
    if refused:
        slug = Path(plan["worktree"]).name
        if json_out:
            typer.echo(json.dumps({**plan, "done": {}, "failed": {}, "dry_run": not yes,
                                   "refused": refused}, indent=2))
        else:
            ch.error(
                f"Refusing to land {branch}: {refused}.",
                "land never discards work. Commit or move it first — or, if it is truly "
                f"disposable: navig repo remove {slug} --force   then re-run land.",
            )
        raise typer.Exit(1)

    if yes and plan["exists"] and plan["proof"]:
        # 1. Remote ref (the step that leaks). refs/pull/N/head keeps it recoverable.
        #    Only a PROVEN remote tip, and leased to it: a push after the plan was read
        #    makes the remote refuse the delete instead of losing that work.
        if plan["remote_exists"] and not plan["remote_proof"]:
            failed["remote"] = (
                f"kept: origin/{branch} is at {plan['remote_sha']}, which is not proven on "
                f"{plan['base_ref']} — inspect it, then delete it by hand if it is finished"
            )
        elif plan["remote_exists"]:
            res = _git(
                _lease_delete_args([{"name": branch, "sha_full": plan["remote_sha_full"]}]),
                root,
                timeout=60,
            )
            (done if res.returncode == 0 else failed)["remote"] = (
                "deleted" if res.returncode == 0 else (res.stderr or res.stdout).strip()[:200]
            )
        # 2. Worktree (before the local branch — git won't delete a checked-out branch).
        #    Through the SAME remover sweep uses, never forced: the dirty refusal above is
        #    the first net, git's own refusal the second.
        if plan["worktree"]:
            out = remove_worktree(root, Path(plan["worktree"]), force=False)
            if out["removed"]:
                done["worktree"] = "removed"
            else:
                failed["worktree"] = out["refused"] or out["leftover_error"] or "not removed"
        # 3. Local branch — through the SAME remover sweep uses, so land inherits the
        #    stale-upstream fix (#1492): `git branch -d` refuses a proven-ancestor branch
        #    whose origin/<branch> was left behind by a rebase, which is exactly the branch
        #    land is finishing. delete_proven_branch re-verifies ancestry and falls back to
        #    -D on that refusal only. Land used raw -d here and would have leaked the local
        #    branch on the very case it exists to clean up.
        ok_del, del_err = delete_proven_branch(
            root, branch, plan["proof"], plan["base_ref"], plan.get("sha_full")
        )
        (done if ok_del else failed)["local"] = (
            f"deleted (was {plan['sha']})"
            if ok_del
            else (del_err or "").strip()[:200]
        )

    if json_out:
        typer.echo(
            json.dumps({**plan, "done": done, "failed": failed, "dry_run": not yes}, indent=2)
        )
        # The payload is the detail; the exit status stays the human mode's contract.
        if not plan["exists"] or not plan["proof"] or failed:
            raise typer.Exit(1)
        return

    if not plan["exists"]:
        ch.error(f"No such branch: {branch}.")
        raise typer.Exit(1)
    if plan["github_note"]:
        ch.dim(f"GitHub: {plan['github_note']}")
    if not plan["fetched"] and not no_fetch:
        ch.warning("Could not fetch origin — judging against the cached remote ref.")

    if not plan["proof"]:
        note = "commits after its merged PR" if (plan["pr"] and "MERGED" in plan["pr"]) else ""
        ch.error(
            f"{branch} is NOT provably on {plan['base_ref']} — refusing to land it.",
            f"{plan['ahead']} commit(s) ahead · PR {plan['pr'] or '—'}"
            + (f" · {note}" if note else "")
            + "\nland finishes a MERGED branch; it never deletes unmerged work. "
            "Land it with `npm run land` (gates once, then merges and cleans up).",
        )
        raise typer.Exit(1)

    targets = []
    if plan["remote_exists"] and plan["remote_proof"]:
        targets.append("origin ref")
    elif plan["remote_exists"]:
        ch.warning(
            f"origin/{branch} ({plan['remote_sha']}) is not proven on {plan['base_ref']} — "
            "it will be KEPT."
        )
    if plan["worktree"]:
        targets.append(f"worktree ({_display_path(plan['worktree'], root)})")
    targets.append(f"local branch (was {plan['sha']})")
    summary = f"{branch} is on {plan['base_ref']} (proof: {plan['proof']}, PR {plan['pr'] or '—'})"

    if not yes:
        ch.info(
            f"Would land {branch}",
            f"{summary}\nWould delete: {', '.join(targets)}.\n"
            "The reflog and refs/pull/N/head keep both recoverable. Run with --yes.",
        )
        return

    if failed:
        ch.warning(
            f"Landed {branch} with {len(failed)} step(s) incomplete.",
            summary
            + "\n"
            + "\n".join(f"{k}: {v}" for k, v in {**done, **failed}.items())
            + (
                "\nA locked worktree clears once its holder cd's out; re-run `navig repo prune`."
                if "worktree" in failed
                else ""
            ),
        )
        raise typer.Exit(1)
    ch.success(
        f"Landed {branch}.",
        summary + "\n" + "\n".join(f"{k}: {v}" for k, v in done.items()),
    )


# ── gates: who holds the machine's heavy-job lanes ───────────────────────────
# The lane protocol is scripts/heavy-slot-lib.mjs, shared by navig's and Schema's
# gates. These mirror its constants, and the liveness rule below must agree with
# its isFree(): a view that calls a lane busy when the queue reuses it (or the
# reverse) is worse than no view.
GATE_MAX_HOLD_S = 3 * 3600  # MAX_HOLD_MS: an older holder file frees its lane
GATE_SLOW_S = 45 * 60  # a push gate is ~13-25 min; past 45 it is worth a look
GATE_TICKET_STALE_S = 30  # TICKET_STALE_MS: a waiter rewrites its ticket every ~2 s
_GATE_LANE_RE = re.compile(r"^(slot|overflow|express|push)-(\d+)\.json$")
_GATE_TICKET_RE = re.compile(r"^ticket-(\d+)-(\d+)\.json$")


def _gate_slot_dir() -> Path:
    env = os.environ.get("NAVIG_SLOT_DIR")
    return Path(env) if env else Path.home() / ".navig" / "slots" / "heavy"


def _gate_dir_state(slot_dir: Path) -> str:
    r"""Can the lane directory be listed? ``ok`` · ``missing`` · ``denied``.

    ``Path.is_dir()`` is not the bare existence check it reads like: Python's
    ``_ignore_error`` forgives ENOENT/ENOTDIR but NOT EACCES, so on a machine
    where the lane directory sits behind an ACL it *raises* instead of answering
    False. That is exactly this environment — ``NAVIG_SLOT_DIR`` points at
    ``C:\ProgramData\navig\slots\heavy`` and a standard user gets WinError 5 —
    and it crashed `navig repo gates` outright on 2026-10-26.

    ``denied`` is deliberately NOT folded into ``missing``. A view that answers
    "0 lanes busy" about a directory it was never allowed to open is a false
    green — worse than no view at all, because the whole point of gates is to
    stop you queueing a fifth job behind four that are already running.
    """
    try:
        return "ok" if slot_dir.is_dir() else "missing"
    except PermissionError:
        return "denied"
    except OSError:
        return "missing"


def _gate_capacity(var: str, default: int, lo: int, hi: int) -> int:
    try:
        n = int(os.environ.get(var, ""))
    except ValueError:
        return default
    return n if lo <= n <= hi else default


def _gate_pid_info(pid: int) -> dict | None:
    """Start time, cwd and ancestor pids of a live *pid*, or None when it is gone."""
    import psutil  # noqa: PLC0415 — core dependency, deferred for `navig help` speed

    try:
        proc = psutil.Process(pid)
        info: dict = {"created": proc.create_time(), "cwd": None, "ancestors": []}
        try:
            info["cwd"] = proc.cwd()
        except (psutil.AccessDenied, psutil.ZombieProcess, OSError):
            pass
        try:
            info["ancestors"] = [p.pid for p in proc.parents()]
        except (psutil.AccessDenied, psutil.ZombieProcess, OSError):
            pass
        return info
    except psutil.AccessDenied:
        # A process owned by another user (the runner service account `navig-ci`): it EXISTS —
        # the lane protocol treats EPERM as alive — so report it alive with unknown details,
        # never as "dead". Showing it dead would call a busy lane free.
        return {"created": None, "cwd": None, "ancestors": [], "other_user": True}
    except (psutil.NoSuchProcess, ValueError):
        return None


def _gate_current_step(cwd: str | None, now: float, pid: int | None = None) -> dict | None:
    """The step a navig gate is on, from the run log it rewrites before every step.

    Read from the process cwd when readable; otherwise from the per-pid mirror every gate
    writes to the machine-wide CI dir (``<ci dir>/runlogs/<pid>.json``) — the only way to see
    a job running under another user (cwd is denied across accounts)."""
    entries = None
    if cwd:
        try:
            entries = json.loads((Path(cwd) / ".dev" / "logs" / "ci-local-last-run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            entries = None
    if entries is None and pid is not None:
        try:
            from navig.commands.repo_ci import ci_dir  # noqa: PLC0415

            mirror = json.loads((ci_dir() / "runlogs" / f"{pid}.json").read_text(encoding="utf-8"))
            entries = mirror.get("steps") if isinstance(mirror, dict) else None
        except (OSError, ValueError, ImportError):
            entries = None
    if entries is None:
        return None
    if not isinstance(entries, list) or not entries or not isinstance(entries[-1], dict):
        return None
    last = entries[-1]
    if last.get("state") != "running":
        return None
    try:
        began = datetime.fromisoformat(str(last["startedAt"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        began = None
    return {
        "name": str(last.get("step") or "?"),
        "minutes": None if began is None else max(0, int((now - began) // 60)),
        "budget_min": last.get("budgetMin"),
    }


def collect_gates(
    slot_dir: Path,
    marker_dir: Path | None,
    *,
    now: float | None = None,
    pid_info=_gate_pid_info,
    dir_state=_gate_dir_state,
) -> dict:
    """Every gate on the machine: lane holders and queued jobs, from any project.

    *pid_info* is injectable so the classification can be tested without real
    processes. States: ``running`` · ``slow`` (past GATE_SLOW_S) · ``reused`` (the
    holder's pid now belongs to a younger process — the queue still counts the lane
    busy, so it is blocked) · ``dead`` / ``expired`` (the queue already treats the
    lane as free; only the file is left) · ``queued`` (waiting for a lane).

    The queue is read from the lane protocol's own TICKETS, which live beside the lane
    files and so are the same whatever directory this runs from. It used to be read
    only from navig's per-checkout gate markers, located through git in the current
    directory: run from a home directory it printed "0 queued" with 18 jobs waiting,
    and from inside the repo it still could not see another project's waiters. The
    markers remain a fallback for a navig gate that has no ticket.

    ``slot_dir`` in the result is the *readability* of the lane directory
    (``ok`` · ``missing`` · ``denied``), never its busy count — see
    :func:`_gate_dir_state`. A caller that cannot read it must say so rather
    than print zeros. ``dir_state`` is injectable so that case is testable
    without forging an ACL, the same way ``pid_info`` fakes a process table.
    """
    now = time.time() if now is None else now
    state = dir_state(slot_dir)
    rows: list[dict] = []
    holder_pids: set[int] = set()
    for f in sorted(slot_dir.glob("*.json")) if state == "ok" else []:
        m = _GATE_LANE_RE.match(f.name)
        if not m:
            continue
        try:
            h = json.loads(f.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue  # released between the glob and the read: the lib's readHolder → null
        except (OSError, ValueError):
            # heavy-slot-lib's readHolder reads a file it cannot parse (mid-write, or left
            # malformed by a crash) as TAKEN, and tryAcquire will not reuse the lane — so it
            # counts busy here too, or the summary says "0/N lanes busy" over a blocked queue.
            rows.append(
                {"lane": f"{m[1]} {m[2]}", "kind": m[1], "state": "unreadable",
                 "holds_lane": True, "file": f.name}
            )
            continue
        try:
            pid = int(h["pid"])
            started = datetime.fromisoformat(str(h["started"]).replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError):
            # Parsed but incomplete: the lib's isFree() frees it, so it is not busy.
            rows.append(
                {"lane": f"{m[1]} {m[2]}", "kind": m[1], "state": "unreadable", "file": f.name}
            )
            continue
        project, _, worktree = str(h.get("repo") or "?").partition("/")
        row = {
            "lane": f"{m[1]} {m[2]}",
            "kind": m[1],
            "project": project,
            "worktree": worktree or None,
            "label": h.get("label") or "",
            "pid": pid,
            "since": started,
            "minutes": max(0, int((now - started) // 60)),
            "step": None,
        }
        info = pid_info(pid)
        if now - started > GATE_MAX_HOLD_S:
            row["state"] = "expired"
        elif info is None:
            row["state"] = "dead"
        elif info["created"] is not None and info["created"] > started + 5:
            # Started after it claimed the lane: a stranger reusing the pid.
            row["state"] = "reused"
        else:
            holder_pids.add(pid)
            row["state"] = "slow" if now - started > GATE_SLOW_S else "running"
            row["other_user"] = bool(info.get("other_user"))
            row["step"] = _gate_current_step(info.get("cwd"), now, pid)
        rows.append(row)

    # Live tickets, oldest first — the order the queue serves them. Live means what the
    # protocol's tickets() means: a heartbeat within TICKET_STALE_MS and a living pid.
    # Read-only: the queue itself removes stale tickets; a view must not.
    queued: list[tuple[float, int, dict]] = []
    queued_pids: set[int] = set()
    for f in sorted(slot_dir.glob("ticket-*.json")) if state == "ok" else []:
        if not _GATE_TICKET_RE.match(f.name):
            continue
        try:
            beat = f.stat().st_mtime
            t = json.loads(f.read_text(encoding="utf-8"))
            pid = int(t["pid"])
            since = float(t["since"]) / 1000
        except (OSError, ValueError, KeyError, TypeError):
            continue  # mid-write or just removed by the queue
        if now - beat > GATE_TICKET_STALE_S or pid in holder_pids or pid_info(pid) is None:
            continue
        project, _, worktree = str(t.get("repo") or "?").partition("/")
        queued_pids.add(pid)
        queued.append((since, pid, {
            "lane": "— (express)" if t.get("express") else "—",
            # Kept as its own field, not parsed back out of the lane cell: an express
            # waiter has a second door to start (see estimate_gate_starts).
            "express": bool(t.get("express")),
            "kind": "queued",
            "project": project,
            "worktree": worktree or None,
            "label": t.get("label") or "",
            "pid": pid,
            "since": since,
            "minutes": max(0, int((now - since) // 60)),
            "state": "queued",
            "step": None,
        }))  # fmt: skip
    rows += [row for _, _, row in sorted(queued, key=lambda q: (q[0], q[1]))]

    if marker_dir is not None and marker_dir.is_dir():
        for f in sorted(marker_dir.glob("*.pid")):
            try:
                pid = int(f.stem)
                marker_started = f.stat().st_mtime
            except ValueError:
                continue
            except OSError:
                continue  # removed while the view was reading it
            if pid in holder_pids or pid in queued_pids:
                continue
            info = pid_info(pid)
            if (
                info is None
                or (info["created"] is not None and info["created"] > marker_started + 5)
                or holder_pids & set(info.get("ancestors") or [])
            ):
                # Gone (reaped on the next count), a stale marker whose PID now belongs
                # to a newer unrelated process, or nested inside a lane holder. Marker
                # files are best-effort hints and may survive a hard-killed gate; PID
                # reuse must not turn one into a permanent phantom queue entry.
                continue
            cwd = info.get("cwd")
            since = info["created"] if info["created"] is not None else marker_started
            rows.append({
                "lane": "—",
                "kind": "queued",
                "project": "navig",
                "worktree": Path(cwd).name if cwd else None,
                "label": "ci-local",
                "pid": pid,
                "since": since,
                "minutes": max(0, int((now - since) // 60)),
                "state": "queued",
                "step": None,
            })  # fmt: skip

    # Defaults mirror heavy-slot-lib.mjs (DEFAULT_SLOTS 4, OVERFLOW 1, EXPRESS 1, PUSH 1); this
    # used to say 3 lanes and ignore the push lane, so a push-lane holder never showed up.
    lanes = _gate_capacity("NAVIG_HEAVY_SLOTS", 4, 1, 64)
    overflow = _gate_capacity("NAVIG_HEAVY_OVERFLOW", 1, 0, 8)
    express = _gate_capacity("NAVIG_HEAVY_EXPRESS", 1, 0, 4)
    push = _gate_capacity("NAVIG_HEAVY_PUSH", 1, 0, 4)
    busy_states = {"running", "slow", "reused"}

    def _busy(r: dict, kind: str) -> bool:
        return r.get("kind") == kind and (r["state"] in busy_states or bool(r.get("holds_lane")))

    return {
        "gates": rows,
        "slot_dir": state,
        "lanes": lanes,
        "overflow": overflow,
        "express": express,
        "push": push,
        "push_busy": sum(1 for r in rows if _busy(r, "push")),
        "lanes_busy": sum(1 for r in rows if _busy(r, "slot")),
        "overflow_busy": sum(1 for r in rows if _busy(r, "overflow")),
        "express_busy": sum(1 for r in rows if _busy(r, "express")),
        "queued": sum(1 for r in rows if r["state"] == "queued"),
    }


def _gate_marker_dir(root: Path | None) -> Path | None:
    """`.dev/logs/ci-running` under the MAIN checkout — shared by every worktree."""
    if root is None:
        return None
    res = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], root)
    if res.returncode != 0 or not res.stdout.strip():
        return None
    return Path(res.stdout.strip()).parent / ".dev" / "logs" / "ci-running"


#: When a label has no history yet: a push gate is ~13-25 min, so assume the high end.
GATE_DEFAULT_HOLD_S = 25 * 60


def gate_typical_hold(history: Path, *, window: int = 30) -> tuple[dict[str, float], float]:
    """Median seconds a lane was held, per label and overall, from the newest *window* runs
    of each label in the lane protocol's history.jsonl. Never raises."""
    import statistics

    per: dict[str, list[float]] = {}
    try:
        lines = history.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            h = json.loads(line)
            a = datetime.fromisoformat(str(h["started"]).replace("Z", "+00:00")).timestamp()
            b = datetime.fromisoformat(str(h["ended"]).replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        if b > a:
            per.setdefault(str(h.get("label") or ""), []).append(b - a)
    medians = {k: statistics.median(v[-window:]) for k, v in per.items() if v}
    every = [d for v in per.values() for d in v[-window:]]
    return medians, (statistics.median(every) if every else GATE_DEFAULT_HOLD_S)


def estimate_gate_starts(rows: list[dict], lanes: int, holds: dict[str, float], fallback: float,
                         *, now: float, express: int = 0) -> None:
    """Set ``eta_s`` (seconds until it starts) on every queued row, in place.

    A simple, honest model: each busy lane frees after the typical hold for ITS label minus
    the time already spent; queued gates take the earliest free lane in queue order and then
    hold it for their own label's typical time. It is an estimate — the column says so.

    TWO pools, because ``heavy-slot-lib.mjs`` serves two: the main lanes (slot + overflow)
    take anyone, and the express lanes take ONLY express waiters, counting express tickets
    ahead. An express waiter also takes a free main lane (the protocol prefers one, to keep
    the express lanes open), so its ETA is the earlier of the two — modelling only the main
    pool would quote it a wait it will not have.
    """
    hold = lambda r: holds.get(r.get("label") or "", fallback)  # noqa: E731
    free_at = sorted(
        max(0.0, hold(r) - (now - r["since"]))
        for r in rows
        if r.get("kind") in ("slot", "overflow") and r.get("state") in ("running", "slow", "reused") and r.get("since")
    )
    free_at += [0.0] * max(0, lanes - len(free_at))
    busy_express = sum(
        1 for r in rows if r.get("kind") == "express" and r.get("state") in ("running", "slow", "reused")
    )
    expr_free_at = [0.0] * max(0, express - busy_express)
    for r in rows:
        if r.get("state") != "queued":
            continue
        free_at.sort()
        start = free_at[0]
        expr_start = None
        if r.get("express") and expr_free_at:
            expr_free_at.sort()
            expr_start = expr_free_at[0]
        if expr_start is not None and expr_start < start:
            r["eta_s"] = expr_start
            expr_free_at[0] = expr_start + hold(r)
        else:
            r["eta_s"] = start
            free_at[0] = start + hold(r)


_GATE_STATE_CELL = {
    "running": "[green]● running[/green]",
    "slow": "[yellow]● slow[/yellow]",
    "queued": "[cyan]◌ queued[/cyan]",
    "reused": "[red]✗ reused[/red]",
    "dead": "[dim]○ dead[/dim]",
    "expired": "[dim]○ expired[/dim]",
    "unreadable": "[yellow]? unreadable[/yellow]",
}


@repo_app.command("gates")
def gates_cmd(
    project: str = typer.Argument(
        None, help="Show only this project's gates, by name (navig, schema, …). Default: every project."
    ),
    repo: str = typer.Option(None, "--repo", help="Repo whose gate markers to include (default: current directory)"),
    watch: float = typer.Option(0, "--watch", "-w", help="Redraw every N seconds until Ctrl-C (0 = once)"),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
    prs: bool = typer.Option(False, "--prs", help="This repository's view: open PRs, their gate-result, the land queue"),
    no_github: bool = typer.Option(False, "--no-github", help="Local lanes only: skip runners, checks and spend (offline)"),
    deep: bool = typer.Option(False, "--deep", help="Also sample the disk queue (~1 s) for the bottleneck"),
) -> None:
    """Show every CI gate on this machine: lanes, runners, bottleneck, spend — or PR checks with --prs.

    \b
    Fleet (default): heavy lanes, self-hosted runners (free/busy/offline), Actions jobs,
    the bottleneck, a history-based ETA (only when dependable) and GitHub spend vs budget.
    Repository (--prs): each open PR's gate-result, the async land queue, the last landed
    commit and why a landing is blocked.

    \b
    Examples:
      navig repo gates               # the whole machine, from any folder
      navig repo gates schema        # only Schema's lanes
      navig repo gates --prs         # this repo: PR checks + land queue
      navig repo gates --watch 5     # live view, redrawn every 5 s
    """
    from navig.commands import repo_ci  # noqa: PLC0415 — deferred (GitHub plumbing)

    root = resolve_repo_root(repo)

    def _snapshot() -> dict:
        now = time.time()
        data = collect_gates(_gate_slot_dir(), _gate_marker_dir(root), now=now)
        holds, fallback = gate_typical_hold(_gate_slot_dir() / "history.jsonl")
        estimate_gate_starts(data["gates"], data["lanes"] + data["overflow"], holds, fallback, now=now,
                             express=data.get("express", 0))
        queued = [r for r in data["gates"] if r["state"] == "queued"]
        for i, r in enumerate(queued, 1):
            r["position"] = i
        if project:
            want = project.lower()
            data["gates"] = [r for r in data["gates"] if (r.get("project") or "").lower() == want]
        data["filter"] = project
        if prs:
            data["repo_view"] = repo_ci.build_repo_view(repo_ci.repo_slug(root))
        else:
            data["fleet"] = repo_ci.build_fleet(data, repo=repo_ci.repo_slug(root), github=not no_github, deep=deep)
        return data

    if json_out:
        if watch:
            typer.echo("--watch cannot be combined with --json.", err=True)
            raise typer.Exit(2)
        typer.echo(json.dumps(_snapshot(), indent=2))
        return
    if not watch:
        _render_gates(_snapshot())
        return
    from navig import console_helper as ch

    try:
        while True:
            data = _snapshot()
            ch.console.clear()
            _render_gates(data)
            ch.dim(f"refreshing every {watch:g}s · Ctrl-C to stop")
            time.sleep(max(1.0, watch))
    except KeyboardInterrupt:
        return


def _fmt_eta(seconds: float | None) -> str:
    if seconds is None:
        return "[dim]—[/dim]"
    if seconds < 60:
        return "[green]next[/green]"
    m = int(seconds // 60)
    return f"~{m}m" if m < 90 else f"~{m // 60}h{m % 60:02d}"


def _render_gates(data: dict) -> None:
    """The lanes table, then the fleet block — or, with --prs, this repo's PR view alone."""
    from navig.commands import repo_ci  # noqa: PLC0415

    if "repo_view" in data:
        repo_ci.render_repo_view(data["repo_view"])
        return
    _render_lanes(data)
    if "fleet" in data:
        repo_ci.render_fleet(data["fleet"])


def _render_lanes(data: dict) -> None:
    from navig import console_helper as ch
    from navig.console_helper import Table

    express_part = f"express {data['express_busy']}/{data['express']} · " if data.get("express") else ""
    push_part = f"push {data.get('push_busy', 0)}/{data['push']} · " if data.get("push") else ""
    if data.get("slot_dir") == "denied":
        # Never print "0/4 lanes busy" for a directory we were not allowed to open:
        # that reads as "the machine is free" precisely when we cannot see the gates.
        lane_line = (
            "lanes UNKNOWN — lane dir unreadable · "
            f"{data['queued']} queued (repo markers only)"
        )
    else:
        lane_line = (
            f"{data['lanes_busy']}/{data['lanes']} lanes busy · "
            f"overflow {data['overflow_busy']}/{data['overflow']} · {express_part}{push_part}{data['queued']} queued"
        )
    if data.get("filter"):
        lane_line += f" · showing {data['filter']} ({len(data['gates'])})"
    if data.get("slot_dir") == "denied":
        ch.warning(
            f"Lane directory unreadable: {_gate_slot_dir()}",
            "ACL denied (WinError 5) — counts are UNKNOWN, not free. Re-run from an elevated shell to see real lanes.",
        )
    if not data["gates"]:
        # The sentence already names the filter, so drop the trailing "· showing …" —
        # kept as it was, the project appeared twice and the line wrapped at 120 columns.
        head = f"No gates{' for ' + data['filter'] if data.get('filter') else ''} running or queued."
        ch.info(f"{head} {lane_line.split(' · showing')[0]}")
        return

    # Compact by design: a normal 120-column terminal must show every column. Every
    # column but Step is sized to its widest cell; Step gets exactly what is left (Rich
    # otherwise shrinks ALL columns together, so "Project" read "Pr…" at 120 columns).
    from rich.text import Text

    heads = ["#", "Project", "Worktree", "Gate", "State", "Since", "Min", "ETA", "PID", "Step"]
    rows_out: list[list[str]] = []
    for r in data["gates"]:
        step = r.get("step")
        step_cell = "[dim]—[/dim]"
        if step:
            spent = "?" if step["minutes"] is None else str(step["minutes"])
            budget = f"/{step['budget_min']}m" if step.get("budget_min") else "m"
            step_cell = f"[dim]{spent}{budget}[/dim] {step['name']}"
        if r["state"] == "queued":
            pos = str(r.get("position", ""))
        else:
            lane = r.get("lane") or ""
            pos = f"[dim]{lane.replace('slot ', 's').replace('overflow ', 'o').replace('express ', 'e').replace('push ', 'p')}[/dim]"
        since = datetime.fromtimestamp(r["since"]).strftime("%H:%M") if r.get("since") else "—"
        worktree = r.get("worktree") or "[dim]main[/dim]"
        label = r.get("label") or ""
        rows_out.append([
            pos, r.get("project") or "?",
            worktree if Text.from_markup(worktree).cell_len <= 20 else worktree[:19] + "…",
            label if len(label) <= 14 else label[:13] + "…",
            (_GATE_STATE_CELL.get(r["state"], r["state"]) + (" [dim](other user)[/dim]" if r.get("other_user") else "")),
            since, str(r.get("minutes", "?")),
            _fmt_eta(r.get("eta_s")) if r["state"] == "queued" else "", str(r.get("pid") or ""), step_cell,
        ])
    widths = [max([len(heads[i])] + [Text.from_markup(row[i]).cell_len for row in rows_out]) for i in range(9)]
    pad = 2  # padding=(0, 1): Rich counts one space each side INSIDE a column's width
    keep = list(range(9))
    # A narrow window drops the least useful columns WHOLE (PID, then Since, then Gate)
    # rather than letting Rich shave every column into "Pr…".
    for optional in ("PID", "Since", "Gate"):
        if ch.console.width - sum(widths[i] + pad for i in keep) - pad >= 12:
            break
        keep.remove(heads.index(optional))
    step_w = max(8, ch.console.width - sum(widths[i] + pad for i in keep) - pad - 1)

    table = Table(box=None, show_header=True, padding=(0, 1))
    for i in keep:
        h = heads[i]
        table.add_column(h, no_wrap=True, width=widths[i] + pad,
                         justify="right" if h in ("#", "Min", "ETA", "PID") else "left",
                         style="cyan" if h == "Project" else None)
    table.add_column("Step", no_wrap=True, overflow="ellipsis", width=step_w + pad)
    for row in rows_out:
        table.add_row(*[row[i] for i in keep], row[9])
    ch.console.print(table)

    nudge = lane_line
    if any(r["state"] == "reused" for r in data["gates"]):
        nudge += " · a reused pid blocks a lane for up to 3h — delete its file in " + str(_gate_slot_dir())
    elif data["queued"]:
        nudge += " · ETA ≈ typical lane time per gate · push with npm run push"
    ch.dim(nudge)


@repo_app.command("ui-health")
def ui_health_cmd(
    mode: str = typer.Option(
        "dark", "--mode", help="dark: pixels + contrast · light: contrast only · app: whole-app matrix"
    ),
    repo: str = typer.Option(None, "--repo", help="Checkout to measure (default: current directory)"),
    out_dir: str = typer.Option(
        None, "--out-dir", help="Report directory (default: <checkout>/.dev/reports/nightly)"
    ),
    no_wait: bool = typer.Option(
        False, "--no-wait", help="Start now instead of waiting for the sweep-free HH:15 window"
    ),
    no_install: bool = typer.Option(
        False, "--no-install", help="Skip `bun install` in apps/os (deps already current)"
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable summary"),
) -> None:
    """Write the NAVIG OS interface-health report (pixel drift + contrast) for a checkout.

    What the nightly scheduled task runs (``~/.navig/nightly/ui-health2.cmd`` is a shim
    for it). Waits for the HH:15 window the hourly browser sweeps leave free, gives
    ``apps/os`` its OWN ``bun install`` (removing a leftover node_modules junction to the
    main checkout — that is what blanked all 183 surfaces on 2026-12-11), then runs
    ``scripts/os-ui-health.mjs``. Exits with the report's exit code.
    """
    from navig import console_helper as ch
    from navig.commands import repo_ui_health as uih

    if mode not in uih.MODES:
        ch.error(f"--mode must be one of {', '.join(uih.MODES)}, got {mode!r}")
        raise typer.Exit(2)
    from navig.platform.paths import invocation_cwd, resolve_user_path

    # The checkout's OWN root: _require_root maps a linked worktree back to the main tree,
    # which measured the wrong checkout on 2026-12-13 (179 of 180 surfaces "drifted").
    start = resolve_user_path(repo) if repo else invocation_cwd()
    root = uih.checkout_root(start) if start.is_dir() else None
    if root is None:
        ch.error(f"Not inside a git checkout: {start}", "Pass --repo <checkout>.")
        raise typer.Exit(1)
    # A typed --out-dir resolves where the operator typed it, not in the active space
    # navig chdir'd into (tests/quality/test_typed_paths_are_resolved.py).
    out = resolve_user_path(out_dir) if out_dir else root / ".dev" / "reports" / "nightly"
    summary: dict = {"mode": mode, "root": str(root), "out_dir": str(out), "waited_s": 0}

    start = None if no_wait else uih.next_window_start(datetime.now())
    if start is not None:
        wait_s = max(0, int((start - datetime.now()).total_seconds()))
        if not json_out:
            ch.info(f"waiting for the sweep-free window until {start:%H:%M} ({wait_s}s)")
        time.sleep(wait_s)
        summary["waited_s"] = wait_s

    if not no_install:
        deps = uih.prepare_dependencies(root)
        summary.update(deps)
        if deps["error"] or deps["install_rc"] != 0:
            msg = deps["error"] or f"bun install exited {deps['install_rc']}"
            if json_out:
                typer.echo(json.dumps({**summary, "report_rc": None}, indent=2))
            else:
                ch.error(f"apps/os dependencies not ready: {msg}", "Run `bun install` in apps/os and retry.")
            raise typer.Exit(1)
        if deps["junction_removed"] and not json_out:
            ch.warning("removed a node_modules junction to another checkout (link only)")

    try:
        rc = uih.run_report(root, mode, out)
    except FileNotFoundError as e:
        ch.error(str(e), "This checkout predates the report script.")
        raise typer.Exit(1) from None
    summary["report_rc"] = rc
    if json_out:
        typer.echo(json.dumps(summary, indent=2))
    elif rc == 0:
        ch.success(f"ui-health {mode} report written → {out / 'ui.md'}")
    else:
        ch.error(f"ui-health {mode} report exited {rc}", f"Log above · report: {out / 'ui.md'}")
    raise typer.Exit(rc)


lock_app = typer.Typer(
    help="Inspect / release the main-checkout agent lock (.dev/agent.lock)",
    invoke_without_command=True,
    no_args_is_help=False,
)
repo_app.add_typer(lock_app, name="lock")


def _ctx_repo(ctx: typer.Context) -> str | None:
    """The group-level ``--repo`` stashed by the lock callback, if any."""
    return (ctx.obj or {}).get("repo") if ctx.obj else None


@lock_app.callback()
def lock_default(
    ctx: typer.Context,
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
) -> None:
    """Inspect / release the main-checkout agent lock (.dev/agent.lock)."""
    ctx.obj = {"repo": repo}
    if ctx.invoked_subcommand is None:
        _print_lock_status(_require_root(repo))


def _print_lock_status(root: Path) -> None:
    from navig import console_helper as ch

    st = lock_state(read_lock(root))
    if st["state"] == "free":
        ch.success("Lock free — no agent holds the main checkout.")
        return
    colour = "yellow" if st["state"] == "stale" else "cyan"
    ch.info(
        f"Lock [{colour}]{st['state']}[/{colour}] — session {st.get('session', '?')} "
        f"(age {st.get('age_minutes', '?')}m, branch {st.get('branch') or '?'})",
        f"file: {lock_path(root)}",
    )
    if st["state"] == "stale":
        ch.dim("Stale (past TTL) — safe to release: navig repo lock release")


@lock_app.command("status")
def lock_status_cmd(
    ctx: typer.Context,
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
) -> None:
    """Show who holds the main-checkout agent lock."""
    _print_lock_status(_require_root(repo or _ctx_repo(ctx)))


@lock_app.command("check")
def lock_check_cmd(
    ctx: typer.Context,
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
) -> None:
    """Exit 1 when ANOTHER live session holds the main checkout. Built for the pre-commit hook.

    ``status`` reports for a human, ``check`` reports for a hook. Two agents in one checkout
    is how staged files get swept into somebody else's commit and how a push fails on files
    its author never wrote, so the losing session refuses BEFORE committing rather than
    discovering it after. Free, stale, and this session's own lock all pass — the point is
    other sessions, not friction.
    """
    root = _require_root(repo or _ctx_repo(ctx))
    from navig import console_helper as ch

    # The lock guards the MAIN checkout. A commit made inside a linked worktree is the very
    # thing the refusal below tells a losing session to do — refusing it too left no way to
    # commit at all while any other session held main (measured 2026-10-24).
    if not (repo or _ctx_repo(ctx)) and (wt := _linked_worktree_root(invocation_cwd())) is not None:
        ch.dim(f"agent lock: not applicable — {wt} is a linked worktree, not the main checkout")
        return
    lock = read_lock(root)
    st = lock_state(lock)
    if st["state"] != "held" or lock_is_ours(lock):
        ch.dim("agent lock: clear — this checkout is yours to commit in")
        return
    ch.warning(
        f"another session holds this checkout (session {st.get('session', '?')}, "
        f"age {st.get('age_minutes', '?')}m, branch {st.get('branch') or '?'})",
        "One task, one worktree: `navig repo new <slug>`, then commit there.",
    )
    ch.dim(
        "That session gone? navig repo lock release --force  ·  "
        "NAVIG_SKIP_AGENT_LOCK=1 to commit anyway"
    )
    raise typer.Exit(1)


@lock_app.command("release")
def lock_release_cmd(
    ctx: typer.Context,
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
    force: bool = typer.Option(
        False,
        "--force",
        help="Release a fresh lock held by ANOTHER session (that agent may be live!)",
    ),
) -> None:
    """Release the agent lock.

    Stale locks and this session's own lock release freely; a fresh lock held by
    a DIFFERENT session needs ``--force``.
    """
    root = _require_root(repo or _ctx_repo(ctx))
    from navig import console_helper as ch

    lock = read_lock(root)
    st = lock_state(lock)
    if st["state"] == "free":
        ch.info("Lock already free.")
        return
    ours = lock_is_ours(lock)
    if st["state"] == "held" and not force and not ours:
        ch.warning(
            f"Lock is fresh (age {st.get('age_minutes', '?')}m) — another agent may be live.",
            "Re-run with --force only if you are sure that session is gone.",
        )
        raise typer.Exit(1)
    try:
        lock_path(root).unlink()
        ch.success("Lock released (it was this session's own)." if ours else "Lock released.")
    except OSError as exc:
        ch.error("Could not remove lock file.", str(exc))
        raise typer.Exit(1) from exc


# ── guard installer ──────────────────────────────────────────────────────────
#
# Installs the multi-agent repo guard (the agent-lock + session-briefing
# Claude Code hooks) into ANY git repo. Hook sources ship inside the wheel as
# the ``navig.guard`` package; this writes machine-local wiring, so it must be
# run once per machine per repo.

_GUARD_HOOKS_SUBDIR = Path(".claude") / "hooks"
_GUARD_SETTINGS_SUBDIR = Path(".claude") / "settings.json"
# Claude Code expands this in hook commands to the project root — it is what makes
# .claude/settings.json portable, and therefore committable.
_GUARD_PROJECT_DIR = "${CLAUDE_PROJECT_DIR}"
# EVERY tool, not only the mutating ones: the hook's heartbeat is what keeps the holder's
# lock fresh, and a session that spends the TTL in Read/Grep/Glob is still at work — with
# an edit/shell-only matcher it went stale after LOCK_TTL_MINUTES and another session took
# the main checkout over. The script exempts non-edit, non-shell tools and only refreshes.
_GUARD_MATCHER = "*"


def _guard_interpreter() -> str:
    """Shell name of a Python interpreter available on this machine's PATH."""
    import shutil

    for name in ("python", "python3"):
        if shutil.which(name):
            return name
    return "python"


def _guard_hook_entries(root: Path) -> dict[str, dict]:
    """The three settings.json hook entries for a repo rooted at ``root``.

    Paths use Claude Code's ``${CLAUDE_PROJECT_DIR}`` placeholder (officially supported
    in hook commands; expands to the project root) instead of machine-absolute paths.

    That is the whole point: with absolute paths ``.claude/settings.json`` could not be
    committed, so every clone of a guarded repo silently had NO guard until someone
    remembered to run ``navig repo guard install``. Nobody remembers. A portable file can
    be committed once, and every clone is guarded with zero setup.

    Fails CLOSED if the placeholder ever fails to expand: python exits 2 on a missing
    file, and Claude Code treats a PreToolUse exit 2 as a BLOCK — loud, never silently
    inert.
    """
    py = _guard_interpreter()
    hooks = _GUARD_HOOKS_SUBDIR.as_posix()
    lock_script = f"{_GUARD_PROJECT_DIR}/{hooks}/agent_lock.py"
    start_script = f"{_GUARD_PROJECT_DIR}/{hooks}/session_start.py"

    def entry(command: str, timeout: int, matcher: str | None = None) -> dict:
        e: dict = {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}
        if matcher:
            e = {"matcher": matcher, **e}
        return e

    return {
        "PreToolUse": entry(f'{py} "{lock_script}"', 15, _GUARD_MATCHER),
        "SessionEnd": entry(f'{py} "{lock_script}"', 15),
        "SessionStart": entry(f'{py} "{start_script}"', 30),
    }


_GUARD_MARKERS = {
    "PreToolUse": "agent_lock.py",
    "SessionEnd": "agent_lock.py",
    "SessionStart": "session_start.py",
}


def _guard_event_wired(settings: dict, event: str) -> bool:
    """True when some hook command for ``event`` already references our script."""
    marker = _GUARD_MARKERS[event]
    for entry in settings.get("hooks", {}).get(event, []) or []:
        for h in entry.get("hooks", []) or []:
            if marker in str(h.get("command", "")):
                return True
    return False


def _guard_expand(raw: str, root: Path) -> str:
    """Substitute Claude Code's project-dir placeholder the way Claude Code does."""
    return raw.replace("${CLAUDE_PROJECT_DIR}", root.as_posix()).replace(
        "$CLAUDE_PROJECT_DIR", root.as_posix()
    )


def _guard_script_state(root: Path, settings: dict, name: str) -> tuple[str, str | None]:
    """Resolve a hook script's state: ``(current|outdated|missing, path)``.

    **The wiring decides.** Whatever ``settings``' hook commands point at is what Claude
    Code actually executes, so that path's content is the state — an unwired leftover in
    the standard ``.claude/hooks/`` location must not mask it in either direction. Measured
    on this repo (2026-10-20): settings wire ``scripts/agent-hooks/``, whose file matched
    the template byte for byte, while an older copy sat in ``.claude/hooks/`` — the old
    order reported the healthy guard "outdated" and told the operator to re-install, and
    the reverse wiring order would have reported a stale running hook "current". A guard
    report that can only be wrong about its own health is worthless.

    ``.claude/hooks/`` is still consulted when nothing wired exists, so a standard install
    that lost its settings reads as its own state rather than "missing".

    Resolves ``${CLAUDE_PROJECT_DIR}`` against *root* exactly as Claude Code does —
    without this, a portable (committed) wiring would resolve to a literal
    ``${CLAUDE_PROJECT_DIR}/…`` path, and ``guard status`` would report a perfectly
    healthy guard as "missing".
    """
    from navig.guard import template_text

    template = template_text(name)
    pattern = re.compile(r'"([^"]*' + re.escape(name) + r')"|(\S*' + re.escape(name) + r")")
    wired: list[Path] = []
    for entries in (settings.get("hooks", {}) or {}).values():
        for entry in entries or []:
            for h in entry.get("hooks", []) or []:
                m = pattern.search(str(h.get("command", "")))
                if not m:
                    continue
                raw = _guard_expand(m.group(1) or m.group(2), root)
                p = Path(raw)
                if not p.is_absolute():
                    p = root / p
                if p not in wired:
                    wired.append(p)
    # Wired first — it is what runs. Only an entirely absent wiring falls back to the
    # standard location, which is then the best available answer rather than "missing".
    for cand in [*wired, root / _GUARD_HOOKS_SUBDIR / name]:
        try:
            if cand.exists():
                state = "current" if cand.read_text(encoding="utf-8") == template else "outdated"
                return state, str(cand)
        except OSError:
            continue
    return "missing", None


def _guard_target_root(repo: str | None) -> Path:
    root = resolve_repo_root(repo)
    if root is None:
        from navig import console_helper as ch

        ch.error(
            "Target is not inside a git repository.",
            f"{repo or Path.cwd()} — pass --repo <path>, or set NAVIG_REPO / CLAUDE_PROJECT_DIR.",
        )
        raise typer.Exit(1)
    return root


def _guard_load_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        from navig import console_helper as ch

        ch.error(f"{path} is not valid JSON - fix it first (refusing to overwrite).", str(exc))
        raise typer.Exit(1) from exc
    if not isinstance(data, dict):
        from navig import console_helper as ch

        ch.error(f"{path} must contain a JSON object.")
        raise typer.Exit(1)
    return data


def _guard_ensure_gitignore(root: Path) -> bool:
    """Ensure ``.dev/`` (lock + worktrees home) is gitignored. True if changed."""
    gi = root / ".gitignore"
    lines = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    if any(ln.strip().rstrip("/") == ".dev" for ln in lines):
        return False
    lines += ["", "# navig repo guard (agent lock + worktrees)", ".dev/"]
    gi.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


guard_app = typer.Typer(
    help="Install the multi-agent repo guard (agent-lock + session-briefing hooks) into a repo",
    no_args_is_help=True,
)
repo_app.add_typer(guard_app, name="guard")


@guard_app.command("install")
def guard_install_cmd(
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
) -> None:
    """Install the guard hooks + Claude Code wiring into a git repo.

    Idempotent: re-running refreshes hook scripts to the current templates and leaves
    existing wiring untouched. The wiring is PORTABLE (``${CLAUDE_PROJECT_DIR}``), so
    commit ``.claude/hooks/`` + ``.claude/settings.json`` once and every clone is guarded
    with no per-machine step.
    """
    from navig import console_helper as ch
    from navig.guard import HOOK_FILES, template_text

    root = _guard_target_root(repo)
    hooks_dir = root / _GUARD_HOOKS_SUBDIR
    hooks_dir.mkdir(parents=True, exist_ok=True)

    for name in HOOK_FILES:
        target = hooks_dir / name
        content = template_text(name)
        if target.exists() and target.read_text(encoding="utf-8") == content:
            ch.dim(f"unchanged  {_display_path(target, root)}")
            continue
        state = "updated " if target.exists() else "written "
        target.write_text(content, encoding="utf-8")
        ch.info(f"{state}  {_display_path(target, root)}")

    settings_path = root / _GUARD_SETTINGS_SUBDIR
    settings = _guard_load_settings(settings_path)
    hooks_cfg = settings.setdefault("hooks", {})
    wired_now = []
    for event, entry in _guard_hook_entries(root).items():
        if _guard_event_wired(settings, event):
            continue
        hooks_cfg.setdefault(event, []).append(entry)
        wired_now.append(event)
    # Upgrade an existing install's PreToolUse wiring to the all-tools matcher; an older
    # one matched only edit/shell tools, so a reading session's lock went stale.
    for existing in hooks_cfg.get("PreToolUse", []) or []:
        ours = any(
            _GUARD_MARKERS["PreToolUse"] in str(h.get("command", ""))
            for h in existing.get("hooks", []) or []
        )
        if ours and existing.get("matcher") != _GUARD_MATCHER:
            existing["matcher"] = _GUARD_MATCHER
            if "PreToolUse" not in wired_now:
                wired_now.append("PreToolUse")
    if wired_now:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        ch.info(f"wired     {_display_path(settings_path, root)} ({', '.join(wired_now)})")
    else:
        ch.dim(f"unchanged  {_display_path(settings_path, root)} (already wired)")

    if _guard_ensure_gitignore(root):
        ch.info("appended  .dev/ to .gitignore (lock file + worktrees home)")

    # The wiring is portable now, so the useful warning is the OPPOSITE of the old one:
    # a gitignored settings.json means every fresh clone of this repo starts UNGUARDED,
    # which is exactly how a guard ends up protecting nobody.
    ignored = _git(["check-ignore", "-q", str(settings_path)], root).returncode == 0
    if ignored:
        ch.warning(
            ".claude/settings.json is gitignored - every fresh clone will be UNGUARDED.",
            "The wiring is portable (${CLAUDE_PROJECT_DIR}); commit it (and "
            ".claude/hooks/) so the guard travels with the repo.",
        )
    else:
        # A repo that ignores `.claude/*` but re-includes only settings.json commits the
        # wiring WITHOUT the scripts it points at: a fresh clone's PreToolUse hook then
        # exits 2 (file not found), which Claude Code treats as BLOCK on every edit.
        ignored_hooks = [
            name for name in HOOK_FILES
            if _git(["check-ignore", "-q", str(hooks_dir / name)], root).returncode == 0
        ]
        if ignored_hooks:
            ch.warning(
                f".claude/hooks/ script(s) are gitignored: {', '.join(ignored_hooks)} - a "
                "fresh clone gets wiring to MISSING scripts and every edit is blocked.",
                "Un-ignore and commit .claude/hooks/ together with .claude/settings.json.",
            )

    ch.success(
        "Repo guard installed.",
        "Applies to NEW Claude Code sessions in this repo (running ones may need a restart). "
        "Verify anytime: navig repo guard status",
    )


@guard_app.command("status")
def guard_status_cmd(
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Show whether the guard is installed and wired in a repo."""
    from navig.guard import HOOK_FILES

    root = _guard_target_root(repo)
    settings_path = root / _GUARD_SETTINGS_SUBDIR
    try:
        settings = _guard_load_settings(settings_path)
    except typer.Exit:
        settings = {}

    scripts: dict[str, str] = {}
    script_paths: dict[str, str | None] = {}
    for name in HOOK_FILES:
        state, path = _guard_script_state(root, settings, name)
        scripts[name] = state
        script_paths[name] = path

    events = {ev: _guard_event_wired(settings, ev) for ev in _GUARD_MARKERS}

    data = {
        "root": str(root),
        "scripts": scripts,
        "script_paths": script_paths,
        "wired": events,
        "dev_ignored": _git(["check-ignore", "-q", str(root / ".dev" / "x")], root).returncode == 0,
        "lock": lock_state(read_lock(root)),
    }
    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return

    from navig import console_helper as ch

    table = ch.create_table(
        f"Repo guard - {root.name}",
        [
            {"name": "Component", "style": "cyan"},
            {"name": "State", "style": "white"},
        ],
    )
    glyph = {
        "current": "[green]● current[/green]",
        "outdated": "[yellow]◐ outdated - re-run: navig repo guard install[/yellow]",
        "missing": "[red]○ missing[/red]",
    }
    standard_dir = (root / _GUARD_HOOKS_SUBDIR).resolve()
    for name, state in scripts.items():
        cell = glyph[state]
        path = script_paths.get(name)
        if path and Path(path).resolve().parent != standard_dir:
            cell += f" [dim]({_display_path(path, root)})[/dim]"
        table.add_row(f"hook: {name}", cell)
    for ev, ok in events.items():
        table.add_row(
            f"settings hook: {ev}",
            "[green]● wired[/green]" if ok else "[red]○ not wired[/red]",
        )
    table.add_row(
        ".dev/ gitignored",
        "[green]● yes[/green]" if data["dev_ignored"] else "[yellow]◐ no[/yellow]",
    )
    lk = data["lock"]
    table.add_row("agent lock", lk["state"])
    ch.print_table(table)

    installed = all(s == "current" for s in scripts.values()) and all(events.values())
    if not installed:
        ch.dim(
            "install or refresh with: navig repo guard install"
            + (f" --repo {repo}" if repo else "")
        )


@guard_app.command("uninstall")
def guard_uninstall_cmd(
    repo: str = typer.Option(None, "--repo", help="Target repo (default: current directory)"),
) -> None:
    """Remove the guard wiring (and hook scripts, when unmodified) from a repo."""
    from navig import console_helper as ch
    from navig.guard import HOOK_FILES, template_text

    root = _guard_target_root(repo)
    settings_path = root / _GUARD_SETTINGS_SUBDIR
    settings = _guard_load_settings(settings_path)
    hooks_cfg = settings.get("hooks", {})
    removed = []
    for event, marker in _GUARD_MARKERS.items():
        entries = hooks_cfg.get(event)
        if not entries:
            continue
        kept = [
            e
            for e in entries
            if not any(marker in str(h.get("command", "")) for h in e.get("hooks", []) or [])
        ]
        if len(kept) != len(entries):
            removed.append(event)
            if kept:
                hooks_cfg[event] = kept
            else:
                hooks_cfg.pop(event)
    if removed:
        if not hooks_cfg:
            settings.pop("hooks", None)
        settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        ch.info(f"unwired   {', '.join(removed)} in {_display_path(settings_path, root)}")

    for name in HOOK_FILES:
        target = root / _GUARD_HOOKS_SUBDIR / name
        if not target.exists():
            continue
        if target.read_text(encoding="utf-8") == template_text(name):
            target.unlink()
            ch.info(f"removed   {_display_path(target, root)}")
        else:
            ch.warning(f"kept {_display_path(target, root)} - locally modified, remove manually.")

    lock_file = lock_path(root)
    if lock_file.exists():
        ch.dim(f"note: lock file left in place ({_display_path(lock_file, root)})")
    ch.success("Repo guard uninstalled.", "Applies to new Claude Code sessions.")

