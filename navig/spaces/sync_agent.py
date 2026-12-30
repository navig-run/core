"""File operations for ``navig space sync`` — runs on BOTH ends.

Standard library only, on purpose: the local side imports this module, the remote side
receives its source over SSH and runs it with a plain ``python3``, so the host needs no
matching NAVIG version (or none at all).

Protocol, one operation per process: stdin is one JSON line, optionally followed by a tar
stream; stdout is one JSON line, or a tar stream for ``get``. Every write names the hash it
expects to replace, so a file that changed since the scan (a weigh-in tapped on Telegram a
second ago) is refused, never overwritten.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path

#: Folders that are machine-local, generated, or already a safety copy.
SKIP_DIRS = frozenset(
    {
        ".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".ruff_cache",
        ".backup", ".dev", ".lab", ".local", ".trash",
    }
)
#: Machine-local parts of ``.navig/``.
SKIP_NAVIG_DIRS = frozenset({"cache", "logs", "history", "state", "backup", "backups"})
SKIP_FILES = frozenset({"events.jsonl", "Thumbs.db", "desktop.ini", ".DS_Store"})
#: A live database copied as a file is a corrupt database; locks and temp files are noise.
SKIP_SUFFIXES = (".db", ".sqlite", ".sqlite3", "-wal", "-shm", "-journal", ".lock", ".tmp", ".pyc", ".log")


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_root(raw: str) -> Path:
    root = Path(raw).expanduser()
    if not root.is_dir():
        raise FileNotFoundError(f"no such space folder: {raw}")
    return root.resolve()


def target(root: Path, rel: str) -> Path:
    """The path for *rel*, refused when it would leave the space or pass through a link."""
    parts = rel.split("/")
    if not rel or "\\" in rel or ":" in parts[0] or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"unsafe path: {rel!r}")
    path = root.joinpath(*parts)
    if path.is_symlink() or not path.parent.resolve().is_relative_to(root):
        raise ValueError(f"path goes through a link: {rel!r}")
    return path


def scan(root: Path) -> dict:
    """``{files: {rel: [sha, mtime]}, skipped: [rel]}``.

    ``skipped`` holds what exists but could not be read. The planner must leave those
    alone: an unreadable file is not a deleted one, and neither is one that became a link.
    """
    files: dict = {}
    skipped: list = []

    def _failed(exc: OSError) -> None:
        name = getattr(exc, "filename", None)
        rel = Path(name).relative_to(root).as_posix() if name else "."
        skipped.append(rel)

    for here, dirs, names in os.walk(root, onerror=_failed):
        base = Path(here)
        in_navig = base.name == ".navig"
        here_real = base.resolve()
        wanted = [d for d in dirs if d not in SKIP_DIRS and not (in_navig and d in SKIP_NAVIG_DIRS)]
        dirs[:] = [
            d
            for d in wanted
            if not (base / d).is_symlink()
            and (base / d).resolve() == here_real / d  # an NTFS junction is not a symlink
        ]
        skipped += [(base / d).relative_to(root).as_posix() for d in wanted if d not in dirs]
        for name in names:
            path = base / name
            if name in SKIP_FILES or name.endswith(SKIP_SUFFIXES):
                continue
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                skipped.append(rel)
                continue
            try:
                files[rel] = [_sha(path), path.stat().st_mtime]
            except OSError:
                skipped.append(rel)
    return {"files": files, "skipped": sorted(skipped)}


def _current(path: Path) -> str | None:
    return _sha(path) if path.is_file() else None


def _set_aside(root: Path, rel: str, stamp: str, *, move: bool) -> None:
    """Keep the version that is about to disappear under ``.backup/sync/<stamp>/``."""
    dest = root / ".backup" / "sync" / stamp / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    (shutil.move if move else shutil.copy2)(str(root / rel), str(dest))


def _drop_empty_folder(path: Path) -> None:
    """Remove *path* when it is a folder without a single file, so a file can take its name."""
    tree = list(os.walk(path, topdown=False))
    if not any(names for _here, _dirs, names in tree):
        for here, _dirs, _names in tree:
            os.rmdir(here)


def _umask() -> int:
    current = os.umask(0o077)
    os.umask(current)
    return current


def put(root: Path, entries: dict, stream, stamp: str) -> dict:
    """Write the files of a tar *stream*. ``entries``: ``{rel: {expect, keep}}``."""
    written, refused = [], []
    umask = _umask()
    with tarfile.open(fileobj=stream, mode="r|*") as tar:
        for member in tar:
            rel = member.name
            want = entries.get(rel)
            src = tar.extractfile(member) if member.isfile() else None
            if want is None or src is None:
                refused.append(rel)
                continue
            tmp = None
            try:
                path = target(root, rel)
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix=".sync-", suffix=".tmp", dir=path.parent)
                with os.fdopen(fd, "wb") as out:
                    shutil.copyfileobj(src, out)
                if path.exists():
                    shutil.copymode(path, tmp)
                else:
                    # mkstemp made it 0600; Windows sends 0666, so the umask still applies. The owner
                    # can always write: a read-only file on Windows could not be replaced next time.
                    os.chmod(tmp, (member.mode & 0o777 & ~umask) | 0o200)
                os.utime(tmp, (member.mtime, member.mtime))
                if _current(path) != want["expect"]:
                    refused.append(rel)
                    continue
                if want.get("keep") and path.exists():
                    _set_aside(root, rel, stamp, move=False)
                if path.is_dir():
                    _drop_empty_folder(path)
                os.replace(tmp, path)
                tmp = None
                written.append(rel)
            except (OSError, ValueError):
                refused.append(rel)
            finally:
                if tmp and os.path.exists(tmp):
                    os.unlink(tmp)
    refused.extend(r for r in entries if r not in written and r not in refused)
    return {"written": written, "refused": refused}


def get(root: Path, rels: list, stream) -> None:
    """Write *rels* as a tar stream. A file that vanished is left out; the caller notices."""
    with tarfile.open(fileobj=stream, mode="w|") as tar:
        for rel in rels:
            try:
                tar.add(target(root, rel), arcname=rel, recursive=False)
            except (FileNotFoundError, PermissionError):
                continue


def retire(root: Path, entries: dict, stamp: str) -> dict:
    """Move files the other side deleted into ``.backup/sync/<stamp>/``. Never erases."""
    written, refused = [], []
    for rel, expect in entries.items():
        try:
            path = target(root, rel)
            if _current(path) != expect:
                refused.append(rel)
                continue
            _set_aside(root, rel, stamp, move=True)
            written.append(rel)
        except (OSError, ValueError):
            refused.append(rel)
    return {"written": written, "refused": refused}


def main() -> int:
    raw_in, raw_out = sys.stdin.buffer, sys.stdout.buffer
    request = json.loads(raw_in.readline().decode("utf-8"))
    try:
        root = resolve_root(request["root"])
        op = request["op"]
        if op == "get":
            get(root, request["rels"], raw_out)
            return 0
        if op == "scan":
            result = scan(root)
        elif op == "put":
            result = put(root, request["entries"], raw_in, request["stamp"])
        elif op == "retire":
            result = retire(root, request["entries"], request["stamp"])
        else:
            raise ValueError(f"unknown operation {op!r}")
    except (OSError, ValueError, tarfile.TarError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 3
    raw_out.write(json.dumps(result).encode("utf-8") + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
