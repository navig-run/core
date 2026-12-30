"""``navig repo maintain``: back a repository up, prove the backup, then compact it.

Order matters: pin detached worktree HEADs, bundle every ref, verify the bundle, copy it
somewhere else and compare hashes, and only then repack and prune. Nothing is compacted
while another process is using the repository, and ``gc --prune=now`` is never run:
unreachable objects stay loose until they are two weeks old.
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from navig.commands.repo import _git, lock_is_ours, lock_state, read_lock

PIN_PREFIX = "refs/keep/wt"
PRUNE_EXPIRE = "2.weeks.ago"
_LONG = 3600
_STALE_LOCK_HOURS = 24
_REMOTE = re.compile(r"^(?P<host>[\w.@-]{2,}):(?P<path>[\w./~-]*)$")  # 2+ chars: not C:


class MaintainError(RuntimeError):
    """This repository could not be maintained; ``code`` is the exit status."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _out(root: Path, *args: str, timeout: int = 120) -> str:
    result = _git(list(args), root, timeout=timeout)
    if result.returncode != 0:
        raise MaintainError(f"git {args[0]} failed: {result.stderr.strip()[-300:]}")
    return result.stdout


def common_git_dir(path: Path) -> Path:
    result = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], path)
    if result.returncode != 0:
        raise MaintainError(f"not a git repository: {path}")
    return Path(result.stdout.strip())


def worktrees(root: Path) -> list[dict]:
    """``git worktree list --porcelain`` as dicts with path, head and detached."""
    found: list[dict] = []
    for line in _out(root, "worktree", "list", "--porcelain").splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            found.append({"path": value, "head": None, "detached": False})
        elif key == "HEAD" and found:
            found[-1]["head"] = value
        elif key == "detached" and found:
            found[-1]["detached"] = True
    return found


def lock_files(git_dir: Path) -> list[Path]:
    """Lock files that mean git (or a crash of it) holds part of the repository."""
    found = [*git_dir.glob("*.lock"), *git_dir.glob("gc.pid"), *git_dir.glob("objects/*.lock"),
             *git_dir.glob("objects/pack/*.lock"), *git_dir.glob("objects/info/**/*.lock")]
    for sub in ("refs", "logs", "worktrees"):
        found += (git_dir / sub).rglob("*.lock") if (git_dir / sub).is_dir() else []
    # "git worktree lock" writes a file named "locked", not *.lock: it is not a busy sign.
    return sorted(set(found))


def drop_stale_locks(git_dir: Path) -> list[str]:
    """Remove empty, day-old stash and maintenance locks left by a crash."""
    removed = []
    for lock in lock_files(git_dir):
        if not (lock.name == "maintenance.lock" or re.fullmatch(r"index\.stash\.\d+\.lock", lock.name)):
            continue
        info = lock.stat()
        if info.st_size == 0 and time.time() - info.st_mtime >= _STALE_LOCK_HOURS * 3600:
            lock.unlink()
            removed.append(str(lock))
    return removed


def git_processes(paths: list[Path]) -> list[str]:
    """Running git processes whose folder or command line points into *paths*."""
    import psutil

    wanted = [os.path.normcase(str(p.resolve())) for p in paths]
    hits = []
    for proc in psutil.process_iter(["pid", "name"]):
        if proc.pid == os.getpid() or not (proc.info["name"] or "").lower().startswith("git"):
            continue
        try:
            places = [proc.cwd(), *proc.cmdline()[1:]]
        except (psutil.Error, OSError):
            continue
        for place in places:
            text = os.path.normcase(place.split("=", 1)[-1].replace("/", os.sep))
            if any(text == w or text.startswith(w + os.sep) for w in wanted):
                hits.append(f"{proc.info['name']} (pid {proc.pid})")
                break
    return hits


def busy_reasons(root: Path, git_dir: Path) -> list[str]:
    reasons = [f"lock file {p}" for p in lock_files(git_dir)]
    reasons += git_processes(_repo_paths(root, git_dir))
    lock = read_lock(root)
    state = lock_state(lock)
    if state["state"] == "held" and not lock_is_ours(lock):
        reasons.append(f"agent lock held by session {state.get('session')}")
    return reasons


def _repo_paths(root: Path, git_dir: Path) -> list[Path]:
    return [git_dir] + [Path(w["path"]) for w in worktrees(root) if Path(w["path"]).is_dir()]


def report(root: Path) -> dict:
    git_dir = common_git_dir(root)
    # Counting loose objects reads every one: slow on a busy disk, and only informative.
    counted = _git(["count-objects", "-v"], root, timeout=600)
    counts = dict(
        line.split(": ", 1) for line in counted.stdout.splitlines() if ": " in line
    ) if counted.returncode == 0 else {}
    status = _git(["status", "--porcelain"], root, timeout=300)
    trees = worktrees(root)
    return {
        "worktrees": len(trees),
        "detached": sum(1 for w in trees if w["detached"]),
        "refs": len(_out(root, "for-each-ref", "--format=%(refname)").split()),
        "uncommitted": len(status.stdout.splitlines()) if status.returncode == 0 else None,
        "loose_objects": int(counts["count"]) if counts else None,
        "size_kib": int(counts["size"]) + int(counts["size-pack"]) if counts else None,
        "busy": busy_reasons(root, git_dir),
    }


def pin_detached(root: Path) -> tuple[list[str], list[str]]:
    """Give each detached worktree HEAD a ref, so the bundle and repack keep it.

    A HEAD with missing ancestors is not pinned: the ref would break bundle and repack.
    """
    pinned: list[str] = []
    skipped: list[str] = []
    for tree in worktrees(root):
        head = tree["head"]
        if not tree["detached"] or not head or set(head) == {"0"}:
            continue
        if _out(root, "for-each-ref", "--points-at", head, "--format=x", PIN_PREFIX).strip():
            continue
        walk = _git(["rev-list", "--objects", "--missing=print", head], root, timeout=_LONG)
        if walk.returncode != 0 or any(line.startswith("?") for line in walk.stdout.splitlines()):
            skipped.append(f"{tree['path']} at {head[:12]}: history is incomplete")
            continue
        base = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(tree["path"]).name).strip("-") or "worktree"
        name = f"{PIN_PREFIX}/{base}"
        # The worktree may have moved on since its first pin: keep both commits.
        if _git(["rev-parse", "--verify", "--quiet", name], root).returncode == 0:
            name = f"{name}-{head[:8]}"
        _out(root, "update-ref", name, head)
        pinned.append(name)
    return pinned, skipped


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def bundle(root: Path, folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = folder / f"{name}-{stamp}.bundle"
    if target.exists():
        raise MaintainError(f"a bundle with this time stamp already exists: {target}")
    partial = target.with_suffix(".partial")
    try:
        _out(root, "bundle", "create", str(partial), "--all", timeout=_LONG)
        _out(root, "bundle", "verify", str(partial), timeout=_LONG)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def _ssh(host: str, command: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, command],
        capture_output=True, text=True, timeout=_LONG,
    )


def copy_off(source: Path, target: str) -> str:
    """Copy the bundle to a folder or ``host:path`` and compare SHA-256."""
    expected = _sha256(source)
    remote = _REMOTE.match(target)
    try:
        if remote:
            host, folder = remote["host"], remote["path"].rstrip("/") or "."
            folder = folder[2:] if folder.startswith("~/") else folder  # relative is $HOME
            path = f"{folder}/{source.name}"
            if _ssh(host, f"mkdir -p {shlex.quote(folder)}").returncode != 0:
                raise MaintainError(f"cannot reach {host}", 2)
            sent = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", str(source), f"{host}:{path}"],
                                  capture_output=True, timeout=_LONG)
            if sent.returncode != 0:
                raise MaintainError(f"scp to {host} failed", 2)
            check = _ssh(host, f"sha256sum {shlex.quote(path)}")
            actual = check.stdout.split()[0] if check.returncode == 0 and check.stdout else ""
            where = f"{host}:{path}"
        else:
            folder_path = Path(target)
            folder_path.mkdir(parents=True, exist_ok=True)
            copy = folder_path / source.name
            partial = copy.with_suffix(".partial")
            try:
                shutil.copyfile(source, partial)
                actual = _sha256(partial)
                if actual == expected:
                    os.replace(partial, copy)
            finally:
                partial.unlink(missing_ok=True)
            where = str(copy)
    except (OSError, subprocess.SubprocessError) as exc:
        raise MaintainError(f"copy to {target} failed: {exc}", 2) from exc
    if actual != expected:
        raise MaintainError(f"the copy at {target} does not match the bundle", 2)
    return where


def old_bundles(names: list[str], name: str, keep: int) -> list[str]:
    """Bundle names of *name* beyond the newest *keep*; other files are never listed."""
    pattern = re.compile(rf"{re.escape(name)}-\d{{8}}-\d{{6}}\.bundle")
    mine = sorted((n for n in names if pattern.fullmatch(n)), reverse=True)
    return mine[max(keep, 1):]


def prune_bundles(target: str, name: str, keep: int) -> list[str]:
    remote = _REMOTE.match(target)
    if not remote:
        folder = Path(target)
        removed = old_bundles([p.name for p in folder.iterdir()], name, keep)
        for item in removed:
            (folder / item).unlink()
        return [str(folder / item) for item in removed]
    host, folder = remote["host"], remote["path"].rstrip("/") or "."
    folder = folder[2:] if folder.startswith("~/") else folder
    listing = _ssh(host, f"ls -1 {shlex.quote(folder)}")
    removed = []
    for item in old_bundles(listing.stdout.split(), name, keep):
        if _ssh(host, f"rm -f {shlex.quote(folder + '/' + item)}").returncode == 0:
            removed.append(f"{host}:{folder}/{item}")
    return removed


def compact(root: Path) -> None:
    _out(root, "pack-refs", "--all", "--prune", timeout=_LONG)
    # -A, not -a: unreachable objects become loose and get the two-week grace below.
    _out(root, "repack", "-A", "-d", "-q", timeout=_LONG)
    _out(root, "prune", f"--expire={PRUNE_EXPIRE}", timeout=_LONG)
    _out(root, "commit-graph", "write", "--reachable", timeout=_LONG)


def bundle_key(name: str, git_dir: Path) -> str:
    """The prefix of this repository's bundles: its name plus a mark of machine and place.

    Two repositories may share a folder name and a backup folder. With the name alone,
    pruning one would delete the bundles of the other.
    """
    place = f"{platform.node()}|{os.path.normcase(str(git_dir.resolve()))}"
    return f"{name}-{hashlib.sha256(place.encode('utf-8')).hexdigest()[:8]}"


def maintain(path: Path, *, apply: bool, dest: Path, copy_to: str | None, keep: int,
             local_only: bool) -> dict:
    """One repository. Never raises: ``code`` 0 ok, 1 failed or busy, 2 copy failed."""
    result: dict = {"path": str(path), "code": 0, "status": "report", "notes": []}
    try:
        git_dir = common_git_dir(path)
        root = git_dir.parent if git_dir.name == ".git" else path
        name = re.sub(r"[^A-Za-z0-9_.-]+", "-", root.name).strip("-.") or "repo"
        key = bundle_key(name, git_dir)
        result.update(path=str(root), name=name)
        if apply:
            result["notes"] += [f"removed stale lock {p}" for p in drop_stale_locks(git_dir)]
        result["report"] = report(root)
        if not apply:
            return result
        if result["report"]["busy"]:
            result["status"] = "busy"
            raise MaintainError("in use, nothing changed: " + "; ".join(result["report"]["busy"]))
        folder = dest / key
        for place in filter(None, [str(folder), copy_to]):
            if not _REMOTE.match(place) and Path(place).resolve().is_relative_to(root.resolve()):
                raise MaintainError(f"a backup inside the repository is no backup: {place}")
        pinned, skipped = pin_detached(root)
        result["pinned"] = pinned
        result["notes"] += [f"not pinned: {s}" for s in skipped]
        made = bundle(root, folder, key)
        result.update(bundle=str(made), status="bundled")
        if copy_to:
            result["copy"] = copy_off(made, copy_to)
        elif not local_only:
            result["notes"].append("no --copy-to: bundled only (--local-only compacts anyway)")
            return result
        busy = busy_reasons(root, git_dir)
        if busy:
            raise MaintainError("came into use, not compacted: " + "; ".join(busy))
        compact(root)
        _out(root, "fsck", "--connectivity-only", "--no-progress", timeout=_LONG)
        removed = prune_bundles(str(folder), key, keep)
        if copy_to:
            removed += prune_bundles(copy_to, key, keep)
        result.update(status="ok", pruned=removed)
    except MaintainError as exc:
        result["code"] = exc.code
        result["status"] = result["status"] if result["status"] == "busy" else "failed"
        result["notes"].append(str(exc))
    except (OSError, subprocess.SubprocessError) as exc:
        result.update(code=1, status="failed")
        result["notes"].append(str(exc))
    return result
