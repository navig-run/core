"""What is inside a space, checked against what the space says about itself.

``navig space doctor`` answers "is everything a space needs here?". This answers the next
question: do the ids agree, do the record files parse, are the files a checksum list names
still on disk, does every declared skill exist, do the links in the documents lead anywhere.
Read-only, and never raises for a damaged file: a file that cannot be read is a finding.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote

SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".trash", "temp", ".dev",
    ".local", ".backup", ".lab", "dist", "build",
}
RECORD_KEYS = {"id", "created_at", "source"}
SHOWN = 8

_LINK = re.compile(r"\[[^\]]*\]\((<[^>]+>|[^()\s]+(?:\([^()\s]*\)[^()\s]*)*)(?:\s+[\"'][^)]*)?\)")
_FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]+:")


def _row(status: str, label: str, detail: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"status": status, "label": label, "detail": detail}
    if status != "ok":
        out["action"] = "review"
    return out


def _load(path: Path) -> tuple[Any, str]:
    """``(value, problem)``; an absent file is ``(None, "")``."""
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")), ""
    except FileNotFoundError:
        return None, ""
    except (OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _frontmatter(path: Path) -> dict[str, str]:
    text = _text(path)
    end = text.find("\n---", 3)
    if not text.startswith("---") or end == -1:
        return {}
    out: dict[str, str] = {}
    for line in text[3:end].splitlines():
        key, colon, value = line.partition(":")
        if colon and not line.startswith((" ", "\t", "#")):
            out[key.strip()] = value.strip().strip("\"'")
    return out


def _some(items: list[str]) -> str:
    return ", ".join(items[:3]) + (f" and {len(items) - 3} more" if len(items) > 3 else "")


def _identity(root: Path, registry_id: str | None) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    declared: dict[str, dict[str, Any]] = {"NAVIG.md": dict(_frontmatter(root / "NAVIG.md"))}
    for rel in (".navig/space.json", "config.json"):
        value, problem = _load(root / rel)
        if problem:
            checks.append(_row("missing", rel, f"does not parse ({problem})"))
        elif value is not None and not isinstance(value, dict):
            checks.append(_row("missing", rel, "is not a JSON object"))
        declared[rel] = value if isinstance(value, dict) else {}

    ids: dict[str, str] = {}
    for rel, key in ((".navig/space.json", "space_id"), ("NAVIG.md", "space"), ("config.json", "id")):
        value = declared[rel].get(key)
        # `ws_…` is a workspace id, a different thing from the id a space is registered under.
        if isinstance(value, str) and value and not value.startswith("ws_"):
            ids[f"{rel} {key}"] = value
    expected = registry_id or next(iter(ids.values()), "")
    wrong = [f"{where} says '{value}'" for where, value in ids.items() if value != expected]
    if wrong:
        origin = "registered as" if registry_id else "first declared as"
        checks.append(_row("missing", "space id", f"{origin} '{expected}', but {_some(wrong)}"))
    elif expected:
        checks.append(_row("ok", "space id", f"'{expected}' everywhere"))

    manifest = declared[".navig/space.json"]
    names = {
        str(v) for v in (
            manifest.get("name") or manifest.get("display_name"),
            declared["NAVIG.md"].get("name"),
            declared["config.json"].get("name"),
        ) if v
    }
    if len(names) > 1:
        checks.append(_row("warn", "display name", "different in each file: " + ", ".join(sorted(names))))
    return checks


def _record_rows(value: Any) -> list[dict[str, Any]] | None:
    """The records in a store: a bare list, or every list in an object. None = no list at all."""
    if isinstance(value, list):
        lists = [value]
    elif isinstance(value, dict):
        lists = [v for v in value.values() if isinstance(v, list)]
    else:
        lists = []
    return [r for rows in lists for r in rows if isinstance(r, dict)] if lists else None


def _lines(path: Path) -> tuple[Any, str]:
    """A JSON Lines store as ``(records, problem)``; the problem names the first bad line."""
    out: list[Any] = []
    try:
        for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError as exc:
                    return None, f"line {number}: {exc}"
    except (OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return out, ""


def _repeated_ids(value: Any) -> list[str]:
    """Ids used twice inside one list of a store: two records that cannot be told apart."""
    lists = [value] if isinstance(value, list) else [v for v in value.values() if isinstance(v, list)]
    repeated: set[str] = set()
    for rows in lists:
        seen: set[str] = set()
        for row in rows:
            ident = row.get("id") if isinstance(row, dict) else None
            if isinstance(ident, (str, int)):
                if str(ident) in seen:
                    repeated.add(str(ident))
                seen.add(str(ident))
    return sorted(repeated)


def _records(root: Path) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for path in sorted([*(root / "data").glob("*.json"), *(root / "data").glob("*.jsonl")]):
        label = f"data/{path.name}"
        value, problem = _lines(path) if path.suffix == ".jsonl" else _load(path)
        if problem:
            checks.append(_row("missing", label, f"does not parse ({problem})"))
            continue
        records = _record_rows(value)
        if records is None:
            checks.append(_row("warn", label, "holds no list of records"))
            continue
        bare = sum(1 for r in records if not RECORD_KEYS <= set(r))
        checks.append(
            _row("warn", label, f"{bare} of {len(records)} records have no id, created_at or source")
            if bare else _row("ok", label, f"{len(records)} records")
        )
        repeated = _repeated_ids(value)
        if repeated:
            checks.append(_row("warn", label, "ids used more than once: " + _some(repeated)))
    checks.extend(_checksum_lists(root))
    return checks


def _checksum_lists(root: Path) -> list[dict[str, Any]]:
    """Every file a ``SHA256SUMS`` under archive/records names must still exist.

    Archived bytes are usually gitignored, so nothing else notices when they vanish. Presence
    only: hashing an archive on every check would make the check too slow to run.
    """
    archive = root / "archive" / "records"
    checks: list[dict[str, Any]] = []
    for sums in sorted(archive.rglob("SHA256SUMS")) if archive.is_dir() else []:
        names = []
        for line in _text(sums).splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and not line.startswith("#"):
                names.append(parts[1].strip().lstrip("*"))
        gone = [n for n in names if not (sums.parent / n).is_file()]
        label = sums.parent.relative_to(root).as_posix()
        checks.append(
            _row("missing", label, f"{len(gone)} of {len(names)} archived files are gone: {_some(gone)}")
            if gone else _row("ok", label, f"all {len(names)} archived files present")
        )
    return checks


def _capabilities(root: Path) -> list[dict[str, Any]]:
    from navig.spaces.published import DECLARED, _shipped  # noqa: PLC0415

    manifest, _ = _load(root / ".navig" / "space.json")
    if not isinstance(manifest, dict):
        return []
    checks: list[dict[str, Any]] = []
    for key in DECLARED:
        raw = manifest.get(key) or []
        if not isinstance(raw, list):
            checks.append(_row("missing", f"declared {key}", "is not a list"))
            continue
        names = [str(e.get("id") or e.get("name") if isinstance(e, dict) else e) for e in raw]
        # Only the folders that hold this kind: a note that happens to share a skill's name
        # is not that skill.
        shipped: set[str] = set()
        for folder in (root / ".navig" / key, root / ".navig" / "store" / key):
            if names and folder.is_dir():
                shipped |= _shipped(folder)[0]
        absent = [n for n in names if n not in shipped]
        described = _text(root / "docs" / f"{key}.md") if absent else ""
        if absent and all(f"`{n}`" in described for n in absent):
            checks.append(_row("warn", f"declared {key}", f"only described in docs/{key}.md: " + _some(absent)))
        elif absent:
            checks.append(_row("missing", f"declared {key}", "not in the space: " + _some(absent)))
        elif names:
            checks.append(_row("ok", f"declared {key}", f"{len(names)} present"))
    return checks


def _relations(root: Path, known: set[str]) -> list[dict[str, Any]]:
    from navig.spaces.relations import load_relations  # noqa: PLC0415

    rel = load_relations(root)
    targets = ([rel.parent] if rel.parent else []) + [link.space for link in rel.links]
    unknown = [t for t in targets if t not in known]
    if unknown:
        return [_row("warn", "linked spaces", "not registered here: " + _some(unknown))]
    return [_row("ok", "linked spaces", ", ".join(targets))] if targets else []


def _documents(root: Path) -> Iterator[Path]:
    for name in ("README.md", "NAVIG.md", "CLAUDE.md"):
        if (root / name).is_file():
            yield root / name
    for folder, dirs, files in os.walk(root / "docs"):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            if name.lower().endswith(".md"):
                yield Path(folder) / name


def dead_links(doc: Path) -> list[str]:
    """Relative links in ``doc`` that lead to nothing. Links shown as code are examples."""
    text = _INLINE_CODE.sub("", _FENCE.sub("", _text(doc)))
    dead = []
    for raw in _LINK.findall(text):
        target = unquote(raw.strip("<>").split("#", 1)[0].split("?", 1)[0]).strip()
        if not target or _SCHEME.match(target) or target.startswith("/") or set(target) & set("<>{}$*"):
            continue
        try:
            if not (doc.parent / target).exists():
                dead.append(raw)
        except (OSError, ValueError):
            dead.append(raw)
    return dead


def _docs(root: Path) -> list[dict[str, Any]]:
    docs = list(_documents(root))
    found = [(doc.relative_to(root).as_posix(), link) for doc in docs for link in dead_links(doc)]
    if not found:
        return [_row("ok", "links in documents", f"{len(docs)} checked")] if docs else []
    checks = [_row("warn", "links in documents", f"{len(found)} lead to nothing")]
    checks += [_row("warn", f"  {name}", link) for name, link in found[:SHOWN]]
    if len(found) > SHOWN:
        checks.append(_row("warn", "  …", f"and {len(found) - SHOWN} more"))
    return checks


def content_groups(
    root: Path, *, registry_id: str | None = None, known: set[str] | None = None
) -> list[dict[str, Any]]:
    """Groups in the shape ``navig space doctor`` renders; a group with nothing to say is left out."""
    if known is None:
        from navig.spaces.relations import registered_spaces  # noqa: PLC0415

        known = set(registered_spaces())
    groups = (
        ("Identity", _identity(root, registry_id)),
        ("Records", _records(root)),
        ("Capabilities", _capabilities(root)),
        ("Relations", _relations(root, known)),
        ("Documents", _docs(root)),
    )
    return [{"name": name, "checks": checks} for name, checks in groups if checks]


def tally(groups: list[dict[str, Any]]) -> dict[str, int]:
    every = [c["status"] for g in groups for c in g["checks"]]
    return {status: every.count(status) for status in ("ok", "warn", "missing")}


def check_all() -> list[dict[str, Any]]:
    """The content check for every registered space, by id."""
    from navig.spaces.relations import registered_spaces  # noqa: PLC0415

    spaces = registered_spaces()
    out = []
    for space_id, root in sorted(spaces.items()):
        if root.is_dir():
            groups = content_groups(root, registry_id=space_id, known=set(spaces))
        else:
            groups = [{"name": "Identity", "checks": [_row("missing", "folder", "is not there")]}]
        out.append({"space": space_id, "path": str(root), "groups": groups, **tally(groups)})
    return out
