"""The one writer behind every Navig Capture — deck route, Brain link and CLI.

``POST /api/deck/inbox/capture`` used to own this logic, so a caller without a browser
(the voice assistant, a script) had no way to save a note without re-implementing the
write. The rules live here instead:

* **Durable, then acknowledged.** The note is written atomically before anything returns.
* **A repeated id is the same note.** A retry after a lost answer finds the note already
  written — including one the inbox has since filed elsewhere, or one that was undone —
  and never writes a second copy.
* **A named Space is resolved or refused.** ``strict_space`` callers get ``unknown_space``
  / ``ambiguous_space`` with candidates instead of a note that quietly landed in the
  global inbox. The deck route keeps its historical lenient behaviour.
* **A linked machine writes on its Brain.** :func:`submit` never falls back to the local
  store when this install is a client.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from navig.inbox import capture_v1

logger = logging.getLogger(__name__)

#: Undone notes are moved here, never deleted: a voice "undo" must be recoverable.
UNDONE_DIR = "inbox-undone"
STATUS_UNDONE = "undone"

_CYRILLIC = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z",
    "и": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch",
    "ш": "sh", "щ": "sh", "ъ": "", "ы": "i", "ь": "", "э": "e", "ю": "iu", "я": "ia",
}


class CaptureRefused(ValueError):
    """A capture that was not written. ``code`` is stable; ``candidates`` name Spaces."""

    def __init__(self, message: str, *, code: str, candidates: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.candidates = list(candidates or [])


@dataclass(frozen=True)
class SpaceMatch:
    """How a spoken or typed Space name resolved."""

    space_id: str = ""
    path: Path | None = None
    candidates: list[str] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return self.path is not None


# ── Space names ──────────────────────────────────────────────────────────


def _fold(name: str) -> str:
    value = unicodedata.normalize("NFKC", str(name or "")).casefold().replace("ё", "е")
    if not re.search(r"[а-я]", value):
        value = "".join(
            c for c in unicodedata.normalize("NFKD", value) if not unicodedata.combining(c)
        )
    value = re.sub(r"[^0-9a-zа-я]+", " ", value).strip()
    return re.sub(r"\s+space$", "", value)


def _sound(name: str) -> str:
    """A spelling-independent key: ``схема`` and ``SCHEMA`` are one spoken name."""
    text = "".join(_CYRILLIC.get(c, c) for c in _fold(name)).replace(" ", "")
    for source, target in (("sch", "sh"), ("ph", "f"), ("ck", "k"), ("c", "k"),
                           ("y", "i"), ("w", "v"), ("x", "ks")):
        text = text.replace(source, target)
    return re.sub(r"(.)\1+", r"\1", text)


def _space_names() -> dict[str, tuple[Path, list[str]]]:
    from navig.spaces.resolver import discover_space_paths  # noqa: PLC0415
    from navig.spaces.space_manifest import load_space_manifest  # noqa: PLC0415

    out: dict[str, tuple[Path, list[str]]] = {}
    for space_id, cfg in (discover_space_paths() or {}).items():
        root = Path(str(cfg.path))
        names = [space_id, root.name]
        try:
            manifest = load_space_manifest(root)
        except Exception:  # noqa: BLE001 — a broken manifest leaves the id and folder name
            logger.debug("space manifest unreadable: %s", root, exc_info=True)
            manifest = None
        if manifest is not None:
            names.append(str(manifest.resolved_name or ""))
            aliases = manifest.get("aliases")
            if isinstance(aliases, list):
                names.extend(str(a) for a in aliases)
        out[space_id] = (root, [n for n in names if n.strip()])
    return out


def resolve_capture_space(name: str) -> SpaceMatch:
    """The one Space *name* refers to, else the candidates worth asking about.

    Exact spelling wins, then the same name spelled by ear (Cyrillic for a Latin name,
    with a Russian case ending). A partial match is only ever a candidate: guessing would
    file private text in the wrong project.
    """
    wanted = _fold(name)
    if not wanted:
        return SpaceMatch()
    spaces = _space_names()

    def pick(test: Any) -> list[str]:
        return [sid for sid, (_, names) in spaces.items() if any(test(n) for n in names)]

    def ending_free(value: str) -> str:
        return re.sub(r"[aeiou]+$", "", value)

    sound = _sound(name)
    tests: list[Any] = [lambda n: _fold(n) == wanted, lambda n: _sound(n) == sound]
    if re.search(r"[а-я]", wanted) and len(ending_free(sound)) >= 3:
        tests.append(lambda n: ending_free(_sound(n)) == ending_free(sound))
    for test in tests:
        hits = pick(test)
        if len(hits) == 1:
            return SpaceMatch(space_id=hits[0], path=spaces[hits[0]][0])
        if hits:
            return SpaceMatch(candidates=sorted(hits))
    near = pick(lambda n: len(sound) >= 3 and (sound in _sound(n) or (
        len(_sound(n)) >= 3 and _sound(n) in sound)))
    return SpaceMatch(candidates=sorted(near)[:5])


# ── destinations ─────────────────────────────────────────────────────────


def _global_inbox() -> Path:
    from navig.platform.paths import data_dir  # noqa: PLC0415

    return data_dir() / "inbox"


def _inbox_roots() -> list[tuple[Path, str]]:
    roots = [(_global_inbox(), "")]
    try:
        roots.extend((root / ".space" / "inbox", sid) for sid, (root, _) in _space_names().items())
    except Exception:  # noqa: BLE001 — the global inbox is still searchable
        logger.debug("space inbox discovery failed", exc_info=True)
    return roots


def _on_disk(capture_id: str) -> tuple[Path, str] | None:
    # The id is validated against _ID_RE by every caller, so it holds no glob characters.
    for root, space in _inbox_roots():
        if root.is_dir():
            for path in root.glob(f"*--{capture_id}.md"):
                return path, space
    return None


def _checked_id(capture_id: str) -> str:
    cid = str(capture_id or "").strip()
    if not capture_v1.valid_id(cid):
        raise CaptureRefused("id must be 8-64 letters, digits, '_' or '-'", code="invalid_id")
    return cid


# ── write · read · undo ──────────────────────────────────────────────────


def _duplicate(cap: capture_v1.Capture, *, dest: Path) -> dict[str, Any] | None:
    from navig.inbox.store import InboxStore  # noqa: PLC0415

    found = next(iter(dest.glob(f"*--{cap.id}.md")), None) if dest.is_dir() else None
    status = "pending"
    if found is None:
        elsewhere = _on_disk(cap.id)
        found = elsewhere[0] if elsewhere else None
    if found is None:
        try:
            event = InboxStore().find_capture(cap.id)
        except Exception:  # noqa: BLE001 — the files above are the primary evidence
            logger.debug("capture history unreadable", exc_info=True)
            event = None
        # A pending note whose file is gone was removed by hand, not filed: write it again.
        if event is None or event.status == "pending":
            return None
        found, status = Path(event.source_path), event.status
    return {"captured": status != STATUS_UNDONE, "duplicate": True, "path": str(found),
            "type": cap.kind, "id": cap.id, "v": cap.v, "status": status}


def write_capture(cap: capture_v1.Capture, dest: Path) -> dict[str, Any]:
    """Write *cap* into *dest* once and record the inbox event. Raises ``OSError``."""
    from navig.core.yaml_io import atomic_write_text  # noqa: PLC0415
    from navig.inbox.store import InboxEvent, InboxStore  # noqa: PLC0415

    slug = capture_v1.slug_for(cap.title)
    dest.mkdir(parents=True, exist_ok=True)
    if cap.is_v1:
        known = _duplicate(cap, dest=dest)
        if known is not None:
            return known
        target = dest / f"{slug}--{cap.id}.md"
    else:
        target = unique_path(dest, f"{slug}.md")
    note = capture_v1.render_note(cap)
    atomic_write_text(target, note)
    try:
        InboxStore().insert_event(
            InboxEvent(
                source_path=str(target),
                source_type="url" if cap.url else "capture",
                filename=target.name,
                size_bytes=len(note.encode()),
                status="pending",
            )
        )
    except Exception:  # noqa: BLE001 — the note is on disk; the inbox scan still finds it
        logger.debug("capture event insert failed", exc_info=True)
    out: dict[str, Any] = {"captured": True, "path": str(target), "type": cap.kind}
    if cap.is_v1:
        out.update(id=cap.id, v=cap.v, project=cap.project)
    return out


def unique_path(dest_dir: Path, filename: str) -> Path:
    """A non-colliding path in *dest_dir* for *filename* (basename only)."""
    safe = Path(filename).name or "upload.bin"
    target = dest_dir / safe
    i = 1
    while target.exists():
        target = dest_dir / f"{Path(safe).stem}_{i}{Path(safe).suffix}"
        i += 1
    return target


def capture_locally(body: dict[str, Any], *, space: str = "", dry_run: bool = False) -> dict[str, Any]:
    """Validate and write one v1 capture on THIS machine; a named Space must resolve."""
    cap = capture_v1.parse_body({"v": capture_v1.CAPTURE_VERSION, **body})
    dest, space_id = _global_inbox(), ""
    if space.strip():
        match = resolve_capture_space(space)
        if match.path is None:
            if match.candidates:
                raise CaptureRefused(f"'{space}' could be more than one Space",
                                     code="ambiguous_space", candidates=match.candidates)
            raise CaptureRefused(f"no Space is called '{space}'", code="unknown_space")
        dest, space_id = match.path / ".space" / "inbox", match.space_id
    if dry_run:
        return {"captured": False, "dry_run": True, "dest": str(dest), "id": cap.id,
                "space": space_id, "type": cap.kind}
    out = write_capture(cap, dest)
    if out.get("duplicate"):
        # Say where the note IS, not where this retry asked for it.
        located = _on_disk(cap.id)
        out["space"] = located[1] if located else space_id
    else:
        out["space"] = space_id
        out["recall"] = recall_index(Path(out["path"]))
    return out


def show_capture(capture_id: str) -> dict[str, Any]:
    """Read one capture back from disk by id."""
    from navig.core.yaml_io import read_text_retrying  # noqa: PLC0415
    from navig.inbox.store import InboxStore  # noqa: PLC0415

    cid = _checked_id(capture_id)
    located = _on_disk(cid)
    if located is None:
        event = InboxStore().find_capture(cid)
        if event is None:
            return {"found": False, "id": cid}
        return {"found": False, "id": cid, "status": event.status, "path": event.source_path}
    path, space = located
    fm, rest = capture_v1.read_note(read_text_retrying(path) or "")
    return {"found": True, "id": cid, "status": "saved", "path": str(path), "space": space,
            "content": capture_v1.note_content(fm or {}, rest), "frontmatter": fm or {}}


def undo_capture(capture_id: str, *, client: str = "") -> dict[str, Any]:
    """Move one capture out of the inbox (recoverable). *client* scopes it to its author."""
    from navig.inbox.store import InboxStore  # noqa: PLC0415
    from navig.platform.paths import data_dir  # noqa: PLC0415

    cid = _checked_id(capture_id)
    note = show_capture(cid)
    if not note["found"]:
        if note.get("status") == STATUS_UNDONE:
            return {"undone": True, "duplicate": True, "id": cid}
        if note.get("status"):
            raise CaptureRefused("that note has left the inbox, so it was not undone",
                                 code="already_filed")
        raise CaptureRefused(f"no capture has the id '{cid}'", code="not_found")
    author = str((note["frontmatter"].get("client") or {}).get("id") or "")
    if client and author != client:
        raise CaptureRefused("that note was written by something else", code="forbidden")
    source = Path(note["path"])
    kept = data_dir() / UNDONE_DIR
    kept.mkdir(parents=True, exist_ok=True)
    target = unique_path(kept, source.name)
    import shutil  # noqa: PLC0415 — a Space may live on another drive

    shutil.move(str(source), str(target))
    store = InboxStore()
    event = store.find_capture(cid)
    if event is not None and event.id is not None:
        store.update_event_status(event.id, STATUS_UNDONE)
    return {"undone": True, "id": cid, "space": note["space"], "kept_at": str(target)}


def recall_index(path: Path) -> dict[str, Any]:
    """Index one v1 capture into Recall now, so it is searchable at once. Only when the
    operator turned Recall on (``navig recall enable``) — capture alone never opts in."""
    try:
        from navig.config import get_config_manager  # noqa: PLC0415
        from navig.core.coerce import coerce_bool  # noqa: PLC0415

        if not coerce_bool(get_config_manager().get("recall.read_local"), default=False):
            return {"indexed": False, "reason": "recall is off (navig recall enable)"}
        from navig.recall.sources.capture import ingest_file  # noqa: PLC0415

        return ingest_file(path)
    except Exception as exc:  # noqa: BLE001 — the note is written; indexing retries on the next ingest
        logger.warning("recall: indexing the capture failed: %s", type(exc).__name__)
        return {"indexed": False, "error": type(exc).__name__}


# ── one entry for clients and the Brain ──────────────────────────────────

OPS = ("add", "show", "undo")


def run_local(op: str, args: dict[str, Any]) -> dict[str, Any]:
    """One operation on this machine's stores. The Brain runs exactly this for a client."""
    if op == "add":
        body = args.get("capture")
        if not isinstance(body, dict):
            raise CaptureRefused("capture must be an object", code="invalid")
        return capture_locally(body, space=str(args.get("space") or ""),
                               dry_run=args.get("dry_run") is True)
    if op == "show":
        return show_capture(str(args.get("id") or ""))
    if op == "undo":
        return undo_capture(str(args.get("id") or ""), client=str(args.get("client") or ""))
    raise CaptureRefused(f"unknown capture operation '{op}'", code="unknown_op")


def submit(op: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run *op* where the operator's notes live: the linked Brain, else this machine.

    Raises :class:`navig.brain.client.BrainUnavailable` when the Brain cannot answer. An
    unreadable link refuses too — "cannot tell" must not become a second set of notes.
    """
    from navig.brain.client import client_for_state  # noqa: PLC0415
    from navig.brain.link import read_brain_link_state  # noqa: PLC0415

    state = read_brain_link_state()
    client = client_for_state(state)
    if client is None:
        if not state.is_absent:
            raise CaptureRefused(
                "this machine's Brain link cannot be read, so nothing was written",
                code="brain_link_unreadable",
            )
        return {**run_local(op, args), "stored_on": "this machine"}
    data = client.inbox_op(op, args)
    if data.get("refused"):
        raise CaptureRefused(str(data.get("error") or "refused"), code=str(data["refused"]),
                             candidates=data.get("candidates"))
    return {**data, "stored_on": client.link.label}
