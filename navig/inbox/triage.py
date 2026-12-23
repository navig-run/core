"""navig.inbox.triage — the Telegram triage brain: classify, decide, file, undo.

One file arrives from Telegram. This module answers three questions, in order,
and every answer is recorded before it is acted on:

1. **Where does it belong?** — :func:`classify` turns the file's own evidence
   (format, name, caption, forward origin, OCR, transcript, vision description)
   into a :class:`Proposal`: one destination kind inside the target space, a
   confidence, one sentence of why, and the runners-up that become the card's
   escape hatches.
2. **Do we act alone?** — :func:`should_auto` is the whole product decision.
   A deterministic format rule (a PDF *is* a document) and a confident decision
   model act on their own; a heuristic never does; anything under the confidence
   gate — or too close to its runner-up — asks for one tap.
3. **How do we undo it?** — :func:`file_item` copies the cached Telegram file
   into the destination and writes a ``.meta.json`` sidecar (sha256, provenance,
   the text it was classified on). :func:`undo_item` refuses to delete a file
   that changed after filing. Nothing here ever touches the Telegram message or
   the catalog's media cache: the cache is the safety net, the space is the home.

The Telegram surface itself lives in :mod:`navig.telegram.telegram_triage`; this
module has no Telegram dependency and is exercised directly by tests and by
``navig inbox tg test``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from navig.inbox.destinations import (
    Destination,
    destination_map,
    get_destination,
    list_destinations,
    triage_settings,
)
from navig.inbox.router import _unique_path  # the one collision policy in the tree
from navig.inbox.store import InboxStore, TriageItem
from navig.inbox.tag_intent import KindMatch, TagIntent, match_kind, read_tags, resolve_intent
from navig.inbox.tag_intent import strip_tags as strip_caption_tags

logger = logging.getLogger("navig.inbox.triage")

#: The classifier answer that files nothing (a meme, a conversation, a one-off).
KEEP = "keep"

#: Hard cap on any one extracted field handed to a model or a card.
TEXT_CAP = 1500

#: A dead LLM provider stalls instead of failing. One stall pauses LLM
#: classification for this long rather than paying it again for every file.
_LLM_COOLDOWN_S = 600.0
_llm_backoff_until = 0.0


def llm_paused() -> bool:
    """True while LLM classification is in its post-failure cooldown."""
    return time.time() < _llm_backoff_until


def _llm_ready() -> bool:
    return not llm_paused()


def _llm_trip(reason: str) -> None:
    global _llm_backoff_until
    _llm_backoff_until = time.time() + _LLM_COOLDOWN_S
    logger.info("triage: LLM classification paused for %.0fs (%s)", _LLM_COOLDOWN_S, reason)


def reset_llm_backoff_for_tests() -> None:
    global _llm_backoff_until
    _llm_backoff_until = 0.0

_DOC_SUFFIXES = frozenset(
    {".pdf", ".doc", ".docx", ".odt", ".rtf", ".xls", ".xlsx", ".ods", ".ppt", ".pptx",
     ".txt", ".md", ".csv", ".tsv", ".epub"}
)
_IMAGE_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".avif", ".svg"}
)
_AUDIO_SUFFIXES = frozenset(
    {".mp3", ".m4a", ".ogg", ".oga", ".opus", ".wav", ".flac", ".aac", ".wma", ".amr"}
)
_VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mpeg", ".mpg"})
_ARCHIVE_SUFFIXES = frozenset({".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"})
_CODE_SUFFIXES = frozenset(
    {".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java",
     ".kt", ".cs", ".php", ".rb", ".swift", ".c", ".h", ".cpp", ".hpp", ".sh", ".bash",
     ".ps1", ".psm1", ".bat", ".sql", ".css", ".scss", ".vue", ".svelte", ".lua", ".ex",
     ".exs", ".dart", ".patch", ".diff"}
)

#: Catalog media kinds → media class (the catalog uses Telegram's own names).
_AUDIO_KINDS = frozenset({"voice", "audio", "video_note", "voice_message"})
_VIDEO_KINDS = frozenset({"video", "animation", "video_message"})
_IMAGE_KINDS = frozenset({"photo", "image", "sticker"})
_DOC_KINDS = frozenset({"document", "file"})

_GENERIC_STEM = re.compile(
    r"^(file|photo|image|img|document|doc|video|vid|audio|voice|animation|telegram"
    r"|download|unknown|untitled|attachment|scan)[-_ ]?\d*$",
    re.IGNORECASE,
)
_DATE_PREFIX = re.compile(r"^\d{4}[-_]?\d{2}[-_]?\d{2}")
_SLUG_WORD = re.compile(r"[a-z0-9]{3,}")
#: Words that mean a kind even when the folder description does not say them.
#: The heuristic only orders buttons, but a "logo" that ranks below "images"
#: makes the card feel wrong — and a card that feels wrong gets ignored.
KIND_ALIASES: dict[str, tuple[str, ...]] = {
    "branding": (
        "logo", "logos", "wordmark", "brandmark", "brand", "branding", "monogram",
        "favicon", "icon", "palette", "identity", "mark", "typography",
    ),
    "generated": (
        "generated", "generate", "midjourney", "dalle", "dall", "sdxl", "flux",
        "render", "concept", "imagine", "prompt", "diffusion",
    ),
    "images": (
        "image", "photo", "picture", "screenshot", "screen", "mockup", "visual",
        "reference", "wallpaper", "thumbnail",
    ),
    "docs": (
        "document", "pdf", "spec", "specification", "contract", "invoice", "report",
        "guide", "manual", "proposal", "paper", "spreadsheet", "sheet", "memo",
        "legal", "policy",
    ),
    "videos": ("video", "clip", "recording", "reel", "footage", "animation", "movie"),
    "audio": ("audio", "voice", "music", "sound", "track", "speech", "song", "podcast"),
    "lab": (
        "test", "trial", "experiment", "analysis", "analyse", "analyze", "scratch",
        "debug", "sample", "fixture", "draft", "wip",
    ),
    "sources": ("source", "download", "downloaded", "dump", "raw", "import", "export"),
    "handoff": ("handoff", "patch", "bundle", "review", "diff"),
}

_SLUG_STOP = frozenset(
    {"the", "and", "for", "with", "this", "that", "from", "into", "your", "our", "are",
     "was", "have", "has", "not", "but", "you", "all", "can", "its", "png", "jpg", "jpeg",
     "image", "photo", "screenshot", "file", "document", "https", "http", "www", "com",
     "new", "final", "copy", "updated", "version"}
)

#: Scoring keeps the words the slug builder throws away — "screenshot" is exactly
#: the evidence that separates images from videos.
_SCORE_STOP = frozenset(
    {"the", "and", "for", "with", "this", "that", "from", "into", "your", "our", "are",
     "was", "have", "has", "not", "but", "you", "all", "can", "its", "https", "http",
     "www", "com", "new", "one", "two", "now", "out", "get", "use"}
)


class TriageError(Exception):
    """A triage action that cannot proceed — always carries the operator's reason."""


# ── Settings ─────────────────────────────────────────────────


@dataclass(frozen=True)
class TriageSettings:
    """The global ``telegram.triage`` config, with safe defaults.

    ``chat_ids`` empty means "every chat the bot is already authorised in" — the
    channel's own authorisation gate is the security boundary, not this list.
    """

    enabled: bool = False
    space: str = ""
    chat_ids: tuple[int, ...] = ()
    auto_file: bool = True
    min_confidence: float = 0.85
    margin: float = 0.12
    use_llm: bool = True

    def accepts_chat(self, chat_id: Any) -> bool:
        if not self.chat_ids:
            return True
        try:
            return int(chat_id) in self.chat_ids
        except (TypeError, ValueError):
            return False

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "space": self.space,
            "chat_ids": list(self.chat_ids),
            "auto_file": self.auto_file,
            "min_confidence": self.min_confidence,
            "margin": self.margin,
            "use_llm": self.use_llm,
        }


def settings_from_config() -> TriageSettings:
    """Read ``telegram.triage``; never raises — an unreadable config means off."""
    raw: dict[str, Any] = {}
    try:
        from navig.config import get_config_manager  # noqa: PLC0415

        cm = get_config_manager()
        block = (cm.global_config or {}).get("telegram", {}).get("triage", {})
        if isinstance(block, dict):
            raw = block
    except Exception as exc:  # noqa: BLE001
        logger.debug("triage config unreadable: %s", exc)

    from navig.core.coerce import coerce_bool  # noqa: PLC0415

    try:
        min_conf = float(raw.get("min_confidence", 0.85))
    except (TypeError, ValueError):
        min_conf = 0.85
    try:
        margin = float(raw.get("margin", 0.12))
    except (TypeError, ValueError):
        margin = 0.12
    return TriageSettings(
        enabled=coerce_bool(raw.get("enabled"), False),
        space=str(raw.get("space") or ""),
        chat_ids=_chat_ids(raw.get("chat_ids")),
        auto_file=coerce_bool(raw.get("auto_file", True), True),
        min_confidence=max(0.0, min(1.0, min_conf)),
        margin=max(0.0, min(1.0, margin)),
        use_llm=coerce_bool(raw.get("use_llm", True), True),
    )


def _chat_ids(value: Any) -> tuple[int, ...]:
    if value in (None, "", []):
        return ()
    items = value if isinstance(value, (list, tuple, set)) else str(value).replace(";", ",").split(",")
    out: list[int] = []
    for item in items:
        try:
            out.append(int(str(item).strip()))
        except (TypeError, ValueError):
            continue
    return tuple(out)


def resolve_space_target(name: str | None = None) -> tuple[str, Path]:
    """``(canonical space name, space root)`` — never a folder that does not exist."""
    from navig.spaces.resolver import get_default_space, resolve_space  # noqa: PLC0415

    target = (name or "").strip()
    if not target:
        try:
            from navig.commands.space import get_active_space  # noqa: PLC0415

            target = (get_active_space() or "").strip()
        except Exception:  # noqa: BLE001 — no active space is a normal state
            target = ""
        target = target or get_default_space()
    cfg = resolve_space(target)
    path = Path(cfg.path)
    if not path.is_dir():
        raise TriageError(f"space {target or '?'!r} has no folder on disk ({path})")
    return cfg.canonical_name, path


# ── Source context ───────────────────────────────────────────


@dataclass(frozen=True)
class SourceContext:
    """Everything known about one arriving file, before a destination is chosen."""

    chat_id: int = 0
    message_id: int | None = None
    media_id: int | None = None
    filename: str = ""
    kind: str = ""
    mime: str = ""
    size: int = 0
    caption: str = ""
    sender: str = ""
    forward_from: str = ""
    source_path: str = ""
    ocr: str = ""
    transcript: str = ""
    description: str = ""

    @property
    def suffix(self) -> str:
        return Path(self.filename).suffix.lower()

    @property
    def display_name(self) -> str:
        return self.filename or f"{self.kind or 'file'} #{self.message_id or self.media_id or '?'}"

    @property
    def media_class(self) -> str:
        return media_class(self.kind, self.mime, self.suffix)

    def text(self, cap: int = TEXT_CAP) -> str:
        """The classifier's evidence, labelled so the model cannot confuse fields."""
        parts: list[str] = []
        if self.filename:
            parts.append(f"Filename: {self.filename}")
        parts.append(f"Type: {self.mime or self.kind or 'unknown'}")
        if self.caption:
            parts.append(f"Caption: {self.caption[:cap]}")
        if self.forward_from:
            parts.append(f"Forwarded from: {self.forward_from}")
        if self.sender:
            parts.append(f"Sender: {self.sender}")
        if self.description:
            parts.append(f"Visual description: {self.description[:cap]}")
        if self.ocr:
            parts.append(f"Text in the file (OCR): {self.ocr[:cap]}")
        if self.transcript:
            parts.append(f"Transcript: {self.transcript[:cap]}")
        return "\n".join(parts)


def media_class(kind: str, mime: str = "", suffix: str = "") -> str:
    """``image | audio | video | document | archive | other`` — format, not intent."""
    k = (kind or "").lower()
    m = (mime or "").lower()
    s = (suffix or "").lower()
    if k in _AUDIO_KINDS or m.startswith("audio/") or s in _AUDIO_SUFFIXES:
        return "audio"
    if k in _VIDEO_KINDS or m.startswith("video/") or s in _VIDEO_SUFFIXES:
        return "video"
    if k in _IMAGE_KINDS or m.startswith("image/") or s in _IMAGE_SUFFIXES:
        return "image"
    # Code BEFORE archive/document: a .tsx sent as text/plain is a hand-off.
    if s in _CODE_SUFFIXES:
        return "code"
    # Archive BEFORE document: a zip's mime is application/*, and "a document by
    # format" must never auto-file an archive into the docs folder.
    if s in _ARCHIVE_SUFFIXES or "zip" in m or "compressed" in m:
        return "archive"
    if (
        k in _DOC_KINDS
        or s in _DOC_SUFFIXES
        or m.startswith("text/")
        or m in {"application/pdf", "application/msword", "application/rtf"}
        or m.startswith("application/vnd.")
    ):
        return "document"
    return "other"


def context_from_media(media: dict[str, Any], payload: dict[str, Any] | None = None) -> SourceContext:
    """Build a :class:`SourceContext` from a catalog media row + raw message payload."""
    payload = payload or {}
    caption = str(payload.get("caption") or payload.get("text") or "").strip()
    sender = _person_name(payload.get("from")) or str(media.get("sender_name") or "")
    return SourceContext(
        chat_id=int(media.get("chat_id") or 0),
        message_id=media.get("message_id"),
        media_id=media.get("id"),
        filename=str(media.get("filename") or ""),
        kind=str(media.get("kind") or ""),
        mime=str(media.get("mime") or ""),
        size=int(media.get("size") or 0),
        caption=caption,
        sender=sender,
        forward_from=forward_origin(payload),
        source_path=str(media.get("local_path") or ""),
        ocr=str(media.get("ocr_text") or ""),
        transcript=str(media.get("transcript") or ""),
        description=str(media.get("ai_description") or ""),
    )


def forward_origin(payload: dict[str, Any]) -> str:
    """Who a forwarded file came from — the strongest destination signal there is."""
    origin = payload.get("forward_origin")
    if isinstance(origin, dict):
        for key in ("chat", "sender_user", "user", "sender_chat"):
            name = _person_name(origin.get(key))
            if name:
                return name
        return str(origin.get("type") or "")
    name = _person_name(payload.get("forward_from_chat")) or _person_name(payload.get("forward_from"))
    return name or ""


def _person_name(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    return str(
        obj.get("title") or obj.get("name") or obj.get("first_name") or obj.get("username") or ""
    )


# ── Proposals ────────────────────────────────────────────────


@dataclass(frozen=True)
class Proposal:
    """One classification answer: the folder, how sure, why, and the near misses."""

    kind: str
    confidence: float = 0.0
    method: str = "heuristic"  # rule | clef | llm | tag | heuristic
    reason: str = ""
    alternatives: tuple[tuple[str, float], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "confidence": round(self.confidence, 4),
            "method": self.method,
            "reason": self.reason,
            "alternatives": [[k, round(v, 4)] for k, v in self.alternatives],
        }


def classify(
    ctx: SourceContext,
    destinations: list[Destination],
    *,
    use_llm: bool = True,
) -> Proposal:
    """Best destination for *ctx*, in descending order of trustworthiness.

    Deterministic format rule → decision model → LLM → heuristic. A failure in
    any layer falls through to the next; the heuristic never reaches the
    auto-file gate, so a guess is always one tap away from being wrong safely.
    """
    if not destinations:
        raise TriageError("no destinations in this space — nothing to file into")

    rule = _rule_proposal(ctx, destinations)
    if rule is not None:
        return rule

    if use_llm:
        clef = _clef_proposal(ctx, destinations)
        if clef is not None:
            return clef
        llm = _llm_proposal(ctx, destinations)
        if llm is not None:
            return llm

    return _heuristic_proposal(ctx, destinations)


def _rule_proposal(ctx: SourceContext, destinations: list[Destination]) -> Proposal | None:
    """Format alone settles some files — a PDF is a document, a video is a video."""
    by_kind = destination_map(destinations)
    media = ctx.media_class
    targets: tuple[str, ...] = ()
    label = ""
    if media == "document":
        targets, label = ("docs",), "a document by format"
    elif media == "audio":
        targets, label = ("audio",), "an audio file"
    elif media == "video":
        targets, label = ("videos",), "a video file"
    elif media == "code":
        targets, label = ("handoff",), "a source-code file"
    # An archive is deliberately NOT a rule: "a zip" says nothing about where it
    # belongs, so it goes through the model (or asks), never auto-files.
    if not targets:
        return None
    for kind in targets:
        if kind in by_kind:
            return Proposal(
                kind=kind,
                confidence=0.98,
                method="rule",
                reason=f"{label} ({ctx.mime or ctx.suffix or ctx.kind or 'file'})",
            )
    return None


def _clef_proposal(ctx: SourceContext, destinations: list[Destination]) -> Proposal | None:
    """The operator's decision model (``navig decider on``), when it is active."""
    try:
        from navig.agent import decide  # noqa: PLC0415

        options = {d.kind: d.description or d.relpath for d in destinations}
        answers = decide.decide(
            ctx.text(),
            [decide.choice("destination", "Which folder of this project should the file be filed in?", options)],
            use="inbox_sort",
        )
        if not answers or "destination" not in answers:
            return None
        decision = answers["destination"]
        kind = _normalise(decision.answer, destinations)
        if kind is None:
            return None
        alts = tuple(
            (k, float(p)) for k, p in decision.ranked() if _normalise(k, destinations) not in (None, kind)
        )[:3]
        return Proposal(
            kind=kind,
            confidence=float(decision.confidence),
            method="clef",
            reason=f"decision model, {float(decision.confidence):.0%} sure",
            alternatives=alts,
        )
    except Exception as exc:  # noqa: BLE001 — any failure falls through to the LLM
        logger.debug("clef classification unavailable: %s", exc)
        return None


def _llm_proposal(ctx: SourceContext, destinations: list[Destination]) -> Proposal | None:
    """A configured LLM's answer, as JSON. Never raises, never stalls twice.

    A dead provider does not answer with an error — it stalls until the timeout
    and returns nothing. Measured here: 12s per image on one misconfigured
    provider, which would delay every card. One failure pauses LLM classification
    for :data:`_LLM_COOLDOWN_S`; the deterministic rules and the heuristic keep
    working in the meantime, so the inbox never becomes unusable because a model
    went away.
    """
    if not _llm_ready():
        return None
    from navig.llm.generate import llm_generate  # noqa: PLC0415 — optional dependency path

    catalogue = "\n".join(f"- {d.kind}: {d.relpath} — {d.description}" for d in destinations)
    prompt = (
        "You file ONE file into ONE folder of a project space. The operator sent "
        "this file TO the bot so it gets filed — pick the folder it belongs in; "
        "'leave it alone' is not an answer.\n"
        f"Folders:\n{catalogue}\n\n"
        f"{ctx.text()}\n\n"
        'Answer with JSON only: {"destination": "<folder id>", '
        '"confidence": 0.0-1.0, "reason": "<at most 12 words>"}'
    )
    try:
        raw = llm_generate(
            [{"role": "user", "content": prompt}],
            mode="coding",
            timeout=8.0,
        )
    except Exception as exc:  # noqa: BLE001 — no LLM configured is normal
        logger.debug("llm classification unavailable: %s", exc)
        _llm_trip(f"call failed: {exc}")
        return None
    if not (raw or "").strip():
        _llm_trip("empty response")
        return None
    match = re.search(r"\{[^{}]+\}", raw, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group())
    except json.JSONDecodeError:
        return None
    kind = _normalise(data.get("destination"), destinations)
    if kind is None:
        return None
    try:
        confidence = max(0.0, min(1.0, float(data.get("confidence", 0.5))))
    except (TypeError, ValueError):
        confidence = 0.5
    return Proposal(
        kind=kind,
        confidence=confidence,
        method="llm",
        reason=str(data.get("reason") or "")[:120],
    )


def _heuristic_proposal(ctx: SourceContext, destinations: list[Destination]) -> Proposal:
    """Keyword order only — useful for the buttons, never trusted to file alone."""
    scores = _score(ctx.text(), destinations)
    score_of = dict(scores)
    defaults = _type_defaults(ctx.media_class)
    position = {d.kind: i for i, d in enumerate(destinations)}

    def rank(kind: str) -> tuple[float, int, int]:
        # Evidence first, then what this file FORMAT usually means, then the
        # space's own order. A format default may never outrank a keyword hit:
        # "midjourney render" is a generated image, not "images" on a coin flip.
        pref = defaults.index(kind) if kind in defaults else len(defaults)
        return (-score_of.get(kind, 0.0), pref, position.get(kind, 99))

    order = sorted((d.kind for d in destinations), key=rank)
    best = order[0]
    top = score_of.get(best, 0.0)
    # Deliberately below any sane auto-file gate: a heuristic proposes, it never acts.
    confidence = min(0.55, 0.3 + 0.05 * top)
    reason = "keywords in the name/caption" if top else "no strong signal — pick one"
    return Proposal(
        kind=best,
        confidence=round(confidence, 3),
        method="heuristic",
        reason=reason,
        alternatives=tuple((k, score_of.get(k, 0.0)) for k in order[1:4]),
    )


def _type_defaults(media: str) -> tuple[str, ...]:
    if media == "image":
        return ("images", "branding", "generated")
    if media == "document":
        return ("docs", "lab")
    if media == "video":
        return ("videos",)
    if media == "audio":
        return ("audio",)
    if media == "code":
        return ("handoff", "lab")
    if media == "archive":
        return ("lab", "sources")
    return ()


def _score(text: str, destinations: list[Destination]) -> list[tuple[str, float]]:
    """Keyword overlap between the file's evidence and each destination.

    Prefix-tolerant on purpose: ``logo`` must match ``logos``, ``spec`` must
    match ``specification``. Length floor keeps one letter from vouching for a
    folder, and stop-words keep format names from swamping intent.
    """
    tokens = {
        t for t in _SLUG_WORD.findall((text or "").lower()) if t not in _SCORE_STOP and len(t) > 2
    }
    out: list[tuple[str, float]] = []
    for d in destinations:
        words = {
            t
            for t in _SLUG_WORD.findall(
                f"{d.kind} {d.relpath} {d.description}".lower()
            )
            if len(t) > 2
        }
        words |= {a for a in KIND_ALIASES.get(d.kind, ())}
        out.append((d.kind, float(_overlap(tokens, words))))
    out.sort(key=lambda kv: kv[1], reverse=True)
    return out


def _overlap(tokens: set[str], words: set[str]) -> int:
    hits = 0
    for token in tokens:
        if token in words:
            hits += 1
            continue
        if len(token) >= 4 and any(
            len(word) >= 4 and (word.startswith(token) or token.startswith(word)) for word in words
        ):
            hits += 1
    return hits


def _normalise(answer: Any, destinations: list[Destination]) -> str | None:
    """Map a model's answer onto a real destination kind (or KEEP), else None."""
    if not isinstance(answer, str):
        return None
    wanted = answer.strip().lower()
    if wanted == KEEP:
        return KEEP
    for d in destinations:
        if d.kind == wanted or d.relpath.lower() == wanted:
            return d.kind
    return None


# ── The one product decision: act alone, or ask ───────────────


@dataclass(frozen=True)
class AutoDecision:
    auto: bool
    why: str

def should_auto(
    proposal: Proposal,
    settings: TriageSettings,
    space_overrides: dict[str, Any] | None = None,
) -> AutoDecision:
    """Verdict for one proposal. Every "no" is a sentence the card can show.

    Auto-file needs all of: the feature on, a backend that is allowed to act, a
    destination that is not ``keep``, confidence over the gate, and daylight
    between the winner and its runner-up. Anything else is one tap — which is
    the point: unattended filing is only acceptable while it is obviously right.
    """
    over = space_overrides or {}
    auto_file = bool(over.get("auto_file", settings.auto_file))
    gate = float(over.get("min_confidence", settings.min_confidence))

    if not auto_file:
        return AutoDecision(False, "auto-file is off — tap to confirm")
    if proposal.kind == KEEP:
        return AutoDecision(False, "leaving it in Telegram is never automatic")
    if proposal.method not in {"rule", "clef", "tag"}:
        # A general LLM (or the keyword heuristic) is allowed to put the right
        # button first. It is not allowed to move a file on its own: measured
        # 2026-10-21, a capable model answered "keep · 95%" for a logo the
        # operator had just sent the bot to be filed. Auto-file needs a
        # deterministic rule, an explicit tag, or the calibrated decision model.
        return AutoDecision(False, f"{proposal.method} only proposes")
    if proposal.confidence < gate:
        return AutoDecision(False, f"{proposal.confidence:.0%} sure — below the {gate:.0%} gate")
    if proposal.alternatives:
        runner_up = proposal.alternatives[0][1]
        if runner_up > 0 and proposal.confidence - runner_up < settings.margin:
            return AutoDecision(False, "too close to the runner-up")
    return AutoDecision(True, f"{proposal.confidence:.0%} sure")


def decide_with_intent(
    ctx: SourceContext,
    settings: TriageSettings,
    destinations: list[Destination],
    knobs: dict[str, Any] | None,
    intent: TagIntent,
) -> tuple[Proposal, "AutoDecision"]:
    """Tags first, then the classifier. Every branch returns a card-ready verdict.

    One place for the whole precedence order, so the gateway, the CLI dry-run and
    the tests can never disagree about what a caption meant:

    1. two space tags → the first wins, but the file is **never** auto-filed;
    2. one folder tag → file it there with no model call (confidence 1.0);
    3. otherwise → the classifier decides in the tagged/default space.
    """
    if intent.space_conflict:
        base = classify(ctx, destinations, use_llm=False)
        named = " ".join(f"#{name}" for name, _ in intent.spaces[:3])
        return base, AutoDecision(
            False, f"two space tags disagree ({named}) — using #{intent.space[0]}, tap to confirm"
        )

    folder = tag_kind(intent.kind_tags, [d.kind for d in destinations])
    if folder.conflict:
        base = classify(ctx, destinations, use_llm=False)
        named = " ".join(f"#{tag}" for _, tag in folder.matches[:3])
        return base, AutoDecision(False, f"two folder tags disagree ({named}) — tap one")

    if folder.kind:
        explicit = Proposal(
            kind=folder.kind, confidence=1.0, method="tag", reason=f"chosen by #{folder.tag}"
        )
        return explicit, should_auto(explicit, settings, knobs)

    proposal = classify(ctx, destinations, use_llm=settings.use_llm)
    return proposal, should_auto(proposal, settings, knobs)


# ── Filing ───────────────────────────────────────────────────


@dataclass(frozen=True)
class FilingResult:
    ok: bool
    path: Path | None = None
    sidecar: Path | None = None
    sha256: str = ""
    size: int = 0
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "path": str(self.path) if self.path else None,
            "sidecar": str(self.sidecar) if self.sidecar else None,
            "sha256": self.sha256,
            "size": self.size,
            "error": self.error,
        }


def target_name(ctx: SourceContext, destination: Destination, *, now: float | None = None) -> str:
    """A stable, chronological name; a meaningful original name is kept verbatim.

    Telegram names are often ``file_0.jpg`` / ``photo_3.jpg``, which is why the
    generic set is replaced by ``<kind>-<slug of what it is>``. A real name is
    never thrown away — it only gains the date, so the folder sorts by time.
    """
    suffix = ctx.suffix or mimetypes.guess_extension(ctx.mime or "") or ""
    stem = Path(ctx.filename).stem.strip()
    if not stem or len(stem) < 3 or _GENERIC_STEM.match(stem):
        slug = _slug(ctx.caption or ctx.description or ctx.ocr or "")
        ident = ctx.message_id or ctx.media_id or "?"
        stem = f"{destination.kind}-{slug}" if slug else f"{destination.kind}-telegram-{ident}"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._") or destination.kind
    if _DATE_PREFIX.match(stem):
        return f"{stem}{suffix}"
    stamp = datetime.fromtimestamp(now if now is not None else time.time(), tz=timezone.utc).strftime("%Y%m%d")
    return f"{stamp}_{stem}{suffix}"


def _slug(text: str, words: int = 4) -> str:
    found = [
        w
        for w in _SLUG_WORD.findall(strip_caption_tags(text).lower())
        if w not in _SLUG_STOP
    ]
    return "-".join(found[:words])


def sidecar_path(target: Path) -> Path:
    return target.with_name(f"{target.name}.meta.json")


def build_sidecar(
    ctx: SourceContext,
    destination: Destination,
    proposal: Proposal | None,
    *,
    sha256: str,
    filed_at: float | None = None,
) -> dict[str, Any]:
    """Provenance that survives without NAVIG: what it is, where it came from, why."""
    return {
        "navig_triage": 1,
        "filed_at": datetime.fromtimestamp(
            filed_at if filed_at is not None else time.time(), tz=timezone.utc
        ).isoformat(),
        "space": destination.space,
        "kind": destination.kind,
        "destination": destination.relpath,
        "classification": proposal.as_dict() if proposal else None,
        "original_name": ctx.filename,
        "sha256": sha256,
        "size_bytes": ctx.size,
        "source": {
            "channel": "telegram",
            "chat_id": ctx.chat_id,
            "message_id": ctx.message_id,
            "media_id": ctx.media_id,
            "sender": ctx.sender,
            "forwarded_from": ctx.forward_from,
        },
        "text": {
            "caption": ctx.caption[:TEXT_CAP],
            "ocr": ctx.ocr[:TEXT_CAP],
            "visual_description": ctx.description[:TEXT_CAP],
            "transcript": ctx.transcript[:TEXT_CAP],
        },
    }


def file_item(
    ctx: SourceContext,
    destination: Destination,
    *,
    store: InboxStore | None = None,
    item_id: int | None = None,
    proposal: Proposal | None = None,
) -> FilingResult:
    """Copy the cached Telegram file into *destination* and write its sidecar.

    The copy, not a move: the catalog's media cache keeps its local path, so a
    re-analysis or a deck preview never breaks, and every failure here is
    recoverable from the cache. A failed copy leaves nothing half-written.
    """
    src = Path(ctx.source_path) if ctx.source_path else None
    if src is None or not src.is_file():
        return FilingResult(False, error=f"source file missing ({ctx.source_path or 'no path'})")
    try:
        destination.path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return FilingResult(False, error=f"cannot create {destination.path}: {exc}")

    target = destination.path / target_name(ctx, destination)
    if target.exists():  # `_unique_path` only ever produces the _1/_2… form
        target = _unique_path(target)
    try:
        shutil.copy2(src, target)
    except OSError as exc:
        target.unlink(missing_ok=True)
        return FilingResult(False, error=f"copy failed: {exc}")

    sha = _sha256_file(target)
    meta = build_sidecar(ctx, destination, proposal, sha256=sha)
    side = sidecar_path(target)
    try:
        _atomic_write_text(side, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    except OSError as exc:
        target.unlink(missing_ok=True)
        return FilingResult(False, error=f"cannot write provenance: {exc}")

    if store is not None and item_id is not None:
        # Merge, never replace: the row already carries the evidence snapshot the
        # card rebuilds itself from, and the filing facts are added to it.
        existing: dict[str, Any] = {}
        try:
            current = store.get_triage(item_id)
            existing = json.loads((current.meta if current else "") or "{}")
        except (json.JSONDecodeError, TypeError):
            existing = {}
        existing.update({"sha256": sha, "sidecar": str(side), "filed_size": ctx.size})
        store.update_triage(
            item_id,
            status="filed",
            kind=destination.kind,
            destination=destination.relpath,
            result_path=str(target),
            meta=json.dumps(existing),
            error=None,
        )
    return FilingResult(True, path=target, sidecar=side, sha256=sha, size=ctx.size)


def keep_item(item_id: int, store: InboxStore, *, reason: str = "") -> TriageItem:
    """Record "left in Telegram" — the file is not touched anywhere."""
    item = store.get_triage(item_id)
    if item is None:
        raise TriageError(f"no triage item #{item_id}")
    store.update_triage(item_id, status="kept", error=None)
    updated = store.get_triage(item_id)
    return updated or item


def undo_item(item_id: int, store: InboxStore) -> dict[str, Any]:
    """Reverse one filing: remove the copy and its sidecar, keep every record.

    Refuses when the filed file changed after it was written — deleting a file
    someone edited is not an undo, it is data loss. The Telegram message and the
    media cache are never touched, so a wrong undo can always be redone.
    """
    item = store.get_triage(item_id)
    if item is None:
        raise TriageError(f"no triage item #{item_id}")
    if item.status != "filed":
        raise TriageError(f"item #{item_id} is {item.status}, not filed — nothing to undo")
    target = Path(item.result_path) if item.result_path else None
    if target is None or not target.is_file():
        store.update_triage(item_id, status="error", error="filed copy is already gone")
        raise TriageError(f"filed copy is already gone ({item.result_path or 'no path'})")

    meta: dict[str, Any] = {}
    try:
        meta = json.loads(item.meta or "{}")
    except json.JSONDecodeError:
        meta = {}
    expected = str(meta.get("sha256") or "")
    if expected and _sha256_file(target) != expected:
        raise TriageError(f"refusing to delete {target.name}: it changed after filing")

    side = sidecar_path(target)
    removed = [str(target)]
    try:
        target.unlink()
    except OSError as exc:
        raise TriageError(f"cannot remove {target}: {exc}") from exc
    if side.is_file():
        try:
            side.unlink()
            removed.append(str(side))
        except OSError as exc:
            logger.warning("undo: could not remove sidecar %s: %s", side, exc)
    store.update_triage(item_id, status="undone", error=None)
    return {"ok": True, "removed": removed, "destination": item.destination, "space": item.space}


def record_item(
    ctx: SourceContext,
    *,
    space: str,
    proposal: Proposal | None = None,
    store: InboxStore | None = None,
    status: str = "pending",
) -> TriageItem:
    """Persist the card's state before the card is posted (so a tap always resolves)."""
    store = store or InboxStore()
    destination = proposal.kind if proposal else ""
    # The evidence snapshot: a callback press has no payload of its own, so the
    # card (and its "back" and its receipt) must be rebuildable from this row
    # alone — including after a gateway restart three days later.
    snapshot = {
        "size": ctx.size,
        "mime": ctx.mime,
        "media_kind": ctx.kind,
        "media_class": ctx.media_class,
        "text": {
            "caption": ctx.caption[:TEXT_CAP],
            "ocr": ctx.ocr[:TEXT_CAP],
            "visual_description": ctx.description[:TEXT_CAP],
            "transcript": ctx.transcript[:TEXT_CAP],
        },
        "source": {
            "channel": "telegram",
            "sender": ctx.sender,
            "forwarded_from": ctx.forward_from,
        },
    }
    item = TriageItem(
        status=status,
        chat_id=ctx.chat_id,
        message_id=ctx.message_id,
        media_id=ctx.media_id,
        source_path=ctx.source_path,
        filename=ctx.filename,
        space=space,
        kind=destination,
        destination="",
        confidence=proposal.confidence if proposal else 0.0,
        method=proposal.method if proposal else "",
        reason=proposal.reason if proposal else "",
        alternatives=json.dumps([list(a) for a in proposal.alternatives]) if proposal else "[]",
        meta=json.dumps(snapshot),
    )
    store.insert_triage(item)
    return item


# ── Caption tags ─────────────────────────────────────────────
#
# The operator's instruction beats the model. `#inbox #grabnite #branding` files
# the next file into grabnite/.media/branding with no model call at all.


def resolve_tag_intent(caption: str | None) -> TagIntent:
    """What the caption's tags literally asked for: space resolved, folder raw."""
    return resolve_intent(caption)


def tag_kind(tags: tuple[str, ...], available: list[str] | set[str]) -> KindMatch:
    """The folder a folder-tag names inside this space (or a disagreement)."""
    return match_kind(tags, available)


def caption_tags(caption: str | None) -> tuple[str, ...]:
    return read_tags(caption)


# ── Small shared helpers ─────────────────────────────────────


def space_destinations(space_root: str | Path, *, space: str = "") -> list[Destination]:
    return list_destinations(space_root, space=space)


def space_knobs(space_root: str | Path) -> dict[str, Any]:
    return triage_settings(space_root)


def sha256_file(path: str | Path) -> str:
    return _sha256_file(path)


def _sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    from navig.core.yaml_io import atomic_write_text  # noqa: PLC0415

    atomic_write_text(path, text)


def proposal_for_kind(kind: str, destinations: list[Destination], *, method: str = "manual") -> Proposal:
    """A proposal a human built by tapping (one of the card's buttons)."""
    dest = get_destination(destinations, kind)
    if dest is None and kind != KEEP:
        raise TriageError(f"unknown destination {kind!r}")
    label = dest.relpath if dest else "Telegram"
    return Proposal(kind=kind, confidence=1.0, method=method, reason=f"chosen on the card ({label})")


# ── Report helpers (CLI + card share one truth) ─────────────


def describe_proposal(proposal: Proposal, destinations: list[Destination]) -> str:
    dest = get_destination(destinations, proposal.kind)
    where = dest.relpath if dest else "leave in Telegram"
    return f"{where} · {proposal.confidence:.0%} · {proposal.reason}"


def item_summary(item: TriageItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "status": item.status,
        "file": item.filename,
        "space": item.space,
        "kind": item.kind,
        "destination": item.destination,
        "confidence": round(item.confidence, 4),
        "method": item.method,
        "result_path": item.result_path,
        "chat_id": item.chat_id,
        "message_id": item.message_id,
        "created_at": item.created_at,
    }
