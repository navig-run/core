"""Evidence about who may have blocked you — never a verdict.

MTProto does not expose the answer, and that is not a gap NAVIG can close:

* ``userFull.blocked`` means **you** blocked them.
* ``updatePeerBlocked`` reports **your** blocklist changes.
* ``PeerSettings`` has no "blocked me" flag at all.
* ``contacts.status_bucket`` already documents the "gone" bucket as *blocked OR
  last-seen privacy set to Nobody* — "the API cannot tell them apart".

So this module records what a passive observation actually SAW, and when. Two
independent signals raise confidence; the ledger's ``first_seen`` turns a hunch
into "this has held since 3 November". Nothing here sends, reads receipts of
messages you have not already sent, or touches the peer.

What is observable, and what it does and does not mean:

  last_seen_gone            no last-seen at all. A block shows this; so does a
                            last-seen privacy setting. Not proof either way.
  read_receipts_restricted  ``getOutboxReadDate`` refused for a message you sent.
                            The same refusal comes from hiding read times.
  read_receipts_ok          a read date came back — this peer is NOT hiding reads
                            from you, which argues against a block.
  last_seen_ok              a real status came back — likewise counter-evidence.
  account_deleted           the account is gone; that is not a block.
  chat_unresolvable         the peer no longer resolves; the conversation is gone.

Every row carries the caveat, because the honest answer to "did they block me?"
from an ordinary account is a confidence, not a fact.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable

logger = logging.getLogger(__name__)

SIGNAL_LAST_SEEN_GONE = "last_seen_gone"
SIGNAL_LAST_SEEN_OK = "last_seen_ok"
SIGNAL_READS_RESTRICTED = "read_receipts_restricted"
SIGNAL_READS_OK = "read_receipts_ok"
SIGNAL_ACCOUNT_DELETED = "account_deleted"
SIGNAL_UNRESOLVABLE = "chat_unresolvable"

#: Human labels — a table cell says what was seen, not the database spelling.
SIGNALS: dict[str, str] = {
    SIGNAL_LAST_SEEN_GONE: "no last-seen (gone)",
    SIGNAL_LAST_SEEN_OK: "last-seen visible",
    SIGNAL_READS_RESTRICTED: "read times refused",
    SIGNAL_READS_OK: "read times visible",
    SIGNAL_ACCOUNT_DELETED: "account deleted",
    SIGNAL_UNRESOLVABLE: "chat no longer resolves",
}

#: Two independent signals are the bar for "likely". Counter-evidence subtracts.
WEIGHTS: dict[str, int] = {
    SIGNAL_LAST_SEEN_GONE: 2,
    SIGNAL_READS_RESTRICTED: 2,
    SIGNAL_LAST_SEEN_OK: -2,
    SIGNAL_READS_OK: -2,
    SIGNAL_ACCOUNT_DELETED: 0,
    SIGNAL_UNRESOLVABLE: 0,
}

#: Signals that end the question rather than answer it.
EXCLUDED = (SIGNAL_ACCOUNT_DELETED, SIGNAL_UNRESOLVABLE)

#: An observation older than this is reported as "last confirmed", not as current.
FRESH_DAYS = 30

CONFIDENCE_LEVELS = ("likely", "possible", "weak", "not supported", "n/a")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _age_days(value: Any, *, now: datetime | None = None) -> float | None:
    parsed = _parse(value)
    if parsed is None:
        return None
    return ((now or _now()) - parsed).total_seconds() / 86_400


def confidence(signals: Iterable[str], *, now: datetime | None = None,
               freshness: dict[str, Any] | None = None) -> tuple[str, int]:
    """``(label, score)`` from signal names, ignoring anything no longer fresh.

    *freshness* maps a signal to its ``last_seen``; a signal absent from it is
    treated as current (the callers that keep a ledger pass it)."""
    names = [s for s in signals if s in WEIGHTS and s not in EXCLUDED]
    if not names:
        return ("n/a", 0)
    fresh: list[str] = []
    for name in names:
        seen = (freshness or {}).get(name)
        age = _age_days(seen, now=now) if seen else 0.0
        if age is not None and age > FRESH_DAYS:
            continue
        fresh.append(name)
    score = sum(WEIGHTS[n] for n in fresh)
    if not fresh:
        return ("not supported", 0)
    if score >= 3:
        return ("likely", score)
    if score == 2:
        return ("possible", score)
    if score == 1:
        return ("weak", score)
    return ("not supported", score)


def basis(signals: Iterable[str]) -> str:
    """One readable line naming what the score was made of."""
    names = [s for s in signals if s in WEIGHTS and s not in EXCLUDED]
    if not names:
        return "no passive signal recorded"
    return ", ".join(SIGNALS.get(n, n) for n in names)


# ── One peer ─────────────────────────────────────────────────────────────────


async def _newest_outgoing_id(client, entity) -> int | None:
    """The newest message YOU sent in this chat, without sending anything new."""
    try:
        async for msg in client.iter_messages(entity, limit=20):
            if getattr(msg, "out", False):
                return int(getattr(msg, "id", 0) or 0) or None
    except Exception as exc:  # noqa: BLE001 — no readable history is not a signal
        logger.debug("blocked scan: cannot read history: %s", exc)
    return None


async def _read_signal(client, store, entity, chat_id: int, at: str) -> str | None:
    """Record the read-receipt observation; returns the signal name or None."""
    from telethon.errors import RPCError, UserPrivacyRestrictedError
    from telethon.tl.functions.messages import GetOutboxReadDateRequest

    msg_id = await _newest_outgoing_id(client, entity)
    if not msg_id:
        return None
    try:
        result = await client(GetOutboxReadDateRequest(peer=entity, msg_id=msg_id))
    except UserPrivacyRestrictedError:
        store.record_signal(chat_id, SIGNAL_READS_RESTRICTED, at=at,
                            detail="getOutboxReadDate refused for your latest outgoing message")
        return SIGNAL_READS_RESTRICTED
    except RPCError as exc:
        logger.debug("blocked scan: read date failed: %s", exc)
        return None
    except Exception as exc:  # noqa: BLE001
        logger.debug("blocked scan: read date failed: %s", exc)
        return None
    got = getattr(result, "date", None)
    store.record_signal(chat_id, SIGNAL_READS_OK, at=at, detail=str(got) if got else None)
    return SIGNAL_READS_OK


async def scan_chat(client, store, chat_id: int, *, now: datetime | None = None) -> dict[str, Any]:
    """Observe one private chat and write what was seen to the evidence ledger."""
    from .contacts import status_bucket
    from .user_deletions import resolve_entity

    at = (now or _now()).isoformat()
    room = store.get_room(int(chat_id)) or {}
    title = room.get("title") or str(chat_id)
    out: dict[str, Any] = {"chat_id": int(chat_id), "title": title, "signals": [],
                           "confidence": "n/a", "score": 0, "error": None}

    entity = await resolve_entity(client, store, chat_id)
    if entity is not None and not room and hasattr(entity, "first_name"):
        name = " ".join(
            part for part in (
                getattr(entity, "first_name", "") or "",
                getattr(entity, "last_name", "") or "",
            ) if part
        )
        title = name or getattr(entity, "username", None) or str(chat_id)
        store.upsert_room(int(chat_id), type="user", title=title)
    if entity is None:
        store.record_signal(int(chat_id), SIGNAL_UNRESOLVABLE, at=at)
        out.update({"signals": [SIGNAL_UNRESOLVABLE], "confidence": "n/a"})
        return out
    if getattr(entity, "deleted", False):
        store.record_signal(int(chat_id), SIGNAL_ACCOUNT_DELETED, at=at)
        out.update({"signals": [SIGNAL_ACCOUNT_DELETED], "confidence": "n/a"})
        return out

    seen: list[str] = []
    bucket = status_bucket(entity)
    if bucket == "gone":
        store.record_signal(int(chat_id), SIGNAL_LAST_SEEN_GONE, at=at, detail=bucket)
        seen.append(SIGNAL_LAST_SEEN_GONE)
    else:
        store.record_signal(int(chat_id), SIGNAL_LAST_SEEN_OK, at=at, detail=bucket)
        seen.append(SIGNAL_LAST_SEEN_OK)

    read_signal = await _read_signal(client, store, entity, int(chat_id), at)
    if read_signal:
        seen.append(read_signal)

    label, score = confidence(seen)
    out.update({"signals": seen, "confidence": label, "score": score})
    return out


async def _dialog_targets(client, store, *, limit: int) -> list[tuple[int, str]]:
    """The people this account actually talks to, most recent conversation first.

    The catalog alone is a poor witness here: it only holds rooms some other
    surface happened to record, which on a normal account is a handful of people
    and hundreds of channels. The dialog list is the account's own view of who it
    talks to, so it is what "who blocked me" has to walk."""
    from telethon.tl.types import User

    out: list[tuple[int, str]] = []
    async for dialog in client.iter_dialogs(limit=max(1, int(limit))):
        entity = getattr(dialog, "entity", None)
        if not isinstance(entity, User):
            continue
        if getattr(entity, "bot", False) or getattr(entity, "deleted", False):
            continue
        if getattr(entity, "is_self", False):
            continue  # Saved Messages is not a person who can block you
        chat_id = int(getattr(entity, "id", 0) or 0)
        if not chat_id:
            continue
        name = " ".join(
            part for part in (
                getattr(entity, "first_name", "") or "",
                getattr(entity, "last_name", "") or "",
            ) if part
        )
        title = name or getattr(entity, "username", None) or str(chat_id)
        store.upsert_room(chat_id, type="user", title=title)
        out.append((chat_id, title))
        if len(out) >= limit:
            break
    return out


async def scan(
    client,
    store,
    *,
    chats: list[Any] | None = None,
    limit: int = 200,
    now: datetime | None = None,
    from_dialogs: bool = False,
) -> dict[str, Any]:
    """Scan private chats (or the ones named) and keep the evidence.

    ``from_dialogs`` walks the account's own dialog list instead of the catalog,
    which is what the CLI asks for: the catalog only knows the rooms another
    surface happened to record. Every probe is one cheap read, so the cost is
    bounded by ``limit`` rather than by a crawl."""
    from .user_deletions import resolve_entity

    if chats:
        targets: list[tuple[int, str]] = []
        for spec in chats:
            ent = await resolve_entity(client, store, spec)
            cid = int(getattr(ent, "id", spec) if ent is not None else spec)
            targets.append((cid, getattr(ent, "title", None) or str(cid)))
    elif from_dialogs:
        targets = await _dialog_targets(client, store, limit=max(1, int(limit)))
    else:
        rooms = [r for r in (store.list_rooms(type="user") or []) if int(r.get("chat_id") or 0)]
        targets = [(int(r["chat_id"]), r.get("title") or str(r["chat_id"]))
                   for r in rooms[: max(1, int(limit))]]

    rows: list[dict[str, Any]] = []
    for chat_id, title in targets:
        try:
            rows.append(await scan_chat(client, store, chat_id, now=now))
        except Exception as exc:  # noqa: BLE001 — one peer must not abort a scan
            rows.append({"chat_id": chat_id, "title": title, "signals": [],
                         "confidence": "n/a", "score": 0,
                         "error": f"{type(exc).__name__}: {exc}"})
    with_evidence = [r for r in rows if r["confidence"] in ("likely", "possible", "weak")]
    return {
        "checked": len(rows),
        "with_evidence": len(with_evidence),
        "rows": sorted(with_evidence, key=lambda r: (-int(r.get("score") or 0), r["title"])),
        "errors": [r for r in rows if r.get("error")],
    }


# ── The ledger ───────────────────────────────────────────────────────────────


def ledger(store, *, limit: int = 200, now: datetime | None = None) -> list[dict[str, Any]]:
    """One row per peer with any evidence, scored from the stored signals."""
    rows = store.list_signals(limit=max(1, int(limit)) * 6)
    grouped: dict[int, dict[str, Any]] = {}
    for row in rows:
        chat_id = int(row["chat_id"])
        entry = grouped.setdefault(chat_id, {
            "chat_id": chat_id,
            "title": row.get("room_title") or str(chat_id),
            "signals": {},
            "since": None,
        })
        entry["signals"][row["signal"]] = {
            "detail": row.get("detail"),
            "first_seen": row.get("first_seen"),
            "last_seen": row.get("last_seen"),
            "seen_count": row.get("seen_count"),
        }
        first = row.get("first_seen")
        if first and (entry["since"] is None or str(first) < str(entry["since"])):
            entry["since"] = first

    out: list[dict[str, Any]] = []
    for entry in grouped.values():
        freshness = {name: data.get("last_seen") for name, data in entry["signals"].items()}
        label, score = confidence(entry["signals"].keys(), now=now, freshness=freshness)
        entry.update({
            "confidence": label,
            "score": score,
            "basis": basis(entry["signals"].keys()),
            "stale": all((_age_days(v, now=now) or 0) > FRESH_DAYS
                         for v in freshness.values() if v),
        })
        out.append(entry)
    return sorted(out, key=lambda r: (-int(r.get("score") or 0), r["title"]))


def forget(store, chat_id: int | None = None) -> int:
    """Drop the evidence for one peer (or all of it); returns rows removed."""
    return int(store.clear_signals(chat_id) or 0)
