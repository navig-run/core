#!/usr/bin/env python3
"""Verified, reversible migration of ``C:\\Playground`` into NAVIG's data directory.

This tool never deletes and never moves. It performs five stages in order and stops at
the first failure:

1. **inventory** — walk the source once, recording every file's relative path, size,
   mtime and SHA-256, plus every reparse point (a junction is not a file and is never
   followed) and every empty directory. Classification is recorded per file.
2. **copy** — copy each file into ``<run>/files/<relative path>`` and recreate the
   directory skeleton. A failed copy aborts; the source is untouched.
3. **verify** — re-read every staged file and compare its SHA-256 and size with the
   manifest. One mismatch aborts the run. Extra staged files also abort.
4. **propose** — write ``destinations.json``: what should happen to each class *after* the
   operator confirms. Nothing here is executed.
5. **confirm** — record the operator's confirmation in the manifest (``--by`` + ``--yes``).

The reverse of the whole run is ``restore``: it copies any missing or differing source
file back from staging and re-verifies it against the manifest. While the source is
untouched, deleting the run directory is also a complete reverse.

Usage (from ``core/`` with the repo's Python)::

    py -3.13 tools/migrate_playground.py run
    py -3.13 tools/migrate_playground.py status --run <run-dir>
    py -3.13 tools/migrate_playground.py verify --run <run-dir>
    py -3.13 tools/migrate_playground.py confirm --run <run-dir> --by "operator" --yes
    py -3.13 tools/migrate_playground.py restore --run <run-dir> --yes
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat as stat_module
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
KIND = "navig-playground-migration"
DEFAULT_SOURCE = r"C:\Playground"
DEFAULT_DATA_ROOT = os.path.join(os.path.expanduser("~"), ".navig")

#: Directories whose contents are worth a code history, not a byte copy alone.
REPO_ROOTS: tuple[tuple[str, str, bool], ...] = (
    ("llm-providers-backup-20261018-143921", "llm-providers-backup-20261018-143921", True),
    ("llm-providers", "llm-providers", True),
    ("multi-login-audit", "multi-login-audit", False),
    ("navig/scoop-navig", "scoop-nav-git-clone", False),
    ("navig-windows", "navig-windows", False),
    ("tmp/paq8px", "paq8px", False),
)

#: Inside a repo root these are build output, not source.
GENERATED_DIRS = {
    "node_modules",
    "target",
    "dist",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".cache",
}

#: Top-level directories that are somebody's data or backup, never ours to guess about.
USER_DATA_DIRS = {
    ".audit",
    "StartMenu-Backup",
    "cleanup-20261018-143334",
    "cleanup-20261018-150140",
    "cleanup-20261018-150210",
    "claude-router-backup-20261018-124232",
    "debrief-demo",
    "dl",
    "dsh-web-search-mimo",
    "model-audit",
    "multi-login-audit",
    "navig-migration",
    "navig-taxonomy",
    "project-instructions",
    "refs_logs",
    "release-assets",
    "schema-project",
    "schema-wallpaper",
    "shots",
    "telemetry-audit",
    "vscode-memory",
    "windows-audit",
}

#: Loose scratch at the source root: probes, logs, probe output, throwaway images.
SCRATCH_SUFFIXES = {
    ".ps1",
    ".psm1",
    ".py",
    ".mjs",
    ".js",
    ".bat",
    ".cmd",
    ".sh",
    ".patch",
    ".log",
    ".csv",
    ".txt",
    ".out",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webm",
    ".mp4",
    ".ico",
    ".exe",
    ".dll",
    ".pdb",
    ".zst",
    ".zip",
    ".7z",
    ".bak",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _long(path: str) -> str:
    """A ``\\\\?\\`` path so >260-character Playground paths are legal."""
    absolute = os.path.abspath(path)
    if absolute.startswith("\\\\?\\"):
        return absolute
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(_long(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=1, sort_keys=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def classify(rel_posix: str) -> str:
    """One of ``trash``, ``scratch``, ``generated``, ``repo``, ``user-data``."""
    parts = rel_posix.split("/")
    first = parts[0]
    if first == ".trash":
        return "trash"
    for root, _name, _dirty in REPO_ROOTS:
        if rel_posix == root or rel_posix.startswith(root + "/"):
            rest = rel_posix[len(root) :].strip("/")
            if rest and GENERATED_DIRS.intersection(rest.split("/")):
                return "generated"
            return "repo"
    if first == "tmp":
        return "scratch"
    if first == "engine-race":
        return "generated"
    if first == "navig-windows":
        # navig-windows has no .git; target/runtime are build output.
        return "generated" if parts[1:2] and parts[1] in {"target", "runtime"} else "repo"
    if first == "navig-migration":
        return "user-data"
    if first in USER_DATA_DIRS:
        return "user-data"
    if len(parts) == 1:
        suffix = os.path.splitext(first)[1].lower()
        if suffix in SCRATCH_SUFFIXES:
            return "scratch"
        return "user-data"
    return "user-data"


@dataclass
class ScanProgress:
    files: int = 0
    bytes: int = 0
    dirs: int = 0
    reparse: int = 0
    other: int = 0


def scan(source: str) -> dict:
    """Walk *source* once; return the manifest skeleton (no copy yet)."""
    started = time.time()
    progress = ScanProgress()
    files: list[dict] = []
    dirs: list[str] = []
    reparse: list[dict] = []
    empty_dirs: list[str] = []
    unstable: list[str] = []
    pending: list[tuple[str, str]] = []  # (rel, absolute)

    stack: list[tuple[str, str]] = [(os.path.abspath(source), "")]
    while stack:
        absolute, rel = stack.pop()
        try:
            with os.scandir(_long(absolute)) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as error:
            raise SystemExit(f"inventory: cannot list {absolute}: {error}") from error
        had_child = False
        for entry in entries:
            child_rel = f"{rel}/{entry.name}" if rel else entry.name
            try:
                file_stat = entry.stat(follow_symlinks=False)
            except OSError as error:
                raise SystemExit(f"inventory: cannot stat {child_rel}: {error}") from error
            if entry.is_dir(follow_symlinks=False):
                had_child = True
                attrs = getattr(file_stat, "st_file_attributes", 0)
                if attrs & stat_module.FILE_ATTRIBUTE_REPARSE_POINT:
                    target = _readlink(absolute, entry)
                    reparse.append(
                        {"path": child_rel, "kind": "junction-or-symlink", "target": target}
                    )
                    progress.reparse += 1
                    continue
                dirs.append(child_rel)
                progress.dirs += 1
                stack.append((os.path.join(absolute, entry.name), child_rel))
            elif entry.is_file(follow_symlinks=False):
                had_child = True
                attrs = getattr(file_stat, "st_file_attributes", 0)
                if attrs & stat_module.FILE_ATTRIBUTE_REPARSE_POINT:
                    reparse.append(
                        {
                            "path": child_rel,
                            "kind": "file-symlink",
                            "target": _readlink(absolute, entry),
                        }
                    )
                    progress.reparse += 1
                    continue
                pending.append((child_rel, os.path.join(absolute, entry.name)))
            else:
                progress.other += 1
                raise SystemExit(
                    f"inventory: {child_rel} is neither a regular file nor a directory "
                    "(device or socket); refusing to guess"
                )
        if not had_child and rel:
            empty_dirs.append(rel)

    def hash_one(item: tuple[str, str, int, int]) -> dict:
        rel, absolute, size, mtime_ns = item
        for attempt in (1, 2):
            before = os.stat(_long(absolute), follow_symlinks=False)
            digest = _sha256(absolute)
            after = os.stat(_long(absolute), follow_symlinks=False)
            if before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns:
                return {
                    "path": rel,
                    "size": after.st_size,
                    "mtime_ns": after.st_mtime_ns,
                    "mtime": datetime.fromtimestamp(
                        after.st_mtime_ns / 1e9, tz=timezone.utc
                    ).isoformat(timespec="seconds"),
                    "sha256": digest,
                    "class": classify(rel),
                }
            if attempt == 2:
                unstable.append(rel)
        raise AssertionError("unreachable")

    work = []
    for rel, absolute in pending:
        info = os.stat(_long(absolute), follow_symlinks=False)
        work.append((rel, absolute, info.st_size, info.st_mtime_ns))
    workers = min(32, (os.cpu_count() or 4) * 2)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        files = list(pool.map(hash_one, work))
    if unstable:
        raise SystemExit(
            "inventory: these files changed while being read; re-run when they are stable:\n  "
            + "\n  ".join(unstable)
        )

    progress.files = len(files)
    progress.bytes = sum(item["size"] for item in files)
    by_class: dict[str, dict[str, int]] = {}
    for item in files:
        bucket = by_class.setdefault(item["class"], {"files": 0, "bytes": 0})
        bucket["files"] += 1
        bucket["bytes"] += item["size"]
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND,
        "created_at": _now(),
        "source_root": os.path.abspath(source),
        "run_dir": "",
        "files_root": "",
        "stages": {},
        "totals": {
            "files": progress.files,
            "bytes": progress.bytes,
            "dirs": progress.dirs,
            "reparse_points": progress.reparse,
            "other": progress.other,
            "by_class": by_class,
        },
        "files": files,
        "directories": dirs,
        "empty_directories": empty_dirs,
        "reparse_points": reparse,
        "scan_seconds": round(time.time() - started, 1),
    }


def _readlink(directory: str, entry: os.DirEntry) -> str:
    try:
        return os.readlink(entry.path)
    except OSError:
        return ""


def run_copy(manifest: dict, run_dir: Path) -> dict:
    started = time.time()
    files_root = run_dir / "files"
    files_root.mkdir(parents=True, exist_ok=True)
    for directory in manifest["directories"]:
        os.makedirs(_long(str(files_root / directory)), exist_ok=True)
    copied = 0
    copied_bytes = 0
    for index, item in enumerate(manifest["files"], 1):
        source = os.path.join(manifest["source_root"], item["path"])
        target = str(files_root / item["path"])
        os.makedirs(_long(os.path.dirname(target)), exist_ok=True)
        try:
            shutil.copy2(_long(source), _long(target))
        except OSError as error:
            raise SystemExit(
                f"copy: failed at {index}/{len(manifest['files'])} {item['path']}: {error}\n"
                "The source is untouched; the staging copy is incomplete."
            ) from error
        size = os.path.getsize(_long(target))
        if size != item["size"]:
            raise SystemExit(
                f"copy: size mismatch for {item['path']}: source {item['size']} != staged {size}"
            )
        copied += 1
        copied_bytes += size
        if index % 2000 == 0:
            print(
                f"  copy {index}/{len(manifest['files'])} ({copied_bytes / 1e9:.2f} GB)", flush=True
            )
    return {
        "ok": True,
        "finished_at": _now(),
        "copied": copied,
        "bytes": copied_bytes,
        "seconds": round(time.time() - started, 1),
        "files_root": str(files_root),
    }


def run_verify(manifest: dict, run_dir: Path) -> dict:
    started = time.time()
    files_root = run_dir / "files"
    mismatches: list[dict] = []
    expected = {item["path"] for item in manifest["files"]}

    def check(item: dict) -> dict | None:
        target = str(files_root / item["path"])
        try:
            size = os.path.getsize(_long(target))
            digest = _sha256(target)
        except OSError as error:
            return {"path": item["path"], "error": str(error)}
        if size != item["size"]:
            return {"path": item["path"], "error": f"size {size} != {item['size']}"}
        if digest != item["sha256"]:
            return {"path": item["path"], "error": f"sha256 {digest} != {item['sha256']}"}
        return None

    workers = min(32, (os.cpu_count() or 4) * 2)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(check, manifest["files"]):
            if result is not None:
                mismatches.append(result)

    actual: set[str] = set()
    if files_root.is_dir():
        for absolute, _dirs, names in os.walk(_long(str(files_root))):
            for name in names:
                absolute_path = absolute
                if absolute_path.startswith("\\\\?\\"):
                    absolute_path = absolute_path[4:]
                rel = os.path.relpath(os.path.join(absolute_path, name), str(files_root))
                actual.add(rel.replace("\\", "/"))
    extra = sorted(actual - expected)
    report = {
        "ok": not mismatches and not extra,
        "finished_at": _now(),
        "checked": len(manifest["files"]),
        "mismatches": mismatches[:200],
        "mismatch_count": len(mismatches),
        "extra": extra[:200],
        "extra_count": len(extra),
        "seconds": round(time.time() - started, 1),
    }
    if not report["ok"]:
        raise SystemExit(
            f"verify: FAILED ({len(mismatches)} mismatch(es), {len(extra)} extra file(s)); "
            "the source is untouched. See the run's manifest for details."
        )
    return report


def run_propose(manifest: dict, run_dir: Path) -> dict:
    stamp = run_dir.name
    files = manifest["files"]
    by_class: dict[str, dict] = {}
    by_prefix: dict[str, dict] = {}
    for item in files:
        bucket = by_class.setdefault(item["class"], {"files": 0, "bytes": 0})
        bucket["files"] += 1
        bucket["bytes"] += item["size"]
        prefix = item["path"].split("/")[0] if "/" in item["path"] else "(loose file)"
        top = by_prefix.setdefault(prefix, {"files": 0, "bytes": 0, "classes": {}})
        top["files"] += 1
        top["bytes"] += item["size"]
        top["classes"][item["class"]] = top["classes"].get(item["class"], 0) + 1

    root = str(run_dir)
    proposal = {
        "schema_version": SCHEMA_VERSION,
        "kind": "navig-playground-destinations",
        "created_at": _now(),
        "run_dir": root,
        "executed": False,
        "note": (
            "Nothing in this file has been done. It describes what would happen after the "
            "operator confirms the manifest (`confirm --yes`). Deletion is never a NAVIG "
            "action taken on a guess: every class either moves to a directory or is archived."
        ),
        "classes": {
            "trash": {
                "files": by_class.get("trash", {}).get("files", 0),
                "bytes": by_class.get("trash", {}).get("bytes", 0),
                "action": "move",
                "destination": f"~/.navig/.trash/{stamp}/playground/.trash/",
                "note": (
                    "Already marked trash by an earlier cleanup (91% of the source). Kept, "
                    "not deleted: the operator may purge it after reviewing the manifest."
                ),
            },
            "scratch": {
                "files": by_class.get("scratch", {}).get("files", 0),
                "bytes": by_class.get("scratch", {}).get("bytes", 0),
                "action": "move",
                "destination": f"~/.navig/.trash/{stamp}/playground/scratch/",
                "note": "Probe scripts, logs, throwaway images, tmp/ trees. Recoverable trash.",
            },
            "generated": {
                "files": by_class.get("generated", {}).get("files", 0),
                "bytes": by_class.get("generated", {}).get("bytes", 0),
                "action": "move",
                "destination": f"~/.navig/.trash/{stamp}/playground/generated/",
                "note": "Build output and venvs inside repos; regenerable, not source.",
            },
            "repo": {
                "files": by_class.get("repo", {}).get("files", 0),
                "bytes": by_class.get("repo", {}).get("bytes", 0),
                "action": "git-bundle-then-archive",
                "destination": "~/.navig/archive/repos/<name>/",
                "note": (
                    "Git history rides in a bundle, not in a byte copy. A dirty tree also "
                    "gets a working-diff patch and a copy of its untracked files. The live "
                    "worktree is never relocated by file copy."
                ),
                "repos": _repo_proposals(manifest),
            },
            "user-data": {
                "files": by_class.get("user-data", {}).get("files", 0),
                "bytes": by_class.get("user-data", {}).get("bytes", 0),
                "action": "move",
                "destination": f"~/.navig/inbox/playground-{stamp}/",
                "note": (
                    "Authored reports, backups and profile salvage. The inbox is the drop "
                    "zone; the operator files each item into its owning app."
                ),
            },
        },
        "top_level": dict(sorted(by_prefix.items(), key=lambda pair: -pair[1]["bytes"])),
        "reverse": {
            "while_originals_exist": f"Remove-Item -LiteralPath '{root}' -Recurse -Force",
            "after_confirmed_move": (
                f"py -3.13 core/tools/migrate_playground.py restore --run '{root}' --yes"
            ),
        },
    }
    _write_json(run_dir / "destinations.json", proposal)
    return proposal


def _repo_proposals(manifest: dict) -> list[dict]:
    out: list[dict] = []
    source = manifest["source_root"]
    for root, name, _dirty in REPO_ROOTS:
        count = sum(
            1
            for item in manifest["files"]
            if item["path"] == root or item["path"].startswith(root + "/")
        )
        if not count:
            continue
        absolute = os.path.join(source, root.replace("/", os.sep))
        entry = {
            "path": root,
            "name": name,
            "files": count,
            "git": os.path.isdir(os.path.join(absolute, ".git")),
        }
        if entry["git"]:
            entry["bundle_command"] = (
                f'git -C "{absolute}" bundle create "<archive>/{name}.bundle" --all'
            )
            entry["head"] = _git(absolute, "rev-parse", "HEAD")
            dirty = _git(absolute, "status", "--porcelain=v1")
            entry["dirty_entries"] = len([line for line in dirty.splitlines() if line.strip()])
            if entry["dirty_entries"]:
                entry["working_patch_command"] = (
                    f'git -C "{absolute}" diff --binary HEAD > "<archive>/{name}-working.patch"'
                )
                entry["untracked_command"] = (
                    f'git -C "{absolute}" ls-files --others --exclude-standard > "<archive>/{name}-untracked.txt"'
                )
        else:
            entry["note"] = (
                "Not a git repository: archive by copy after review (source stays until then)."
            )
        out.append(entry)
    return out


def _git(directory: str, *args: str) -> str:
    try:
        import subprocess

        completed = subprocess.run(
            ["git", "-C", directory, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout.strip()


def cmd_run(args: argparse.Namespace) -> int:
    source = os.path.abspath(args.source)
    if not os.path.isdir(source):
        print(f"run: source does not exist: {source}", file=sys.stderr)
        return 2
    timestamp = _stamp()
    run_dir = Path(args.data_root) / "migrations" / "playground" / timestamp
    if run_dir.exists() and not args.resume:
        print(f"run: {run_dir} already exists; use --resume or a new timestamp", file=sys.stderr)
        return 2
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = run_dir / "manifest.json"

    if args.resume and manifest_path.is_file():
        manifest = _read_json(manifest_path)
        print(f"resume: loaded {manifest_path} ({manifest['totals']['files']} files)", flush=True)
    else:
        print(f"inventory: walking {source} ...", flush=True)
        manifest = scan(source)
        manifest["run_dir"] = str(run_dir)
        manifest["files_root"] = str(run_dir / "files")
        tool_copy = run_dir / "tool" / "migrate_playground.py"
        tool_copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(__file__, tool_copy)
        manifest["tool"] = {
            "source": __file__,
            "sha256": _sha256(__file__),
            "archived_copy": str(tool_copy),
        }
        manifest["stages"]["inventory"] = {
            "ok": True,
            "finished_at": _now(),
            "files": manifest["totals"]["files"],
            "bytes": manifest["totals"]["bytes"],
            "seconds": manifest["scan_seconds"],
        }
        _write_json(manifest_path, manifest)
        print(
            f"inventory: {manifest['totals']['files']} files, "
            f"{manifest['totals']['bytes'] / 1e9:.2f} GB, "
            f"{manifest['totals']['reparse_points']} reparse point(s), "
            f"{manifest['scan_seconds']}s",
            flush=True,
        )

    if not args.inventory_only:
        print("copy: staging every file (source untouched) ...", flush=True)
        manifest["stages"]["copy"] = run_copy(manifest, run_dir)
        _write_json(manifest_path, manifest)
        print(f"copy: {manifest['stages']['copy']['copied']} file(s) staged", flush=True)

        print("verify: re-reading the staged copy ...", flush=True)
        manifest["stages"]["verify"] = run_verify(manifest, run_dir)
        _write_json(manifest_path, manifest)
        print("verify: every staged file matches its manifest hash", flush=True)

        if not args.no_propose:
            proposal = run_propose(manifest, run_dir)
            manifest["stages"]["propose"] = {
                "ok": True,
                "finished_at": _now(),
                "destinations": str(run_dir / "destinations.json"),
            }
            _write_json(manifest_path, manifest)
            print(f"propose: wrote {run_dir / 'destinations.json'}", flush=True)
            _print_proposal(proposal)

    _print_summary(manifest, run_dir)
    return 0


def _print_proposal(proposal: dict) -> None:
    print("\nproposed destinations (NOT executed):", flush=True)
    for name, item in proposal["classes"].items():
        if not item["files"]:
            continue
        print(
            f"  {name:<11} {item['files']:>6} files  {item['bytes'] / 1e9:>6.2f} GB  ->  {item['destination']}",
            flush=True,
        )
    print(
        f"  reverse while originals exist: {proposal['reverse']['while_originals_exist']}",
        flush=True,
    )
    print(
        f"  reverse after a move:         {proposal['reverse']['after_confirmed_move']}", flush=True
    )


def _print_summary(manifest: dict, run_dir: Path) -> None:
    totals = manifest["totals"]
    print("\n== summary ==", flush=True)
    print(f"  run dir : {run_dir}", flush=True)
    print(f"  source  : {manifest['source_root']} (untouched)", flush=True)
    print(f"  files   : {totals['files']} ({totals['bytes'] / 1e9:.2f} GB)", flush=True)
    print(f"  dirs    : {totals['dirs']} (+{len(manifest['empty_directories'])} empty)", flush=True)
    print(f"  reparse : {totals['reparse_points']} (recorded, never followed)", flush=True)
    for name, bucket in sorted(
        totals["by_class"].items(), key=lambda pair: pair[1]["bytes"], reverse=True
    ):
        print(
            f"    {name:<11} {bucket['files']:>6} files  {bucket['bytes'] / 1e9:>6.2f} GB",
            flush=True,
        )
    stages = manifest["stages"]
    stage_text = ", ".join(
        f"{name}={'ok' if stages[name].get('ok') else 'FAIL'}" for name in stages
    )
    print(f"  stages  : {stage_text}", flush=True)
    confirmation = stages.get("confirmation")
    print(
        "  confirm : "
        + (
            "recorded by " + confirmation["by"]
            if confirmation
            else "NOT given - nothing will be moved or deleted"
        ),
        flush=True,
    )
    print(
        "\n  verify independently: py -3.13 core/tools/migrate_playground.py status --run "
        f'"{run_dir}"',
        flush=True,
    )


def _load_manifest(run_dir: Path) -> dict:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise SystemExit(f"no manifest at {manifest_path}")
    return _read_json(manifest_path)


def cmd_status(args: argparse.Namespace) -> int:
    run_dir = Path(args.run)
    manifest = _load_manifest(run_dir)
    _print_summary(manifest, run_dir)
    if not manifest["stages"].get("verify", {}).get("ok"):
        print("WARNING: verify has not passed", file=sys.stderr)
        return 1
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    run_dir = Path(args.run)
    manifest = _load_manifest(run_dir)
    manifest["stages"]["verify"] = run_verify(manifest, run_dir)
    _write_json(run_dir / "manifest.json", manifest)
    print(
        f"verify: every staged file matches its manifest hash ({manifest['stages']['verify']['checked']} files)"
    )
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    run_dir = Path(args.run)
    manifest = _load_manifest(run_dir)
    proposal = run_propose(manifest, run_dir)
    manifest["stages"]["propose"] = {
        "ok": True,
        "finished_at": _now(),
        "destinations": str(run_dir / "destinations.json"),
    }
    _write_json(run_dir / "manifest.json", manifest)
    _print_proposal(proposal)
    return 0


def cmd_confirm(args: argparse.Namespace) -> int:
    run_dir = Path(args.run)
    manifest = _load_manifest(run_dir)
    if not args.yes:
        print("confirm: pass --yes to record the operator's confirmation", file=sys.stderr)
        return 2
    if not manifest["stages"].get("verify", {}).get("ok"):
        print("confirm: refusing to record a confirmation before verify passed", file=sys.stderr)
        return 2
    manifest["stages"]["confirmation"] = {
        "confirmed": True,
        "by": args.by,
        "at": _now(),
        "note": args.note,
        "scope": "manifest verified; originals may now be moved to the proposed destinations",
    }
    _write_json(run_dir / "manifest.json", manifest)
    print(f"confirm: recorded by {args.by} at {manifest['stages']['confirmation']['at']}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    """Reverse the migration: copy anything missing or differing back to the source."""
    run_dir = Path(args.run)
    manifest = _load_manifest(run_dir)
    if not manifest["stages"].get("verify", {}).get("ok"):
        print("restore: refusing to restore from an unverified staging copy", file=sys.stderr)
        return 2
    source_root = manifest["source_root"]
    files_root = run_dir / "files"
    missing: list[dict] = []
    for item in manifest["files"]:
        source = os.path.join(source_root, item["path"])
        try:
            size = os.path.getsize(_long(source))
            digest = _sha256(source)
        except OSError:
            missing.append(item)
            continue
        if size != item["size"] or digest != item["sha256"]:
            missing.append(item)
    print(f"restore: {len(missing)} file(s) missing or differing at the source")
    if not missing:
        print("restore: nothing to do - the source already matches the manifest")
        return 0
    if not args.yes:
        print("restore: pass --yes to copy the staged files back", file=sys.stderr)
        return 2
    restored = 0
    for item in missing:
        source = os.path.join(source_root, item["path"])
        staged = str(files_root / item["path"])
        os.makedirs(_long(os.path.dirname(source)), exist_ok=True)
        shutil.copy2(_long(staged), _long(source))
        if _sha256(source) != item["sha256"]:
            raise SystemExit(f"restore: hash mismatch after restoring {item['path']}")
        restored += 1
        if restored % 2000 == 0:
            print(f"  restore {restored}/{len(missing)}", flush=True)
    for directory in manifest["empty_directories"]:
        os.makedirs(_long(os.path.join(source_root, directory)), exist_ok=True)
    print(f"restore: {restored} file(s) copied back and verified; source matches the manifest")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--data-root", default=DEFAULT_DATA_ROOT, help="NAVIG data dir (default ~/.navig)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="inventory, copy, verify and propose (no deletion)")
    run.add_argument("--source", default=DEFAULT_SOURCE)
    run.add_argument("--inventory-only", action="store_true", help="stop after the manifest")
    run.add_argument("--no-propose", action="store_true", help="copy+verify only")
    run.add_argument("--resume", action="store_true", help="continue an interrupted run directory")
    run.set_defaults(func=cmd_run)

    status = sub.add_parser("status", help="read a run's manifest and print the summary")
    status.add_argument("--run", required=True)
    status.set_defaults(func=cmd_status)

    verify = sub.add_parser("verify", help="re-hash the staged copy against the manifest")
    verify.add_argument("--run", required=True)
    verify.set_defaults(func=cmd_verify)

    propose = sub.add_parser("propose", help="write destinations.json (nothing executed)")
    propose.add_argument("--run", required=True)
    propose.set_defaults(func=cmd_propose)

    confirm = sub.add_parser("confirm", help="record the operator's confirmation in the manifest")
    confirm.add_argument("--run", required=True)
    confirm.add_argument("--by", required=True)
    confirm.add_argument("--note", default="")
    confirm.add_argument("--yes", action="store_true")
    confirm.set_defaults(func=cmd_confirm)

    restore = sub.add_parser(
        "restore", help="copy missing/differing source files back from staging"
    )
    restore.add_argument("--run", required=True)
    restore.add_argument("--yes", action="store_true")
    restore.set_defaults(func=cmd_restore)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
