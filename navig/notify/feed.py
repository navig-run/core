"""The Feed — NAVIG's own record of everything it told the operator.

Every :func:`navig.notify.router.dispatch` writes one row here FIRST, whatever
channels are switched on, so a message exists even with no Telegram bot, no mail
connector, nothing. The matrix's ``deck`` cell no longer decides whether a
message exists; it decides whether it ALERTS in NAVIG OS (bell unread + toast):
a type whose deck cell is off is recorded already read.

NAVIG OS (the Feed app) and the old deck read it; live updates go out as the
``notification`` SSE event. Append-only except for the read / archived flags, the
delivery outcome merged into ``data``, and a row the operator deletes. The Telegram
half of reading and deleting is :mod:`navig.notify.telegram_sync`.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from navig.notify import store

# A row ceiling as a backstop under the day-based retention: the Feed records every
# message NAVIG produces (~50/day on a busy install), so the old 2000-row bell cap
# would have thrown away a month of the operator's record.
_MAX_FEED_ROWS = 50000
_DEFAULT_RETENTION_DAYS = 180
_PRUNE_EVERY = 100
_appends_since_prune = 0

#: The most rows one page may ask for.
MAX_PAGE = 200


def _row(r) -> dict[str, Any]:
    d = dict(r)
    raw = d.get("data")
    try:
        d["data"] = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        d["data"] = {}
    d["read"] = bool(d.get("read"))
    d["archived"] = bool(d.get("archived"))
    if not d.get("grp"):
        from navig.notify.types import category_for_type

        d["grp"] = category_for_type(str(d.get("type") or ""))
    if not d.get("source"):
        d["source"] = "navig"
    # The glyph Telegram shows for this type, so NAVIG OS renders the same one
    # without keeping a third copy of the map.
    from navig.notify.types import emoji_for_type

    d["emoji"] = emoji_for_type(str(d.get("type") or ""))
    return d


def append(
    type_key: str,
    title: str,
    body: str = "",
    *,
    priority: str = "normal",
    data: dict[str, Any] | None = None,
    grp: str | None = None,
    source: str = "navig",
    dedupe: str | None = None,
    read: bool = False,
) -> dict[str, Any]:
    """Record one message. With *dedupe*, a second append of the same key returns
    the existing row instead of a copy (an ingest retried after a crash)."""
    from navig.notify.types import category_for_type

    store.init_db()
    fid = store.new_id()
    c = store.conn()
    with c:
        c.execute(
            "INSERT OR IGNORE INTO notify_feed "
            "(id, type, title, body, priority, data, created_at, read, grp, source, dedupe) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                fid,
                type_key,
                title,
                body or "",
                priority,
                json.dumps(data or {}),
                store.now_iso(),
                1 if read else 0,
                grp or category_for_type(type_key),
                source or "navig",
                dedupe,
            ),
        )
    if dedupe:
        r = c.execute(
            "SELECT rowid AS seq, * FROM notify_feed WHERE dedupe = ?", (dedupe,)
        ).fetchone()
    else:
        r = c.execute("SELECT rowid AS seq, * FROM notify_feed WHERE id = ?", (fid,)).fetchone()
    result = _row(r)
    _maybe_prune()
    return result


def get(feed_id: str) -> dict[str, Any] | None:
    store.init_db()
    r = store.conn().execute(
        "SELECT rowid AS seq, * FROM notify_feed WHERE id = ?", (feed_id,)
    ).fetchone()
    return _row(r) if r else None


def update_data(feed_id: str, patch: dict[str, Any]) -> bool:
    """Merge *patch* into a row's ``data`` (the delivery outcome, an action's
    result). Shallow merge; returns False for an unknown id."""
    store.init_db()
    c = store.conn()
    with c:
        r = c.execute("SELECT data FROM notify_feed WHERE id = ?", (feed_id,)).fetchone()
        if r is None:
            return False
        try:
            cur = json.loads(r["data"]) if r["data"] else {}
        except (ValueError, TypeError):
            cur = {}
        cur.update(patch)
        c.execute("UPDATE notify_feed SET data = ? WHERE id = ?", (json.dumps(cur), feed_id))
    return True


def revise(feed_id: str, title: str, body: str, *, data: dict[str, Any] | None = None) -> bool:
    """Rewrite a row that grew (one more email in a group) and make it unread again.

    *data* is merged like :func:`update_data`. False for an unknown id.
    """
    if not update_data(feed_id, data or {}):
        return False
    c = store.conn()
    with c:
        c.execute("UPDATE notify_feed SET title = ?, body = ?, read = 0 WHERE id = ?",
                  (title, body or "", feed_id))
    return True


def retention_days() -> int:
    store.init_db()
    try:
        row = store.conn().execute(
            "SELECT value FROM notify_settings WHERE key = 'feed_retention_days'"
        ).fetchone()
        return max(1, int(row["value"])) if row else _DEFAULT_RETENTION_DAYS
    except (TypeError, ValueError):
        return _DEFAULT_RETENTION_DAYS


def prune(max_rows: int = _MAX_FEED_ROWS, *, days: int | None = None) -> int:
    """Drop rows older than the retention window, then trim to the newest
    *max_rows*. Returns the number of rows deleted. rowid order = insertion order."""
    store.init_db()
    keep_days = retention_days() if days is None else max(1, int(days))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat(
        timespec="seconds"
    )
    c = store.conn()
    with c:
        aged = c.execute("DELETE FROM notify_feed WHERE created_at < ?", (cutoff,)).rowcount or 0
        cur = c.execute(
            "DELETE FROM notify_feed WHERE rowid NOT IN "
            "(SELECT rowid FROM notify_feed ORDER BY rowid DESC LIMIT ?)",
            (int(max_rows),),
        )
    return aged + (cur.rowcount or 0)


def _maybe_prune() -> None:
    """Amortised retention: prune once every _PRUNE_EVERY appends. Best-effort —
    retention must never break a notification append."""
    global _appends_since_prune
    _appends_since_prune += 1
    if _appends_since_prune >= _PRUNE_EVERY:
        _appends_since_prune = 0
        try:
            prune()
        except Exception:  # noqa: BLE001
            pass


def _group_types(grp: str) -> list[str]:
    from navig.notify.types import NOTIFICATION_TYPES

    return [t["key"] for t in NOTIFICATION_TYPES if (t.get("category") or "Other") == grp]


def _where(
    *,
    unread_only: bool = False,
    type_key: str | None = None,
    grp: str | None = None,
    q: str | None = None,
    before: int | None = None,
    include_archived: bool = False,
    archived_only: bool = False,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    args: list[Any] = []
    if unread_only:
        clauses.append("read = 0")
    if archived_only:
        clauses.append("archived = 1")
    elif not include_archived:
        clauses.append("archived = 0")
    if type_key:
        clauses.append("type = ?")
        args.append(type_key)
    if grp:
        # Rows written before `grp` existed carry NULL: file them by their type.
        types = _group_types(grp)
        marks = ",".join("?" for _ in types)
        legacy = f" OR (grp IS NULL AND type IN ({marks}))" if types else ""
        clauses.append(f"(grp = ?{legacy})")
        args.append(grp)
        args.extend(types)
    if q:
        clauses.append("(title LIKE ? OR body LIKE ?)")
        like = f"%{q}%"
        args.extend([like, like])
    if before is not None:
        clauses.append("rowid < ?")
        args.append(int(before))
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", args


def list_items(
    limit: int = 50,
    unread_only: bool = False,
    *,
    type_key: str | None = None,
    grp: str | None = None,
    q: str | None = None,
    before: int | None = None,
    include_archived: bool = False,
    archived_only: bool = False,
) -> list[dict[str, Any]]:
    """Newest first. ``before`` is the ``seq`` of the last row of the previous page
    (keyset pagination: stable while new rows keep arriving)."""
    store.init_db()
    where, args = _where(
        unread_only=unread_only,
        type_key=type_key,
        grp=grp,
        q=q,
        before=before,
        include_archived=include_archived,
        archived_only=archived_only,
    )
    # rowid is monotonic with insertion, so it orders correctly even when several
    # items share the same whole-second created_at.
    sql = f"SELECT rowid AS seq, * FROM notify_feed{where} ORDER BY rowid DESC LIMIT ?"
    lim = max(1, min(int(limit), MAX_PAGE))
    return [_row(r) for r in store.conn().execute(sql, (*args, lim)).fetchall()]


def groups() -> list[dict[str, Any]]:
    """Per-group totals for the Feed's rail: ``[{grp, total, unread, last}]``, most
    recently active first. Archived rows are not counted."""
    from navig.notify.types import category_for_type

    store.init_db()
    rows = store.conn().execute(
        "SELECT grp, type, COUNT(*) AS n, SUM(CASE WHEN read = 0 THEN 1 ELSE 0 END) AS u, "
        "MAX(created_at) AS last FROM notify_feed WHERE archived = 0 GROUP BY grp, type"
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        g = r["grp"] or category_for_type(str(r["type"]))
        cur = out.setdefault(g, {"grp": g, "total": 0, "unread": 0, "last": ""})
        cur["total"] += int(r["n"] or 0)
        cur["unread"] += int(r["u"] or 0)
        if (r["last"] or "") > cur["last"]:
            cur["last"] = r["last"] or ""
    return sorted(out.values(), key=lambda g: g["last"], reverse=True)


def stats(days: int = 7, limit: int = 8) -> dict[str, Any]:
    """What NAVIG recorded, and what became of the Telegram copies.

    ``{metric: "recorded", days, total, telegram, by_type: [{type, count, first, last,
    telegram}]}``. ``count`` and ``total`` are Feed rows, archived ones included — events,
    not messages sent. ``telegram`` splits the same rows into accepted | failed |
    suppressed | unknown | not_routed (:func:`navig.notify.policy.outcome_of`); accepted
    means Telegram took the message, not that anybody read it. ``by_type`` holds the
    *limit* loudest types, ``total`` every type.

    Ties are broken by which type spoke first, so the order is stable (an index on
    ``type`` would otherwise reorder ties alphabetically).

    Powers the noise report ("do I get too many?").
    """
    from navig.notify import policy

    store.init_db()
    days = max(1, int(days))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = store.conn().execute(
        "SELECT type, data, created_at FROM notify_feed WHERE created_at >= ? ORDER BY rowid",
        (cutoff,),
    )
    totals = dict.fromkeys(policy.OUTCOMES, 0)
    found: dict[str, dict[str, Any]] = {}
    for r in rows:
        at = r["created_at"]
        cur = found.setdefault(
            r["type"],
            {"type": r["type"], "count": 0, "first": at, "last": at,
             "telegram": dict.fromkeys(policy.OUTCOMES, 0)},
        )
        try:
            data = json.loads(r["data"] or "{}")
        except (ValueError, TypeError):
            data = {}
        outcome = policy.outcome_of(data if isinstance(data, dict) else {})[0]
        cur["count"] += 1
        cur["first"], cur["last"] = min(cur["first"], at), max(cur["last"], at)
        cur["telegram"][outcome] += 1
        totals[outcome] += 1
    by_type = sorted(found.values(), key=lambda t: -t["count"])  # stable: first to speak wins a tie
    return {
        "metric": "recorded",
        "days": days,
        "total": sum(t["count"] for t in by_type),
        "telegram": totals,
        "by_type": by_type[:limit] if limit else by_type,
    }


def unread_count(grp: str | None = None) -> int:
    store.init_db()
    where, args = _where(unread_only=True, grp=grp)
    r = store.conn().execute(f"SELECT COUNT(*) AS n FROM notify_feed{where}", args).fetchone()
    return int(r["n"])


def mark_read(feed_id: str, read: bool = True) -> bool:
    """Set one row's read flag. A row put back to unread keeps it: ``_keep_unread``
    stops the Telegram sync from reading it again a minute later."""
    store.init_db()
    c = store.conn()
    with c:
        cur = c.execute("UPDATE notify_feed SET read = ? WHERE id = ?", (1 if read else 0, feed_id))
    found = (cur.rowcount or 0) > 0
    if found and not read:
        update_data(feed_id, {"_keep_unread": True})
    return found


def mark_many_read(ids: list[str]) -> int:
    """Mark these rows read; returns how many were unread."""
    if not ids:
        return 0
    store.init_db()
    c = store.conn()
    with c:
        return sum(
            c.execute("UPDATE notify_feed SET read = 1 WHERE id = ? AND read = 0", (i,)).rowcount or 0
            for i in ids
        )


def telegram_rows(days: int) -> list[dict[str, Any]]:
    """``[{id, created_at, read, data}]`` of the last *days*' rows that Telegram accepted
    and whose message id is known, newest first."""
    store.init_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    out: list[dict[str, Any]] = []
    for r in store.conn().execute(
        "SELECT id, created_at, read, data FROM notify_feed "
        "WHERE created_at >= ? AND data LIKE '%\"message_id\"%' ORDER BY rowid DESC",
        (cutoff,),
    ):
        try:
            data = json.loads(r["data"])
        except (ValueError, TypeError):
            continue
        rec = data.get("_tg") if isinstance(data, dict) else None
        if isinstance(rec, dict) and rec.get("message_id"):
            out.append(
                {"id": r["id"], "created_at": r["created_at"], "read": bool(r["read"]), "data": data}
            )
    return out


def mark_read_by_message(chat_id: int, message_id: int) -> list[str]:
    """Mark read the row that became this Telegram message. Returns the ids it changed."""
    from navig.notify.telegram_sync import copies

    ids = [
        row["id"]
        for row in telegram_rows(30)
        if not row["read"] and (chat_id, message_id) in copies(row)
    ]
    return ids if mark_many_read(ids) else []


def delete(feed_id: str) -> bool:
    """Remove a row for good (archiving is the reversible way to hide one)."""
    store.init_db()
    c = store.conn()
    with c:
        cur = c.execute("DELETE FROM notify_feed WHERE id = ?", (feed_id,))
    return (cur.rowcount or 0) > 0


def mark_all_read(grp: str | None = None) -> int:
    store.init_db()
    where, args = _where(unread_only=True, grp=grp, include_archived=True)
    c = store.conn()
    with c:
        cur = c.execute(f"UPDATE notify_feed SET read = 1{where}", args)
    return cur.rowcount or 0


def set_archived(feed_id: str, archived: bool = True) -> bool:
    """Hide a row from the Feed (or bring it back). Archived rows are kept until
    retention ages them out — archiving is tidying, not deleting."""
    store.init_db()
    c = store.conn()
    with c:
        cur = c.execute(
            "UPDATE notify_feed SET archived = ?, read = 1 WHERE id = ?",
            (1 if archived else 0, feed_id),
        )
    return (cur.rowcount or 0) > 0
