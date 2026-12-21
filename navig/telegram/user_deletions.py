"""Deletion watching on the owner's own account (MTProto).

The business catcher hears about deletions because Telegram *pushes*
``deleted_business_messages`` to the connected bot. An ordinary account gets no
such promise: a client is told about the deletions it happened to be online for,
sometimes without even the chat (``UpdateDeleteMessages`` carries ids, not a peer),
and Telethon's own documentation warns the event "isn't 100% reliable".

So the durable record here is the catalog, and detection is a **diff**: every live
row of a chat is asked about the server (``messages.getMessages``) and an id that
comes back ``None`` no longer exists. The live event is only a fast path — it marks
what it can attribute, and the next sweep is what makes the record complete. That
inversion is deliberate: pts bookkeeping and gap recovery are a client-correctness
problem with no upside here, while "ask again later" is one request per hundred ids.

Nothing here writes to Telegram except one alert, and only in ``instant`` /
``digest`` mode. The alert is delivered by the navig BOT to the owner's DM by default
(``target`` unset): this account sees the deletions, but a message it sends to its own
Saved Messages never notifies anyone. ``target me`` keeps the old Saved Messages
delivery, and a chat id posts there as this account. When the bot cannot deliver (no
token, Telegram refused), the alert falls back to Saved Messages rather than being
lost. The record itself is a local database update.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

from .deletions import (
    DAY_SEC,
    REASON_EXPIRED,
    REASON_WIPED,
    WIPE_MIN_IDS,
    WIPE_MIN_IDS_WHEN_EMPTIED,
    looks_expired,
)

logger = logging.getLogger(__name__)


def _t(key: str, **fields: Any) -> str:
    """One localized string, or "" when the key is absent so a caller can fall back.

    The alert reaches the operator in THEIR language, and this account runs in
    Russian: ``test_no_english_message_reaches_the_operator`` exists because three
    card modules shipped English literals on a localized install."""
    try:
        from navig.core import i18n

        text = i18n.t(key, **fields)
    except Exception:  # noqa: BLE001 — an alert must never fail on a locale read
        return ""
    return "" if text == key else text

# ── Config keys (own namespace: the business watch is a different feature) ────
CFG_RECORD = "telegram.user.deletions.record"            # bool, default on
CFG_MODE = "telegram.user.deletions.mode"                # instant|digest|record|off
CFG_DAYS = "telegram.user.deletions.days"                # int window, default 14
CFG_PER_CHAT = "telegram.user.deletions.per_chat"        # int ids asked per chat
CFG_TARGET = "telegram.user.deletions.target"            # unset=bot DM · "me" · chat id
CFG_QUIET_EXPIRED = "telegram.user.deletions.quiet_expired"  # bool, default on
CFG_QUIET_WIPES = "telegram.user.deletions.quiet_wipes"      # bool, default on

#: ``record`` keeps the trace and says nothing; ``instant`` sends per live event;
#: ``digest`` sends one summary per sweep; ``off`` detects nothing at all.
MODES = ("instant", "digest", "record", "off")
DEFAULT_MODE = "digest"

DEFAULT_DAYS = 14
MIN_DAYS, MAX_DAYS = 1, 365
DEFAULT_PER_CHAT = 300
MIN_PER_CHAT, MAX_PER_CHAT = 10, 5000

DEFAULT_INTERVAL_SEC = 300
MIN_INTERVAL_SEC, MAX_INTERVAL_SEC = 15, 3600
DEFAULT_LIMIT_CHATS = 300
MAX_LIMIT_CHATS = 1000

#: ids per ``getMessages`` request. Telethon/channels tolerate ~100 comfortably.
ID_CHUNK = 100

#: ``target`` value for your own Saved Messages (unset means the bot's DM).
TARGET_SAVED = "me"
#: Words ``navig telegram deletions target`` accepts for each destination.
TARGET_SAVED_WORDS = ("me", "saved", "self")
TARGET_BOT_WORDS = ("bot", "dm", "default", "clear", "none", "off")

#: How many deleted messages an alert quotes per chat, and how much of each.
PREVIEW_PER_CHAT = 5
PREVIEW_CHARS = 280


# ── Policy ───────────────────────────────────────────────────────────────────


def _cfg():
    from navig.core import Config

    return Config()


def record_enabled() -> bool:
    from navig.core.coerce import coerce_bool

    try:
        return coerce_bool(_cfg().get(CFG_RECORD, True), default=True)
    except Exception:  # noqa: BLE001
        return True


def set_record_enabled(value: bool) -> None:
    cfg = _cfg()
    cfg.set(CFG_RECORD, bool(value), scope="global")
    cfg.save(scope="global")


def mode() -> str:
    from navig.core.coerce import coerce_bool

    try:
        raw = _cfg().get(CFG_MODE, None)
        if raw:
            v = str(raw).strip().lower()
            if v in MODES:
                return v
            logger.warning("unknown %s=%r — falling back to %r", CFG_MODE, raw, DEFAULT_MODE)
        if not coerce_bool(_cfg().get(CFG_RECORD, True), default=True):
            return "off"
        return DEFAULT_MODE
    except Exception:  # noqa: BLE001
        return DEFAULT_MODE


def set_mode(value: str) -> None:
    v = str(value).strip().lower()
    if v not in MODES:
        raise ValueError(f"mode must be one of {' | '.join(MODES)}")
    cfg = _cfg()
    cfg.set(CFG_MODE, v, scope="global")
    # Keep `record` in step, the way the business watch keeps its legacy boolean:
    # two switches that can contradict each other are how an operator ends up with
    # "off" that still writes rows (or "record" that pings).
    cfg.set(CFG_RECORD, v != "off", scope="global")
    cfg.save(scope="global")


def days() -> int:
    from navig.core.coerce import coerce_int

    try:
        raw = coerce_int(_cfg().get(CFG_DAYS, DEFAULT_DAYS), default=DEFAULT_DAYS)
    except Exception:  # noqa: BLE001
        return DEFAULT_DAYS
    return max(MIN_DAYS, min(MAX_DAYS, raw))


def set_days(value: int) -> None:
    v = int(value)
    if not (MIN_DAYS <= v <= MAX_DAYS):
        raise ValueError(f"days must be between {MIN_DAYS} and {MAX_DAYS}")
    cfg = _cfg()
    cfg.set(CFG_DAYS, v, scope="global")
    cfg.save(scope="global")


def per_chat() -> int:
    from navig.core.coerce import coerce_int

    try:
        raw = coerce_int(_cfg().get(CFG_PER_CHAT, DEFAULT_PER_CHAT), default=DEFAULT_PER_CHAT)
    except Exception:  # noqa: BLE001
        return DEFAULT_PER_CHAT
    return max(MIN_PER_CHAT, min(MAX_PER_CHAT, raw))


def set_per_chat(value: int) -> None:
    v = int(value)
    if not (MIN_PER_CHAT <= v <= MAX_PER_CHAT):
        raise ValueError(f"per-chat must be between {MIN_PER_CHAT} and {MAX_PER_CHAT}")
    cfg = _cfg()
    cfg.set(CFG_PER_CHAT, v, scope="global")
    cfg.save(scope="global")


def target_chat() -> str | None:
    """Where alerts go: ``None`` = the bot's DM, ``"me"`` = Saved Messages, else a chat."""
    try:
        raw = _cfg().get(CFG_TARGET, None)
    except Exception:  # noqa: BLE001
        return None
    v = str(raw).strip() if raw is not None else ""
    return v or None


def set_target_chat(chat_id: str | int | None) -> None:
    """Store a destination: ``None`` or a bot word resets to the bot DM, a ``me`` word
    picks Saved Messages, anything else is a chat id or @name."""
    raw = str(chat_id).strip() if chat_id not in (None, "") else ""
    if raw.lower() in TARGET_BOT_WORDS:
        raw = ""
    elif raw.lower() in TARGET_SAVED_WORDS:
        raw = TARGET_SAVED
    cfg = _cfg()
    cfg.set(CFG_TARGET, raw, scope="global")
    cfg.save(scope="global")


def target_label(target: str | None = None) -> str:
    """Human name of the current destination, for the CLI."""
    t = target_chat() if target is None else (target or None)
    if t is None:
        return "navig bot (your DM)"
    if t == TARGET_SAVED:
        return "Saved Messages (me)"
    return t


def quiet_reasons() -> set[str]:
    """Reasons that are recorded but not announced (a timer, a chat clear)."""
    from navig.core.coerce import coerce_bool

    out: set[str] = set()
    try:
        cfg = _cfg()
        if coerce_bool(cfg.get(CFG_QUIET_EXPIRED, True), default=True):
            out.add(REASON_EXPIRED)
        if coerce_bool(cfg.get(CFG_QUIET_WIPES, True), default=True):
            out.add(REASON_WIPED)
    except Exception:  # noqa: BLE001
        return out
    return out


def set_quiet(reason: str, quiet: bool) -> None:
    key = {REASON_EXPIRED: CFG_QUIET_EXPIRED, REASON_WIPED: CFG_QUIET_WIPES}.get(reason)
    if key is None:
        raise ValueError(f"reason must be one of {REASON_EXPIRED} | {REASON_WIPED}")
    cfg = _cfg()
    cfg.set(key, bool(quiet), scope="global")
    cfg.save(scope="global")


def status() -> dict[str, Any]:
    """Everything a status surface needs, in one read."""
    quiet = quiet_reasons()
    return {
        "record": record_enabled(),
        "mode": mode(),
        "days": days(),
        "per_chat": per_chat(),
        "target": target_chat(),
        "quiet_expired": REASON_EXPIRED in quiet,
        "quiet_wipes": REASON_WIPED in quiet,
    }


# ── Small helpers ────────────────────────────────────────────────────────────


def _window_days() -> int:
    """The configured look-back, reachable where a ``days`` parameter shadows it."""
    return days()


def _per_chat_limit() -> int:
    """The configured per-chat bound; same shadowing reason as ``_window_days``."""
    return per_chat()


def _chunks(items: list[Any], size: int = ID_CHUNK):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def sent_epoch(value: Any) -> float | None:
    """Telegram's ``date`` as epoch seconds.

    The catalog holds two spellings: the bot API's integer seconds and, for
    history-sync rows, ``str(datetime)`` ("2026-11-06 21:30:00+00:00"). Expiry
    detection needs a number; an unparseable date means "unknown", which is treated
    as an ordinary deletion rather than silently as a timer.
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _peer_candidates(peer_id: Any) -> list[int]:
    """A catalog chat id and the marked ids Telethon may answer to.

    MTProto rows written by ``history sync`` keep the raw entity id (a channel is
    positive), while a live event carries the marked id (``-100…``). Both must
    resolve to the same chat, and both spellings already exist in real catalogs."""
    try:
        pid = int(peer_id)
    except (TypeError, ValueError):
        return []
    out = [pid]
    abs_id = abs(pid)
    for candidate in (abs_id, -abs_id):
        if candidate not in out:
            out.append(candidate)
    if abs_id >= 10 ** 12 and (abs_id - 10 ** 12) not in out:
        out.append(abs_id - 10 ** 12)  # -100XXXXXXXXXX → XXXXXXXXXX
    return out


def _catalog_chat_id(store, peer_id: Any) -> int | None:
    for candidate in _peer_candidates(peer_id):
        try:
            if store.get_room(candidate):
                return int(candidate)
        except Exception:  # noqa: BLE001
            continue
    return None


async def resolve_entity(client, store, chat_id: Any):
    """The Telethon entity for a catalog chat id, or ``None`` when it is gone."""
    try:
        room = store.get_room(int(chat_id)) or {}
    except Exception:  # noqa: BLE001
        room = {}
    candidates = _peer_candidates(chat_id)
    kind = str(room.get("type") or "")
    raw = abs(int(chat_id))
    if kind in ("channel", "supergroup") and int(f"-100{raw}") not in candidates:
        candidates.append(int(f"-100{raw}"))
    for candidate in candidates:
        try:
            return await client.get_entity(candidate)
        except Exception as exc:  # noqa: BLE001 — try the next spelling
            logger.debug("deletions: cannot resolve %s: %s", candidate, exc)
    return None


# ── The sweep ────────────────────────────────────────────────────────────────


async def sweep_chat(
    client,
    store,
    chat_id: int,
    *,
    days: int | None = None,
    per_chat: int | None = None,
    dry_run: bool = False,
    now: float | None = None,
    entity=None,
) -> dict[str, Any]:
    """Ask the server about every live row of one chat; record what is gone.

    Read-only against Telegram: ``getMessages`` is the only call, so a sweep can
    never delete, read-mark or otherwise touch a chat.

    Two things are deliberately NOT treated as evidence of a deletion:

    * a peer this account cannot resolve (an uncached access hash, a business
      chat it never opened) — the chat is skipped and reported ``unresolved``.
      Reading "cannot resolve" as "gone" marked every new message of a business
      chat deleted at the next sweep, 1,779 live rows on one catalog;
    * rows of kind ``business`` — the business connection reports those
      deletions itself (``deleted_business_messages``), so asking this account
      about them would only duplicate or contradict that record."""
    ts = time.time() if now is None else float(now)
    window = days if days is not None else _window_days()
    limit = per_chat if per_chat is not None else _per_chat_limit()
    cutoff = ts - window * DAY_SEC

    refs = store.live_refs(int(chat_id), limit=limit)
    kept = []
    for row in refs:
        sent = sent_epoch(row.get("date"))
        # An unparseable date is kept: the window is a cost bound, not a claim
        # that the message is recent, and skipping it would silently stop watching
        # exactly the rows whose age cannot be told.
        if sent is not None and sent < cutoff:
            continue
        if str(row.get("kind") or "") == "business":
            continue
        kept.append(row)

    room = store.get_room(int(chat_id)) or {}
    title = room.get("title") or str(chat_id)
    report: dict[str, Any] = {
        "chat_id": int(chat_id), "title": title, "kind": room.get("type"),
        "checked": len(kept), "deleted": 0, "expired": 0, "wiped": 0,
        "chat_gone": False, "unresolved": False, "ids": [], "dry_run": dry_run,
    }
    if not kept:
        return report

    ent = entity if entity is not None else await resolve_entity(client, store, chat_id)
    if ent is None:
        # Not resolvable from this account is not proof of anything: record
        # nothing rather than mark live messages deleted. ``chat_gone`` stays in
        # the report (False) for readers of the old shape.
        report["unresolved"] = True
        return report
    missing: list[int] = []
    for chunk in _chunks([int(r["message_id"]) for r in kept]):
        found = await client.get_messages(ent, ids=chunk)
        for mid, msg in zip(chunk, found):
            if msg is None:
                missing.append(int(mid))
    if not missing:
        return report

    by_id = {int(r["message_id"]): r for r in kept}
    wipe = len(missing) >= WIPE_MIN_IDS
    if not wipe and len(missing) == len(kept) and len(kept) >= WIPE_MIN_IDS_WHEN_EMPTIED:
        wipe = True  # everything live in this chat vanished in one pass
    reasons: dict[int, str | None] = {}
    for mid in missing:
        sent = sent_epoch(by_id.get(mid, {}).get("date"))
        if sent is not None and looks_expired(sent, ts):
            reasons[mid] = REASON_EXPIRED   # a timer, not a person
        elif wipe:
            reasons[mid] = REASON_WIPED
        else:
            reasons[mid] = None             # an ordinary deletion: the loud case
    if not dry_run:
        for mid, reason in reasons.items():
            store.mark_message_deleted(int(chat_id), mid, reason=reason)

    report.update({
        "deleted": len(reasons),
        "ids": sorted(reasons),
        "reasons": dict(reasons),
        "expired": sum(1 for r in reasons.values() if r == REASON_EXPIRED),
        "wiped": sum(1 for r in reasons.values() if r == REASON_WIPED),
    })
    return report


async def _targets(client, store, *, chats, limit_chats: int) -> list[tuple[int, Any]]:
    if chats:
        out: list[tuple[int, Any]] = []
        for spec in chats:
            ent = None
            try:
                ent = await resolve_entity(client, store, spec)
            except Exception:  # noqa: BLE001
                ent = None
            try:
                cid = int(getattr(ent, "id", spec) if ent is not None else spec)
            except (TypeError, ValueError):
                continue
            out.append((cid, ent))
        return out
    rooms = store.list_rooms() or []
    return [(int(r["chat_id"]), None) for r in rooms[: max(1, int(limit_chats))]]


async def sweep(
    client,
    store,
    *,
    chats: list[Any] | None = None,
    days: int | None = None,
    per_chat: int | None = None,
    dry_run: bool = False,
    now: float | None = None,
    limit_chats: int = DEFAULT_LIMIT_CHATS,
    announce: bool = True,
    progress=None,
) -> dict[str, Any]:
    """Reconcile the catalog against the server, then optionally say what went.

    One failing chat does not abort the run (a banned channel, a peer whose access
    hash is stale): it is reported as an error row and the sweep continues. A
    ``FLOOD_WAIT`` does stop it — continuing would deepen the wait."""
    from telethon.errors import FloodWaitError

    targets = await _targets(client, store, chats=chats, limit_chats=limit_chats)
    rows: list[dict[str, Any]] = []
    flood_wait: int | None = None
    for chat_id, ent in targets:
        try:
            rep = await sweep_chat(
                client, store, chat_id, days=days, per_chat=per_chat,
                dry_run=dry_run, now=now, entity=ent,
            )
        except FloodWaitError as exc:
            flood_wait = int(getattr(exc, "seconds", 0) or 0)
            rows.append({"chat_id": chat_id, "title": str(chat_id), "checked": 0,
                         "deleted": 0, "error": f"FLOOD_WAIT {flood_wait}s"})
            break
        except Exception as exc:  # noqa: BLE001 — one chat must not abort the sweep
            rows.append({"chat_id": chat_id, "title": str(chat_id), "checked": 0,
                         "deleted": 0, "error": f"{type(exc).__name__}: {exc}"})
            continue
        rows.append(rep)
        if progress:
            progress(rep)

    deleted = sum(int(r.get("deleted") or 0) for r in rows)
    result: dict[str, Any] = {
        "chats": len(rows),
        "checked": sum(int(r.get("checked") or 0) for r in rows),
        "deleted": deleted,
        "expired": sum(int(r.get("expired") or 0) for r in rows),
        "wiped": sum(int(r.get("wiped") or 0) for r in rows),
        "unresolved": sum(1 for r in rows if r.get("unresolved")),
        "rows": [r for r in rows if r.get("deleted") or r.get("error")],
        "errors": [r for r in rows if r.get("error")],
        "flood_wait": flood_wait,
        "dry_run": dry_run,
    }
    if announce and deleted and not dry_run:
        result["notify"] = await notify(client, result, store)
    return result


# ── Telling the owner ────────────────────────────────────────────────────────


def _loud_ids(row: dict[str, Any], quiet: set[str]) -> list[int]:
    """The ids of a sweep row that are not hushed — the ones worth quoting."""
    reasons = row.get("reasons") or {}
    return [int(mid) for mid in row.get("ids") or []
            if reasons.get(int(mid)) is None or reasons.get(int(mid)) not in quiet]


def announceable(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows worth interrupting for, with their loud count.

    A chat whose deletions are all timers (or one cleared history) is recorded and
    dropped here — that is what the quiet switches mean. If every row is quiet the
    alert is not sent at all, rather than sent empty."""
    quiet = quiet_reasons()
    out: list[dict[str, Any]] = []
    for row in report.get("rows") or []:
        deleted = int(row.get("deleted") or 0)
        if not deleted:
            continue
        hushed = 0
        if REASON_EXPIRED in quiet:
            hushed += int(row.get("expired") or 0)
        if REASON_WIPED in quiet:
            hushed += int(row.get("wiped") or 0)
        loud = deleted - hushed
        if loud <= 0:
            continue
        out.append({**row, "loud": loud, "loud_ids": _loud_ids(row, quiet)})
    return out


def _preview_line(row: dict[str, Any]) -> str:
    """One quoted deleted message: ``  > Ada: what was said``."""
    text = " ".join(str(row.get("text") or "").split())
    if not text:
        kind = str(row.get("kind") or "").strip()
        text = f"[{kind}]" if kind and kind != "text" else ""
    if not text:
        return ""
    if len(text) > PREVIEW_CHARS:
        text = text[: PREVIEW_CHARS - 1].rstrip() + "…"
    who = str(row.get("sender_name") or "").strip()
    return f"  › {who}: {text}" if who else f"  › {text}"


def deleted_previews(store, chat_id: int, ids: list[int]) -> list[str]:
    """Quote what the deleted messages said, from the catalog (oldest first).

    The catalog is the only place the words still exist once Telegram has dropped
    them, and quoting them is the point of the alert. A row with neither text nor a
    media kind is skipped; at most :data:`PREVIEW_PER_CHAT` (the newest) are quoted."""
    if store is None:
        return []
    out: list[str] = []
    for mid in sorted(int(i) for i in ids)[-PREVIEW_PER_CHAT:]:
        try:
            row = store.get_message_by_ref(int(chat_id), mid)
        except Exception:  # noqa: BLE001 — a preview must never break the alert
            row = None
        line = _preview_line(row or {})
        if line:
            out.append(line)
    return out


#: Buttons on an own-account deletion alert (owned by the `messaging` extension,
#: which owns `/deleted`). Delete removes THIS card; the off switch is every
#: future card, so it sits on its own row where it is not tapped by accident.
CB_PREFIX = "tgdel:"
#: Rows "Full list" reads; the rendered message keeps what fits one Telegram message.
LIST_LIMIT = 40


def next_hint() -> str:
    """The plain-text pointer to the full list, for a card that carries no buttons."""
    return _t("deletions.own.next") or "Full list: navig telegram deletions deleted"


def alert_keyboard() -> dict[str, Any]:
    full = _t("deletions.own.button.list") or "Full list"
    delete = _t("deletions.button.delete") or "Delete"
    quiet = _t("deletions.button.quiet") or "Stop these alerts"
    return {
        "inline_keyboard": [
            [
                {"text": f"📋 {full}", "callback_data": f"{CB_PREFIX}list"},
                {"text": f"🗑 {delete}", "callback_data": f"{CB_PREFIX}del"},
            ],
            [{"text": f"🔕 {quiet}", "callback_data": f"{CB_PREFIX}off"}],
        ]
    }


def list_text(rows: list[dict[str, Any]]) -> str:
    """The recent deletions as one Telegram message — what `/deleted` would show."""
    if not rows:
        return "🗑 " + (_t("deletions.own.list.empty") or "Nothing recorded yet")
    lines = ["🗑 " + (_t("deletions.own.list.head", n=len(rows)) or f"Recently deleted: {len(rows)}")]
    tags = {"expired": "⏱", "wiped": "🧹"}
    for row in rows:
        text = " ".join(str(row.get("text") or "").split())
        if not text:
            kind = str((row.get("media") or {}).get("kind") or "").strip()
            text = f"[{kind}]" if kind else "—"
        if len(text) > PREVIEW_CHARS // 2:
            text = text[: PREVIEW_CHARS // 2 - 1].rstrip() + "…"
        when = _when(row.get("deleted_at"))
        where = str(row.get("room_title") or row.get("chat_id") or "")
        who = str(row.get("sender_name") or "").strip()
        tag = tags.get(str(row.get("deleted_reason") or ""), "")
        head = " · ".join(p for p in (when, where) if p)
        lines.append(f"• {head}" + (f" {tag}" if tag else ""))
        lines.append(f"  › {who}: {text}" if who else f"  › {text}")
    return "\n".join(lines)


# ── Rich (HTML) rendering for the bot route ─────────────────────────────────

#: Telegram's hard cap is 4096 characters; the budget leaves room for the footer.
HTML_BUDGET = 3800
#: Quoted messages per chat in the list before "… and N more".
LIST_PER_CHAT = 6


def _esc(value: Any) -> str:
    from html import escape  # noqa: PLC0415

    return escape(str(value), quote=False)


def _local(stamp: Any) -> datetime | None:
    """An ISO ``deleted_at`` (UTC) as a local, aware datetime, or None."""
    raw = str(stamp or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone()


def _when(stamp: Any, now: datetime | None = None) -> str:
    """``today 20:00`` / ``yesterday 20:52`` / ``10.12 15:30``, in local time.

    The catalog stores UTC; showing it raw put every deletion an hour off for an
    operator in CET."""
    dt = _local(stamp)
    if dt is None:
        return ""
    now = (now or datetime.now().astimezone()).astimezone(dt.tzinfo)
    hm = dt.strftime("%H:%M")
    days = (now.date() - dt.date()).days
    if days == 0:
        return f"{_t('deletions.own.today') or 'today'} {hm}"
    if days == 1:
        return f"{_t('deletions.own.yesterday') or 'yesterday'} {hm}"
    return dt.strftime("%d.%m %H:%M")


def _chat_label(row: dict[str, Any], owner: str | None) -> str:
    """The chat's name, never blank or a bare dash: Saved Messages, the title, or the id."""
    chat_id = row.get("chat_id")
    if owner and str(chat_id) == str(owner) and str(row.get("room_type") or "") == "private":
        return _t("deletions.own.saved") or "Saved Messages"
    title = " ".join(str(row.get("room_title") or "").split())
    if title.strip("-–—·. "):
        return title
    unnamed = _t("deletions.own.noname") or "Unnamed chat"
    return f"{unnamed} {chat_id}" if chat_id is not None else unnamed


def _body(row: dict[str, Any], limit: int = PREVIEW_CHARS) -> str:
    """The words of one message, or its media kind in brackets, or a dash."""
    text = " ".join(str(row.get("text") or "").split())
    if not text:
        kind = str((row.get("media") or {}).get("kind") or row.get("media_kind") or "").strip()
        if not kind:
            own_kind = str(row.get("kind") or "").strip()
            kind = own_kind if own_kind not in ("text", "business") else ""
        text = f"[{kind}]" if kind else "—"
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _who(row: dict[str, Any], owner: str | None) -> str:
    if owner and str(row.get("sender_id") or "") == str(owner):
        return _t("deletions.own.you") or "You"
    return " ".join(str(row.get("sender_name") or "").split())


def _quote(lines: list[str]) -> str:
    """A blockquote; past three lines it folds (Telegram's expandable quote)."""
    tag = "blockquote expandable" if len(lines) > 3 else "blockquote"
    return f"<{tag}>" + "\n".join(lines) + "</blockquote>"


def _quoted_line(row: dict[str, Any], owner: str | None, limit: int) -> str:
    who = _who(row, owner)
    body = _esc(_body(row, limit))
    return f"<b>{_esc(who)}:</b> {body}" if who else body


def list_html(rows: list[dict[str, Any]], *, owner: str | None = None,
              now: datetime | None = None) -> str:
    """The recent deletions as Telegram HTML, grouped by chat.

    Chats come newest-deletion first; inside a chat the messages read in order.
    Messages that expired on a timer (almost always bot ads) are not anybody deleting
    anything, so they collapse into one footer line instead of crowding out the
    deletions that matter. Always under :data:`HTML_BUDGET` plus the footer."""
    if not rows:
        return "🗑 " + _esc(_t("deletions.own.list.empty") or "Nothing recorded yet")
    real = [r for r in rows if str(r.get("deleted_reason") or "") != REASON_EXPIRED]
    expired = [r for r in rows if str(r.get("deleted_reason") or "") == REASON_EXPIRED]

    groups: dict[Any, list[dict[str, Any]]] = {}
    for row in real:  # rows arrive newest first, so insertion order = newest chat first
        groups.setdefault(row.get("chat_id"), []).append(row)

    head = _t("deletions.own.list.title") or "Recently deleted"
    summary = _t("deletions.own.list.summary", n=len(real), chats=len(groups)) or (
        f"{len(real)} messages · {len(groups)} chats")
    out = [f"🗑 <b>{_esc(head)}</b>", f"<i>{_esc(summary)}</i>"]
    used = sum(len(x) + 1 for x in out)
    for shown, chat_rows in enumerate(groups.values()):
        first = chat_rows[0]
        icon = " 🧹" if str(first.get("deleted_reason") or "") == REASON_WIPED else ""
        block_head = (f"\n<b>{_esc(_chat_label(first, owner))}</b>{icon}"
                      f" · <i>{_esc(_when(first.get('deleted_at'), now))}</i>")
        if len(chat_rows) > 1:
            block_head += f" · {len(chat_rows)}"
        quoted = [_quoted_line(r, owner, PREVIEW_CHARS // 2)
                  for r in reversed(chat_rows[:LIST_PER_CHAT])]
        if len(chat_rows) > LIST_PER_CHAT:
            more = len(chat_rows) - LIST_PER_CHAT
            quoted.append("<i>" + _esc(_t("deletions.own.more", n=more)
                                       or f"… and {more} more") + "</i>")
        block = block_head + "\n" + _quote(quoted)
        if used + len(block) > HTML_BUDGET:
            left = len(groups) - shown
            out.append("\n<i>" + _esc(_t("deletions.own.more", n=left)
                                      or f"… and {left} more") + "</i>")
            break
        out.append(block)
        used += len(block) + 1

    if expired:
        names: list[str] = []
        for row in expired:
            name = _chat_label(row, owner)
            if name not in names:
                names.append(name)
        label = _t("deletions.own.list.expired", n=len(expired)) or (
            f"{len(expired)} expired on a timer")
        tail = ", ".join(names[:3]) + ("…" if len(names) > 3 else "")
        out.append(f"\n⏱ <i>{_esc(label)} — {_esc(tail)}</i>")
    return "\n".join(out)


def alert_html(rows: list[dict[str, Any]], store=None, *, owner: str | None = None) -> str:
    """The deletion alert as Telegram HTML: a bold line per chat, the words quoted.

    Returns "" when it would not fit one message — the caller then sends the plain
    alert, which is truncated safely (cutting HTML mid-tag makes Telegram refuse it)."""
    total = sum(int(r.get("loud") or 0) for r in rows)
    chats = len(rows)
    head = _t("deletions.own.head", n=total, chats=chats) or f"Deleted: {total} · chats: {chats}"
    out = [f"🗑 <b>{_esc(head)}</b>"]
    for row in rows[:10]:
        notes = []
        if row.get("expired"):
            notes.append(_t("deletions.own.expired", n=row["expired"]) or f"{row['expired']} expired")
        if row.get("wiped"):
            notes.append(_t("deletions.own.cleared", n=row["wiped"]) or f"{row['wiped']} cleared")
        suffix = f" <i>({_esc(', '.join(notes))})</i>" if notes else ""
        label = _chat_label({"chat_id": row.get("chat_id"), "room_title": row.get("title"),
                             "room_type": row.get("type") or ""}, owner)
        out.append(f"\n<b>{_esc(label)}</b> · {int(row.get('loud') or 0)}{suffix}")
        quoted = []
        if store is not None and row.get("chat_id") is not None:
            for mid in sorted(int(i) for i in (row.get("loud_ids") or []))[-PREVIEW_PER_CHAT:]:
                try:
                    msg = store.get_message_by_ref(int(row["chat_id"]), mid)
                except Exception:  # noqa: BLE001 — a preview must never break the alert
                    msg = None
                if msg:
                    quoted.append(_quoted_line(msg, owner, PREVIEW_CHARS))
        if quoted:
            out.append(_quote(quoted))
    if chats > 10:
        out.append("<i>" + _esc(_t("deletions.own.more", n=chats - 10)
                                or f"… and {chats - 10} more") + "</i>")
    text = "\n".join(out)
    return text if len(text) <= 4000 else ""


async def handle_callback(channel: Any, cb_data: str, chat_id: Any, message_id: Any,
                          user_id: Any) -> str:
    """Route a ``tgdel:`` tap on an own-account deletion alert. Returns the toast."""
    payload = cb_data[len(CB_PREFIX):] if cb_data.startswith(CB_PREFIX) else cb_data

    if payload == "del":
        # The card only — the record stays (`/deleted`, `navig telegram deletions deleted`).
        try:
            ok = await channel._api_call(
                "deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except Exception:  # noqa: BLE001
            ok = None
        if ok:
            return _t("deletions.toast.deleted") or "Deleted"
        return _t("deletions.toast.delete_failed") or (
            "Couldn't delete — try again (cards older than 48 h can't be removed)")

    if payload == "off":
        # "record", not "off": alerts stop, but deletions are still recorded, so the
        # list (and switching back on) loses nothing.
        try:
            set_mode("record")
        except ValueError:
            return _t("tg.del.mode_failed") or "⚠️ Could not change the mode"
        note = _t("deletions.own.off_note") or (
            "Deletion alerts off. Deletions are still recorded — /deleted lists them; "
            "switch alerts back on with `navig telegram deletions mode digest`.")
        try:
            await channel._api_call("sendMessage", {"chat_id": chat_id, "text": f"🔕 {note}"})
        except Exception:  # noqa: BLE001 — the switch already happened; the toast says so
            logger.debug("deletion off-note not sent", exc_info=True)
        return _t("deletions.toast.off") or "Deletion alerts off"

    if payload == "list":
        try:
            from navig.telegram import accounts  # noqa: PLC0415

            store = accounts.catalog(accounts.resolve("default"))
            rows = deleted_rows(store, limit=LIST_LIMIT)
        except Exception:  # noqa: BLE001
            logger.warning("deletion list read failed", exc_info=True)
            return _t("tg.del.read_failed") or "⚠️ Could not read the deletions"
        sent = await send_list(channel, chat_id, rows)
        return (_t("deletions.own.list.toast", n=len(rows)) or f"Showed {len(rows)}") if sent \
            else _t("tg.del.list_send_failed") or "⚠️ Could not send the list"

    return ""   # unknown sub-action: the caller answers with a generic toast


async def send_list(channel, chat_id, rows: list[dict[str, Any]]) -> bool:
    """Send the deletion list to *chat_id*: the formatted card, else the plain list.

    One path for the alert's "Full list" button and the ``/deleted`` command, so the
    two can never drift apart. True when Telegram accepted either message."""
    from navig.messaging.notify_operator import truncate_for_telegram  # noqa: PLC0415

    sent = None
    try:
        sent = await channel._api_call("sendMessage", {
            "chat_id": chat_id, "text": list_html(rows, owner=_owner_chat()),
            "parse_mode": "HTML", "disable_web_page_preview": True})
    except Exception:  # noqa: BLE001 — the plain list below still answers
        logger.debug("rich deletion list refused; sending plain", exc_info=True)
    if not sent:
        try:
            sent = await channel._api_call(
                "sendMessage", {"chat_id": chat_id, "text": truncate_for_telegram(list_text(rows))})
        except Exception:  # noqa: BLE001
            sent = None
    return bool(sent)


def alert_text(rows: list[dict[str, Any]], store=None, *, hint: bool = True) -> str:
    total = sum(int(r.get("loud") or 0) for r in rows)
    chats = len(rows)
    head = _t("deletions.own.head", n=total, chats=chats) or (
        f"Deleted: {total} · chats: {chats}")
    lines = [f"🗑 {head}"]
    for row in rows[:10]:
        notes = []
        if row.get("expired"):
            notes.append(_t("deletions.own.expired", n=row["expired"]) or f"{row['expired']} expired")
        if row.get("wiped"):
            notes.append(_t("deletions.own.cleared", n=row["wiped"]) or f"{row['wiped']} cleared")
        suffix = f" ({', '.join(notes)})" if notes else ""
        lines.append(f"• {row.get('title') or row.get('chat_id')} — {int(row.get('loud') or 0)}{suffix}")
        if store is not None and row.get("chat_id") is not None:
            lines.extend(deleted_previews(store, int(row["chat_id"]), list(row.get("loud_ids") or [])))
    if chats > 10:
        lines.append(_t("deletions.own.more", n=chats - 10) or f"… and {chats - 10} more")
    if hint:
        lines.append(next_hint())
    return "\n".join(lines)


def _bot_channel():
    """The bot, spoken to directly (the CLI is not the gateway process), or None."""
    from .deletions import DirectBotChannel  # noqa: PLC0415

    return DirectBotChannel.resolve()


def _owner_chat() -> str | None:
    try:
        from navig.messaging.notify_operator import resolve_operator_chat_id  # noqa: PLC0415

        return resolve_operator_chat_id()
    except Exception:  # noqa: BLE001
        return None


async def deliver(client, text: str, *, keyboard: dict[str, Any] | None = None,
                  html: str = "") -> dict[str, Any]:
    """Send one alert where ``target`` says; returns ``{"sent", "via", ...}``.

    Default (unset): the bot's DM, so the owner is actually notified. Saved Messages
    is the fallback when the bot has no token or Telegram refuses — losing the alert
    would be worse than putting it somewhere quiet. Raises only what the account's
    own send raises; the callers catch it.

    ``keyboard`` rides only on the bot route: a message the ACCOUNT sends cannot carry
    bot buttons, so those routes get the plain-text pointer to the full list instead.
    ``html`` (Telegram HTML) is tried first on the bot route; a refusal falls back to
    the plain text, so formatting can never cost the alert."""
    plain = f"{text}\n{next_hint()}" if keyboard else text
    target = target_chat()
    if target is not None:
        await client.send_message(target, plain)
        return {"sent": True, "via": "saved" if target == TARGET_SAVED else "account"}
    channel = _bot_channel()
    owner = _owner_chat()
    if channel is not None and owner:
        from navig.messaging.notify_operator import truncate_for_telegram  # noqa: PLC0415
        from navig.telegram import chat_tidy  # noqa: PLC0415

        payload: dict[str, Any] = {"chat_id": owner, "text": truncate_for_telegram(text)}
        if keyboard:
            payload["reply_markup"] = keyboard
        result = None
        if html:
            try:
                with chat_tidy.routine("deletion"):
                    result = await channel._api_call("sendMessage", {
                        **payload, "text": html, "parse_mode": "HTML",
                        "disable_web_page_preview": True})
            except Exception:  # noqa: BLE001 — the plain send below still delivers
                logger.debug("rich deletion alert refused; sending plain", exc_info=True)
        if not result:
            try:
                with chat_tidy.routine("deletion"):
                    result = await channel._api_call("sendMessage", payload)
            except Exception:  # noqa: BLE001
                logger.warning("deletion alert via bot failed", exc_info=True)
                result = None
        if result:
            return {"sent": True, "via": "bot"}
        fallback = "bot refused"
    else:
        fallback = "no bot token" if channel is None else "no owner chat id"
    logger.warning("deletion alert: %s; delivering to Saved Messages instead", fallback)
    await client.send_message(TARGET_SAVED, plain)
    return {"sent": True, "via": "saved", "fallback": fallback}


#: The Feed row (NAVIG OS) these alerts are filed under — the same "Deleted messages"
#: switch as the business-chat digest, so one toggle governs both.
FEED_TYPE = "deletions_digest"


async def filed(client, text: str, *, keyboard: dict[str, Any] | None = None,
                html: str = "", summary: str = "") -> dict[str, Any]:
    """:func:`deliver`, with the alert filed in the Feed first.

    Every NAVIG message is recorded in NAVIG OS (``navig.notify.publish``) and sent to
    Telegram only while the "Deleted messages" switch allows it. ``summary`` is the
    Feed copy: chat names and counts only — the same lock-screen-safe line the
    business digest files — never the deleted words themselves. The Feed can never
    cost the alert: if it fails before sending, the alert goes out directly."""
    out: dict[str, Any] = {}

    async def _send() -> bool:
        out.update(await deliver(client, text, keyboard=keyboard, html=html))
        return bool(out.get("sent"))

    title, body = (summary or text.split("\n", 1)[0]), ""
    if "\n" in title:
        title, body = title.split("\n", 1)
    try:
        from navig.notify.publish import publish  # noqa: PLC0415

        outcome = await publish(
            FEED_TYPE, title, body, telegram_async=_send,
            links=[{"label": "Open Telegram", "app": "telegram", "target": "section/chats"}])
    except Exception:  # noqa: BLE001 — the Feed must never cost the alert
        logger.debug("deletion alert: feed publish failed", exc_info=True)
        return out or await deliver(client, text, keyboard=keyboard, html=html)
    if out:
        return {**out, "feed_id": outcome.get("feed_id")}
    tg = next((c for c in outcome.get("channels", []) if c.get("channel") == "telegram"), None)
    if tg is None:
        reason = outcome.get("skipped") or "Telegram is switched off for Deleted messages"
        # On purpose, not a failure: the owner turned Telegram off for this type.
        return {"sent": False, "reason": reason, "switched_off": True,
                "feed_id": outcome.get("feed_id")}
    return {"sent": False, "reason": tg.get("detail") or "not delivered",
            "feed_id": outcome.get("feed_id")}


#: ``notify`` reasons that mean "nothing to send", not "sending failed".
_QUIET_NOTIFY_REASONS = ("only quiet reasons",)


def notify_outcome(note: dict[str, Any] | None) -> tuple[str, str] | None:
    """How a scan should report its alert: ``(level, text)``, or None for silence.

    A scan run from cron used to say nothing when its alert failed, so a broken
    bot looked exactly like a quiet day. Levels: ``success`` · ``info`` (held back
    on purpose) · ``warning`` (it should have gone out and did not)."""
    if not note:
        return None
    if note.get("sent"):
        where = {"bot": "the navig bot (your DM)", "saved": "Saved Messages"}.get(
            str(note.get("via") or ""), "your alert target")
        return "success", f"alert sent to {where}"
    reason = str(note.get("reason") or "")
    if reason in _QUIET_NOTIFY_REASONS or reason.startswith("mode is"):
        return None
    if note.get("switched_off"):
        return "info", "alert filed in NAVIG OS only (Telegram is off for Deleted messages)"
    filed_note = " · kept in the NAVIG OS Feed" if note.get("feed_id") else ""
    return "warning", f"alert not sent: {reason or 'unknown reason'}{filed_note}"


async def notify(client, report: dict[str, Any], store=None) -> dict[str, Any]:
    """Send one alert (digest shape) to the bot DM, Saved Messages or the target chat."""
    if mode() not in ("instant", "digest"):
        return {"sent": False, "reason": f"mode is {mode()}"}
    rows = announceable(report)
    if not rows:
        return {"sent": False, "reason": "only quiet reasons"}
    text = alert_text(rows, store, hint=False)
    try:
        sent = await filed(client, text, keyboard=alert_keyboard(),
                           html=alert_html(rows, store, owner=_owner_chat()),
                           summary=alert_text(rows, None, hint=False))
    except Exception as exc:  # noqa: BLE001 — an alert must never break the record
        logger.warning("telegram deletion alert not sent: %s", exc)
        return {"sent": False, "reason": str(exc)}
    return {**sent, "chats": len(rows), "messages": sum(int(r["loud"]) for r in rows)}


# ── Live watch ───────────────────────────────────────────────────────────────


async def _mark_live(client, store, chat_id: int, ids: list[int], stats: dict[str, int]) -> None:
    ts = time.time()
    reasons: dict[int, str | None] = {}
    for mid in ids:
        try:
            row = store.get_message_by_ref(int(chat_id), int(mid))
        except Exception:  # noqa: BLE001
            row = None
        if not row or row.get("deleted"):
            continue
        sent = sent_epoch(row.get("date"))
        reasons[int(mid)] = (REASON_EXPIRED if sent is not None and looks_expired(sent, ts)
                             else None)
    if not reasons:
        return
    for mid, reason in reasons.items():
        store.mark_message_deleted(int(chat_id), mid, reason=reason)
    stats["marked"] += len(reasons)

    quiet = quiet_reasons()
    loud = [r for r in reasons.values() if r is None or r not in quiet]
    if mode() != "instant" or not loud:
        return
    title = (store.get_room(int(chat_id)) or {}).get("title") or str(chat_id)
    head = _t("deletions.own.instant", n=len(loud), title=title) or (
        f"{len(loud)} deleted in {title}")
    loud_ids = [mid for mid, r in reasons.items() if r is None or r not in quiet]
    text = "\n".join([f"🗑 {head}", *deleted_previews(store, int(chat_id), loud_ids)])
    room = store.get_room(int(chat_id)) or {}
    html = alert_html([{"chat_id": int(chat_id), "title": room.get("title"),
                        "type": room.get("type"), "loud": len(loud), "loud_ids": loud_ids}],
                      store, owner=_owner_chat())
    try:
        await filed(client, text, keyboard=alert_keyboard(), html=html, summary=f"🗑 {head}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("instant deletion alert not sent: %s", exc)


async def watch(
    client,
    store,
    *,
    chats: list[Any] | None = None,
    interval: int = DEFAULT_INTERVAL_SEC,
    seconds: float | None = None,
    limit_chats: int = DEFAULT_LIMIT_CHATS,
) -> dict[str, Any]:
    """Listen for deletions, and reconcile on a timer while doing so.

    The event handler only marks ids it can attribute through the catalog (a
    private-chat deletion carries no peer). Everything else is picked up by the
    periodic sweep, which is why ``seconds`` bounds the whole run rather than just
    the listener: a watcher that only listened would quietly miss the rest."""
    from telethon import events

    interval = max(MIN_INTERVAL_SEC, min(MAX_INTERVAL_SEC, int(interval)))
    stats: dict[str, int] = {"events": 0, "marked": 0, "sweeps": 0, "deleted": 0,
                             "unattributed": 0, "unresolved": 0}

    async def _on_deleted(event) -> None:
        stats["events"] += 1
        try:
            ids = [int(i) for i in (getattr(event, "deleted_ids", None) or [])]
        except (TypeError, ValueError):
            return
        if not ids:
            return
        peer = getattr(event, "chat_id", None)
        chat_id = _catalog_chat_id(store, peer) if peer is not None else None
        if chat_id is not None:
            await _mark_live(client, store, chat_id, ids, stats)
            return
        attributed: dict[int, list[int]] = {}
        for mid in ids:
            try:
                owners = store.chats_for_message(mid)
            except Exception:  # noqa: BLE001
                owners = []
            if len(owners) == 1:
                attributed.setdefault(int(owners[0]), []).append(mid)
            else:
                stats["unattributed"] += 1
        for cid, mids in attributed.items():
            await _mark_live(client, store, cid, mids, stats)

    client.add_event_handler(_on_deleted, events.MessageDeleted())
    deadline = None if seconds is None else (time.time() + float(seconds))

    async def _reconcile() -> None:
        stats["sweeps"] += 1
        try:
            rep = await sweep(client, store, chats=chats, limit_chats=limit_chats,
                              announce=(mode() == "digest"))
            stats["deleted"] += int(rep.get("deleted") or 0)
            stats["unresolved"] += int(rep.get("unresolved") or 0)
        except Exception as exc:  # noqa: BLE001 — a bad sweep must not kill the listener
            logger.warning("telegram watch reconcile failed: %s", exc)

    try:
        # Reconcile once up front: starting with an empty listener would leave
        # yesterday's deletions unrecorded until the first interval elapsed.
        await _reconcile()
        while True:
            if deadline is not None:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(interval, remaining))
            else:
                await asyncio.sleep(interval)
            await _reconcile()
    finally:
        try:
            client.remove_event_handler(_on_deleted)
        except Exception:  # noqa: BLE001
            pass
    return {"events": stats["events"], "marked": stats["marked"], "sweeps": stats["sweeps"],
            "deleted": stats["deleted"], "unattributed": stats["unattributed"],
            "unresolved": stats["unresolved"]}


# ── Reading the record ───────────────────────────────────────────────────────


def deleted_rows(store, *, chat_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Catalog rows recorded as deleted, newest first, whatever surface wrote them.

    A row's ``kind`` says which surface first catalogued it (``business`` for the
    business catcher, the media kind otherwise), not who deleted it; a deletion is a
    fact about the chat, so the record shows every kind. The caller tags the reason
    instead of hiding rows, and the business catcher keeps its own filtered view for
    its own digest."""
    want = max(1, int(limit))
    return store.list_deleted(chat_id=chat_id, limit=want)
