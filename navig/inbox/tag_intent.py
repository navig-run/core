"""Explicit caption tags — the operator's instruction beats the model.

A Telegram caption is the only place you can state intent before the file is
filed. These tags are read from it::

    #inbox                  "this one is for the inbox" (marker; also the default)
    #grabnite #navig        file it into that space      (registered space id)
    #branding #docs #lab    file it into that folder kind (logo/image aliases work)

Rules, in one place so the card can explain itself:

* a tag that resolves to a **real space** picks the space; otherwise it is
  treated as a folder kind; content hashtags (``#ai``, ``#design``) are ignored;
* **one** space tag and **one** folder tag is the fast path — it files with no
  model call at all (confidence 1.0, method ``tag``);
* an explicit folder tag is always confirmed, never guessed;
* two different space tags cannot both be true: the first wins, the card says so,
  and the file is never auto-filed;
* no tags at all is the normal path — the classifier decides and asks when it is
  unsure.

Pure parsing/resolution, no Telegram and no store: the same functions run under
tests, the CLI and the gateway.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

#: Tags that mean "this file is inbox material" and nothing else.
MARKERS: frozenset[str] = frozenset({"inbox", "triage", "naviginbox"})

#: What people actually type → the destination kind it means.
KIND_TAG_ALIASES: dict[str, str] = {
    "logo": "branding",
    "logos": "branding",
    "brand": "branding",
    "branding": "branding",
    "mark": "branding",
    "marks": "branding",
    "image": "images",
    "images": "images",
    "img": "images",
    "photo": "images",
    "photos": "images",
    "picture": "images",
    "pictures": "images",
    "screenshot": "images",
    "screenshots": "images",
    "screen": "images",
    "generated": "generated",
    "gen": "generated",
    "ai": "generated",
    "doc": "docs",
    "docs": "docs",
    "document": "docs",
    "documents": "docs",
    "pdf": "docs",
    "video": "videos",
    "videos": "videos",
    "clip": "videos",
    "clips": "videos",
    "audio": "audio",
    "voice": "audio",
    "music": "audio",
    "sound": "audio",
    "lab": "lab",
    "labs": "lab",
    "test": "lab",
    "tests": "lab",
    "experiment": "lab",
    "handoff": "handoff",
    "code": "handoff",
    "patch": "handoff",
    "source": "sources",
    "sources": "sources",
    "other": "other",
    "misc": "other",
}

_HASHTAG = re.compile(r"#([\w-]+)", re.UNICODE)
_NORMALISE = re.compile(r"[^a-z0-9]+")
_TRAILING = re.compile(r"#[\w-]+", re.UNICODE)


@dataclass(frozen=True)
class TagIntent:
    """What the caption literally asked for, resolved as far as it can be alone."""

    tags: tuple[str, ...] = ()
    marker: bool = False
    space: tuple[str, Path] | None = None
    spaces: tuple[tuple[str, Path], ...] = ()
    kind_tags: tuple[str, ...] = ()
    space_conflict: bool = False

    @property
    def explicit(self) -> bool:
        """True when the caption names a space or a folder this install knows."""
        if self.space is not None:
            return True
        return any(normalise(tag) in KIND_TAG_ALIASES for tag in self.kind_tags)

    @property
    def space_name(self) -> str:
        return self.space[0] if self.space else ""

    def tag_line(self, limit: int = 6) -> str:
        return " ".join(f"#{tag}" for tag in self.tags[:limit])


@dataclass(frozen=True)
class KindMatch:
    """A folder tag that matched — or several that disagree."""

    kind: str = ""
    tag: str = ""
    matches: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    @property
    def conflict(self) -> bool:
        return len(self.matches) > 1


def read_tags(caption: str | None) -> tuple[str, ...]:
    """Every ``#tag`` in the caption, lower-cased, de-duplicated, in order."""
    out: list[str] = []
    for match in _HASHTAG.finditer(caption or ""):
        tag = match.group(1).strip("-_").lower()
        if tag and tag not in out:
            out.append(tag)
    return tuple(out)


def strip_tags(text: str | None) -> str:
    """The caption without its tags — for filename slugs and model evidence."""
    return " ".join(_TRAILING.sub(" ", text or "").split())


def normalise(tag: str) -> str:
    return _NORMALISE.sub("-", (tag or "").strip().lower()).strip("-")


def resolve_tag_space(tag: str) -> tuple[str, Path] | None:
    """The space a tag names, or None when it names no space on this install.

    ``navig`` resolves to the workspace this code runs in, ``grabnite`` to that
    project — through the same resolver the CLI uses, so a tag can never invent a
    space the operator does not have.
    """
    wanted = normalise(tag)
    if not wanted:
        return None
    try:
        from navig.spaces.resolver import resolve_space  # noqa: PLC0415

        cfg = resolve_space(wanted)
    except Exception:  # noqa: BLE001 — an unknown tag is not an error
        return None
    path = Path(cfg.path)
    if not path.is_dir() or not (path / ".navig").is_dir():
        return None
    return cfg.canonical_name or wanted, path


def resolve_intent(
    caption: str | None,
    *,
    space_lookup: Callable[[str], tuple[str, Path] | None] | None = None,
) -> TagIntent:
    """Split a caption's tags into marker / space / folder-kind candidates."""
    lookup = space_lookup or resolve_tag_space
    tags = read_tags(caption)
    if not tags:
        return TagIntent()
    marker = any(tag in MARKERS for tag in tags)
    spaces: list[tuple[str, Path]] = []
    kind_tags: list[str] = []
    for tag in tags:
        if tag in MARKERS:
            continue
        found = lookup(tag)
        if found is not None:
            if found not in spaces:
                spaces.append(found)
            continue
        kind_tags.append(tag)
    return TagIntent(
        tags=tags,
        marker=marker,
        space=spaces[0] if spaces else None,
        spaces=tuple(spaces),
        kind_tags=tuple(kind_tags),
        space_conflict=len(spaces) > 1,
    )


def match_kind(tags: tuple[str, ...], available: list[str] | set[str]) -> KindMatch:
    """The destination kind a folder tag names, when it names exactly one.

    ``#logo`` and ``#logos`` both mean ``branding``; ``#vid`` does not mean
    anything. A tag only counts when the space actually has that folder.
    """
    kinds = set(available)
    matches: list[tuple[str, str]] = []
    for tag in tags:
        candidate = KIND_TAG_ALIASES.get(normalise(tag), normalise(tag))
        if candidate in kinds and candidate not in [kind for kind, _ in matches]:
            matches.append((candidate, tag))
    if len(matches) == 1:
        return KindMatch(kind=matches[0][0], tag=matches[0][1], matches=tuple(matches))
    return KindMatch(matches=tuple(matches))
