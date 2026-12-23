"""Does a published space ship what it says it ships?

``navig space doctor`` compares a folder with the scaffold of a *working* space: links,
wiring, the inbox skill, registration. A space in the registry carries none of that, it is
added at install. So its check is its own manifest: ``.navig/space.json`` parses, names
itself, and every agent, formation, skill and workflow it lists is in the folder.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

#: Manifest lists whose entries name something the space must ship.
DECLARED = ("agents", "formations", "skills", "workflows")


def _shipped(navig_dir: Path) -> tuple[set[str], list[str]]:
    """Every name content under ``.navig/`` answers to, and the YAML files that do not parse."""
    import yaml  # noqa: PLC0415

    names: set[str] = set()
    broken: list[str] = []
    for path in sorted(navig_dir.rglob("*")):
        if not path.is_file():
            continue
        names.update((path.name.split(".")[0], path.parent.name))
        if path.suffix not in {".yaml", ".yml"}:
            continue
        try:
            docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            broken.append(path.relative_to(navig_dir.parent).as_posix())
            continue
        for doc in docs:
            if isinstance(doc, dict):
                names.update(str(doc[k]) for k in ("id", "name") if doc.get(k))
    return names, broken


def diagnose_published(space_path: Path, name: str) -> dict[str, Any]:
    """Read-only check in the shape ``navig space doctor`` renders."""

    def row(ok: bool, label: str, detail: str = "") -> dict[str, Any]:
        out: dict[str, Any] = {"status": "ok" if ok else "missing", "label": label, "detail": detail}
        if not ok:
            out["action"] = "manual"
        return out

    manifest: Any = None
    problem = ""
    try:
        manifest = json.loads((space_path / ".navig" / "space.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            problem = "is not a JSON object"
    except FileNotFoundError:
        problem = "absent"
    except (OSError, ValueError) as exc:
        problem = f"unreadable ({exc.__class__.__name__})"

    checks = [row(not problem, ".navig/space.json", problem)]
    if not problem:
        for key in ("id", "name", "version"):
            checks.append(row(bool(manifest.get(key)), f"space.json `{key}`",
                              str(manifest.get(key) or "not set")))
    for doc in ("README.md", "LICENSE"):
        present = (space_path / doc).is_file()
        checks.append(row(present, doc, "" if present else "absent"))

    names, broken = _shipped(space_path / ".navig")
    content = [row(not broken, "YAML files parse", ", ".join(broken))]
    if not problem:
        for key in DECLARED:
            raw = manifest.get(key) or []
            if not isinstance(raw, list):
                content.append(row(False, key, "is not a list"))
                continue
            listed = [str(e.get("id") or e.get("name") if isinstance(e, dict) else e) for e in raw]
            absent = [n for n in listed if n not in names]
            content.append(row(not absent, f"declared {key}",
                               f"{len(listed)} shipped" if not absent
                               else "listed but not in the folder: " + ", ".join(absent)))

    groups = [{"name": "Manifest", "checks": checks}, {"name": "Content", "checks": content}]
    every = [c for g in groups for c in g["checks"]]
    return {
        "space": name,
        "path": str(space_path),
        "groups": groups,
        "ok": sum(c["status"] == "ok" for c in every),
        "warn": 0,
        "missing": sum(c["status"] == "missing" for c in every),
    }
