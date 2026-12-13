"""navig.inbox.destinations — where a triaged file can land inside ONE space.

A destination is never invented. It is a folder the space already has, or one of
the conventional asset folders under ``.media``. The Telegram triage card and the
classifier both read this one list, so a button can only ever point at a real
path, and a misclassification costs a tap instead of a file in the wrong place.

The discovery order is deliberate:

1. explicit ``triage.kinds`` from the space's ``.navig/inbox/routes.yaml`` —
   config wins, and an explicitly configured path is never dropped;
2. :data:`KIND_SPECS` — the conventional anatomy, first EXISTING candidate; a
   kind whose folder does not exist yet is offered only when ``create`` is set
   and the parent folder exists (so ``grabnite`` never grows a ``.media/audio``
   nobody asked for while ``docs`` and ``.lab`` are fair to create);
3. remaining ``.media/*`` sub-folders — the space's own vocabulary
   (``branding``, ``handoff``, ``other`` …). Repositories and generated-artifact
   dumps are skipped: ``grabnite/.media/grabnite`` is a checked-out repo, not an
   asset bucket, and ``navig-images`` is a build output.

Per-space override — ``<space>/.navig/inbox/routes.yaml``::

    triage:
      min_confidence: 0.9          # per-space gate (optional)
      auto_file: false             # per-space opt-out (optional)
      kinds:
        logos: .media/branding     # simple form
        docs:
          path: docs
          description: "specs, contracts and reference material"
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("navig.inbox.destinations")


# ── Conventional anatomy ─────────────────────────────────────


@dataclass(frozen=True)
class KindSpec:
    """One conventional destination kind.

    ``candidates`` are space-relative; the first EXISTING one wins, otherwise the
    first candidate is used when ``create`` is set and its parent exists.
    """

    kind: str
    candidates: tuple[str, ...]
    description: str
    create: bool = True


KIND_SPECS: tuple[KindSpec, ...] = (
    KindSpec(
        "docs",
        ("docs", ".media/docs"),
        "documents: specs, contracts, guides, reports, PDFs, spreadsheets",
    ),
    KindSpec(
        "branding",
        (".media/branding",),
        "logos, brand marks, palettes, wordmarks and brand imagery",
    ),
    KindSpec(
        "generated",
        (".media/generated", ".media/ai"),
        "AI-generated images, renders and concept art",
    ),
    KindSpec(
        "images",
        (".media/images", ".media/photos"),
        "photos, screenshots and visual references",
    ),
    KindSpec(
        "videos",
        (".media/videos", ".media/video"),
        "video clips and screen recordings",
    ),
    KindSpec(
        "audio",
        (".media/audio", ".media/audio-notes"),
        "voice notes, music and sound",
    ),
    KindSpec(
        "handoff",
        (".media/handoff",),
        "code hand-offs, patches and review bundles",
        create=False,
    ),
    KindSpec(
        "lab",
        (".lab",),
        "test inputs and material to analyse",
    ),
    KindSpec(
        "sources",
        ("sources",),
        "raw sources and downloaded material",
        create=False,
    ),
)

#: ``.media`` sub-folders that hold machine output, not decisions.
DISCOVERY_DENY: frozenset[str] = frozenset(
    {
        "navig-images",
        "artifacts",
        "cache",
        ".cache",
        "tmp",
        "temp",
        "build",
        "dist",
        "node_modules",
        "_intake",
        "_originals",
        "processed",
    }
)

_REPO_MARKERS = frozenset({"HEAD", "config", "objects", "refs"})
#: Folder-name → kind id. Keeps ``My Images`` and ``brand-assets`` button-safe.
_KIND_CLEAN = re.compile(r"[^a-z0-9]+")


# ── Data model ───────────────────────────────────────────────


@dataclass(frozen=True)
class Destination:
    """One real folder a file can be filed into."""

    kind: str
    path: Path
    relpath: str
    description: str = ""
    space: str = ""

    @property
    def exists(self) -> bool:
        return self.path.is_dir()

    @property
    def label(self) -> str:
        """What the card shows: the space-relative path (``.media/branding``)."""
        return self.relpath

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "path": str(self.path),
            "relpath": self.relpath,
            "description": self.description,
            "space": self.space,
            "exists": self.exists,
        }


# ── Loading ──────────────────────────────────────────────────


def load_overrides(space_root: Path) -> dict[str, Any]:
    """Read the optional ``triage:`` block from ``.navig/inbox/routes.yaml``.

    Returns ``{}`` on any problem — a malformed routing file must never stop a
    file from being filed (the destination list simply falls back to discovery).
    """
    routes = Path(space_root) / ".navig" / "inbox" / "routes.yaml"
    if not routes.is_file():
        return {}
    try:
        import yaml  # noqa: PLC0415 — soft dep, only needed when the file exists

        raw = yaml.safe_load(routes.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("triage overrides unreadable at %s: %s", routes, exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    triage = raw.get("triage")
    return triage if isinstance(triage, dict) else {}


def list_destinations(
    space_root: str | Path,
    *,
    space: str = "",
    overrides: dict[str, Any] | None = None,
) -> list[Destination]:
    """Every place a file can land in *space_root*, in a stable order.

    Explicit overrides come first (they are what the operator wrote down), then
    the conventional anatomy, then the space's own ``.media`` vocabulary. The
    same resolved path is never offered twice — the first kind to claim it wins.
    """
    root = _abs(Path(space_root))
    triage = overrides if overrides is not None else load_overrides(root)
    kinds = triage.get("kinds") if isinstance(triage.get("kinds"), dict) else {}

    out: list[Destination] = []
    claimed: set[str] = set()
    used_kinds: dict[str, str] = {}

    def add(kind: str, path: Path, description: str) -> None:
        key = _resolve_key(path)
        if key in claimed or not _inside(path, root):
            return
        kind = _unique_kind(kind, path, used_kinds)
        claimed.add(key)
        used_kinds[kind] = key
        out.append(
            Destination(
                kind=kind,
                path=path,
                relpath=_relpath(path, root),
                description=description,
                space=space,
            )
        )

    # 1 — explicit configuration.
    for kind, spec in kinds.items():
        path, desc = _parse_kind_spec(root, spec)
        if path is not None:
            add(_clean_kind(kind), path, desc)

    # 2 — conventional anatomy.
    for spec in KIND_SPECS:
        path = _resolve_spec(root, spec)
        if path is not None:
            add(spec.kind, path, spec.description)

    # 3 — the space's own .media vocabulary.
    media = root / ".media"
    if media.is_dir():
        for child in sorted(media.iterdir()):
            if not child.is_dir() or child.is_symlink():
                continue
            name = child.name
            if name.startswith(".") or name.lower() in DISCOVERY_DENY:
                continue
            if _looks_like_repo(child):
                continue
            add(_clean_kind(name), child, f"{name} assets")

    return out


def destination_map(destinations: list[Destination]) -> dict[str, Destination]:
    """``{kind: destination}`` — kind ids are unique by construction of `add`."""
    return {d.kind: d for d in destinations}


def get_destination(destinations: list[Destination], kind: str) -> Destination | None:
    """The destination for *kind*, or None when it is not offered here."""
    for d in destinations:
        if d.kind == kind:
            return d
    return None


def triage_settings(space_root: str | Path, *, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Per-space ``triage`` knobs (``auto_file`` / ``min_confidence``), if any."""
    triage = overrides if overrides is not None else load_overrides(space_root)
    out: dict[str, Any] = {}
    if "auto_file" in triage:
        out["auto_file"] = bool(triage.get("auto_file"))
    try:
        if "min_confidence" in triage:
            out["min_confidence"] = max(0.0, min(1.0, float(triage["min_confidence"])))
    except (TypeError, ValueError):
        pass
    return out


# ── Helpers ──────────────────────────────────────────────────


def _resolve_spec(root: Path, spec: KindSpec) -> Path | None:
    for rel in spec.candidates:
        candidate = root / rel
        if candidate.is_dir():
            return _abs(candidate)
    if not spec.create:
        return None
    first = root / spec.candidates[0]
    if first.parent.is_dir():
        return _abs(first)
    return None


def _parse_kind_spec(root: Path, spec: Any) -> tuple[Path | None, str]:
    """Accept ``.media/x`` and ``{path: …, description: …}``."""
    desc = ""
    raw = spec
    if isinstance(spec, dict):
        raw = spec.get("path")
        desc = str(spec.get("description") or "")
    if not isinstance(raw, str) or not raw.strip():
        return None, ""
    p = Path(raw.strip())
    path = _abs(p if p.is_absolute() else root / p)
    if not path.is_dir() and not path.parent.is_dir():
        return None, ""
    return path, desc or f"files in {_relpath(path, root)}"


def _clean_kind(name: str) -> str:
    cleaned = _KIND_CLEAN.sub("-", str(name).strip().lower()).strip("-")
    return cleaned or "files"


def _unique_kind(kind: str, path: Path, used: dict[str, str]) -> str:
    """A kind must be unique: ``docs/`` and ``.media/docs`` are two destinations.

    The first claimer keeps the plain name; a later folder with the same name is
    qualified by its parent (``media-docs``), which is also what the card shows,
    so two buttons can never mean the same word.
    """
    if kind not in used:
        return kind
    parent = _clean_kind(path.parent.name.lstrip(".") or "space")
    candidate = f"{parent}-{kind}"
    counter = 2
    while candidate in used:
        candidate = f"{parent}-{kind}-{counter}"
        counter += 1
    return candidate


def _abs(path: Path) -> Path:
    """Lexical absolute path — symlinks and junctions are NOT followed.

    A NAVIG space keeps ``.media`` and ``.lab`` as junctions to a real store
    (``<space>/.media`` → ``C:\\studio\\<space>``), so ``Path.resolve()`` lands
    OUTSIDE the space and every containment/relpath check would reject the
    folder it is supposed to file into. Identity is lexical: the junction is the
    destination the operator sees, and it is the one to file through.
    """
    return Path(os.path.normpath(os.path.abspath(str(path))))


def _relpath(path: Path, root: Path) -> str:
    try:
        return _abs(path).relative_to(_abs(root)).as_posix()
    except ValueError:
        return _abs(path).as_posix()


def _resolve_key(path: Path) -> str:
    return str(_abs(path)).lower()


def _inside(path: Path, root: Path) -> bool:
    try:
        _abs(path).relative_to(_abs(root))
        return True
    except ValueError:
        return False


def _looks_like_repo(path: Path) -> bool:
    if (path / ".git").exists():
        return True
    try:
        names = {p.name for p in path.iterdir()}
    except OSError:
        return False
    # A git dir has HEAD/config plus objects/ or refs/. Three at once is a
    # deliberate signal — one stray file must not hide a real asset folder.
    return len(names & _REPO_MARKERS) >= 3
