"""Duplicate keys in ``~/.claude.json``: find them, and merge them without losing data.

JSON allows a key twice and every ordinary loader silently keeps the last one. Claude
Code keeps per-project history in this file, so a duplicate (spelled the same, or two
project paths differing only by letter case) can hide a project's history.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path


class ClaudeConfigError(RuntimeError):
    """The file cannot be read, or the merged result failed verification."""


class _Pairs(list):
    """A JSON object kept as (key, value) pairs, so duplicates stay visible."""


def config_path() -> Path:
    from navig.platform.paths import home_dir

    return home_dir() / ".claude.json"


def _load(text: str):
    try:
        return json.loads(text, object_pairs_hook=_Pairs)
    except json.JSONDecodeError as exc:
        raise ClaudeConfigError(f"not valid JSON: {exc}") from exc


def _identity(key: str, path: tuple) -> str:
    """Keys that mean the same thing: exact, except Windows project folders (case, slashes).

    ``/srv/App`` and ``/srv/app`` are two folders, so only drive and network paths fold.
    """
    if path == ("projects",) and re.match(r"[A-Za-z]:|\\\\|//", key):
        return key.replace("\\", "/").rstrip("/").lower()
    return key


def duplicates(node, path: tuple = ()) -> list[dict]:
    found: list[dict] = []
    if isinstance(node, _Pairs):
        groups: dict[str, list[str]] = {}
        for key, value in node:
            groups.setdefault(_identity(key, path), []).append(key)
            found += duplicates(value, (*path, _identity(key, path)))
        for spellings in groups.values():
            if len(spellings) > 1:
                found.append({"path": "/".join(path) or "(root)",
                              "spellings": sorted(set(spellings)), "count": len(spellings)})
    elif isinstance(node, list):
        for item in node:
            found += duplicates(item, path)
    return found


def _combine(old, new):
    """Objects merge, lists are unioned, otherwise the later value wins."""
    if isinstance(old, dict) and isinstance(new, dict):
        out = dict(old)
        for key, value in new.items():
            out[key] = _combine(out[key], value) if key in out else value
        return out
    if isinstance(old, list) and isinstance(new, list):
        seen = {json.dumps(x, sort_keys=True) for x in old}
        return old + [x for x in new if json.dumps(x, sort_keys=True) not in seen]
    return new


def _merge(node, path: tuple = ()):
    if isinstance(node, list) and not isinstance(node, _Pairs):
        return [_merge(item, path) for item in node]
    if not isinstance(node, _Pairs):
        return node
    out: dict = {}
    spelling: dict[str, str] = {}
    for key, value in node:
        ident = _identity(key, path)
        merged = _merge(value, (*path, ident))
        if ident in spelling:
            out[spelling[ident]] = _combine(out[spelling[ident]], merged)
            continue
        spelling[ident] = key
        out[key] = merged
    return out


def _leaves(node, path: tuple = ()) -> set[tuple]:
    """Every list entry and pasted-content key: the history that must survive."""
    found: set[tuple] = set()
    if isinstance(node, _Pairs):
        for key, value in node:
            found |= _leaves(value, (*path, _identity(key, path)))
    elif isinstance(node, dict):
        for key, value in node.items():
            found |= _leaves(value, (*path, _identity(key, path)))
    elif isinstance(node, list):
        for item in node:
            found.add((path, json.dumps(_merge(item, path), sort_keys=True)))
    else:
        found.add((path,))  # the setting itself; its value may be superseded
    return found


def check(path: Path | None = None) -> list[dict]:
    path = path or config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ClaudeConfigError(f"cannot read {path}: {exc}") from exc
    return duplicates(_load(text))


def fix(path: Path | None = None) -> dict:
    """Back up, merge, verify, then replace the file."""
    path = path or config_path()
    before = path.stat().st_mtime_ns
    text = path.read_text(encoding="utf-8")
    root = _load(text)
    found = duplicates(root)
    if not found:
        return {"fixed": 0, "backup": None}
    merged = _merge(root)
    output = json.dumps(merged, indent=2, ensure_ascii=False)
    reloaded = _load(output)
    lost = _leaves(root) - _leaves(reloaded)
    if duplicates(reloaded) or lost:
        raise ClaudeConfigError(
            f"verification failed ({len(lost)} entries would be lost); file left untouched"
        )
    backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, backup)
    temp = path.with_name(path.name + ".navig-tmp")
    temp.write_bytes(output.encode("utf-8"))
    if path.stat().st_mtime_ns != before:
        temp.unlink()
        raise ClaudeConfigError("the file changed while merging (Claude Code is running); retry")
    os.replace(temp, path)
    return {"fixed": len(found), "backup": str(backup)}
