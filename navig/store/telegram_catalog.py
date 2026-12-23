"""
TelegramCatalogStore — persistent catalog of the bot's Telegram rooms,
messages, and media for the deck "Telegram network manager" app.

Unlike :class:`navig.store.threads.ThreadStore` (one row per *conversation*),
this store keeps a row per *message* and per *media* item so the deck can
browse, filter, analyse, and search everything the bot has seen.

Hard Bot-API limit: a bot cannot read history from *before* it joined, so the
catalog only grows forward from the moment the bot is present in a room (and,
for groups, only when privacy mode is off). No backfill is possible without
MTProto — that is out of scope by product decision.

Backed by :class:`BaseStore` (WAL, write serialisation, schema versioning).
Quick search uses SQLite FTS5 when available, falling back to LIKE.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from navig.core.json_io import safe_json_loads
from navig.store.base import BaseStore, _utcnow

logger = logging.getLogger(__name__)

# Media kinds we recognise (mirrors Telegram message fields).
MEDIA_KINDS = ("photo", "video", "animation", "voice", "audio", "document", "sticker", "video_note")

# raw_json of a deletion TOMBSTONE: a row recording that a message NAVIG never
# cataloged was deleted. Compared by exact string, so a reader can tell it apart
# without parsing every payload (and a corrupt payload can never match it).
_TOMBSTONE_RAW = '{"tombstone": true}'


class TelegramCatalogStore(BaseStore):
    """Per-message / per-media catalog of the bot's Telegram rooms."""

    SCHEMA_VERSION = 1
    PRAGMAS = {"cache_size": -8000}

    def __init__(self, db_path: Path | None = None):
        super().__init__(db_path or _default_db_path())

    # ── Schema ────────────────────────────────────────────────

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tg_rooms (
                chat_id          INTEGER PRIMARY KEY,
                type             TEXT,                       -- private|group|supergroup|channel
                title            TEXT,
                username         TEXT,
                member_count     INTEGER,
                bot_is_admin     INTEGER,                    -- 0/1/NULL(unknown)
                can_post         INTEGER,
                can_delete       INTEGER,
                privacy_ok       INTEGER,                    -- groups: privacy mode off?
                last_message_at  TEXT,
                last_synced      TEXT,
                meta_json        TEXT DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS tg_media (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id          INTEGER NOT NULL,
                message_id       INTEGER,
                file_id          TEXT,
                file_unique_id   TEXT,
                kind             TEXT,
                mime             TEXT,
                size             INTEGER,
                filename         TEXT,
                local_path       TEXT,
                analysis_status  TEXT DEFAULT 'pending',     -- pending|running|done|error|skipped
                ocr_text         TEXT,
                transcript       TEXT,
                ai_description   TEXT,
                analysis_json    TEXT,
                analyzed_at      TEXT,
                created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                UNIQUE(file_unique_id)
            );
            CREATE INDEX IF NOT EXISTS idx_tg_media_chat   ON tg_media (chat_id, kind);
            CREATE INDEX IF NOT EXISTS idx_tg_media_status ON tg_media (analysis_status);

            CREATE TABLE IF NOT EXISTS tg_messages (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id          INTEGER NOT NULL,
                message_id       INTEGER NOT NULL,
                sender_id        INTEGER,
                sender_name      TEXT,
                date             TEXT,
                text             TEXT,
                reply_to         INTEGER,
                media_ref        INTEGER,                    -- -> tg_media.id (no FK; insert order)
                kind             TEXT,                       -- 'text' or a media kind
                edited_at        TEXT,
                deleted          INTEGER DEFAULT 0,
                raw_json         TEXT,
                created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                UNIQUE(chat_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_tg_msg_chat ON tg_messages (chat_id, message_id DESC);
            CREATE INDEX IF NOT EXISTS idx_tg_msg_kind ON tg_messages (chat_id, kind);
            -- Partial: every FTS search excludes deleted messages by id, and without
            -- this that subquery scanned the whole table on each search.
            CREATE INDEX IF NOT EXISTS idx_tg_msg_deleted ON tg_messages (id) WHERE deleted = 1;
            """
        )
        # Media organization: tags + category (idempotent ALTER for existing DBs).
        for _col in ("tags TEXT", "category TEXT"):
            try:
                conn.execute(f"ALTER TABLE tg_media ADD COLUMN {_col}")
            except sqlite3.OperationalError:
                pass  # column already present
        # WHEN a message was deleted, as opposed to when it was first seen. The
        # digest needs it: a watermark over `created_at` selects by the message's
        # arrival, so deleting a month-old message would fall outside the window
        # and never be reported. Additive — rows deleted before this column
        # existed keep NULL, which every reader treats as "unknown when".
        try:
            conn.execute("ALTER TABLE tg_messages ADD COLUMN deleted_at TEXT")
        except sqlite3.OperationalError:
            pass  # column already present
        # WHY it was deleted, when that can be told from the outside: "expired" (the
        # chat's auto-delete timer) or "wiped" (a whole-history clear). NULL means
        # an ordinary deletion — and every row recorded before this column existed.
        # The digest stays quiet about the first two; the record keeps them all.
        try:
            conn.execute("ALTER TABLE tg_messages ADD COLUMN deleted_reason TEXT")
        except sqlite3.OperationalError:
            pass  # column already present
        # Link index — tiktok/youtube/url pulled from messages.
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tg_links (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id     INTEGER NOT NULL,
                message_id  INTEGER,
                url         TEXT NOT NULL,
                provider    TEXT,                 -- tiktok|youtube|telegram|url
                created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                UNIQUE(chat_id, url)
            );
            CREATE INDEX IF NOT EXISTS idx_tg_links_chat ON tg_links (chat_id, provider);
            """
        )
        # Evidence ledger for "has this person blocked me?". Telegram does not expose
        # the answer, so what can be recorded is what an observation SAW and when:
        # one row per (chat, signal), first_seen kept, seen_count incremented. That
        # is what turns two independent passive signals into a dated hypothesis
        # instead of an opinion nobody can audit.
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tg_peer_signals (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id     INTEGER NOT NULL,
                signal      TEXT NOT NULL,
                detail      TEXT,
                first_seen  TEXT NOT NULL,
                last_seen   TEXT NOT NULL,
                seen_count  INTEGER NOT NULL DEFAULT 1,
                UNIQUE(chat_id, signal)
            );
            CREATE INDEX IF NOT EXISTS idx_tg_peer_signals_chat ON tg_peer_signals (chat_id);
            """
        )
        # FTS5 search index (best-effort — some sqlite builds omit FTS5).
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS tg_search USING fts5("
                "body, chat_id UNINDEXED, ref_kind UNINDEXED, ref_id UNINDEXED)"
            )
        except sqlite3.OperationalError as exc:  # FTS5 not compiled in
            logger.info("FTS5 unavailable (%s); Telegram catalog search falls back to LIKE.", exc)

    def _migrate(self, conn: sqlite3.Connection, from_version: int, to_version: int) -> None:
        pass  # v1 is initial

    # ── FTS helpers ───────────────────────────────────────────

    def _has_fts(self) -> bool:
        row = self._read_one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tg_search'"
        )
        return row is not None

    @staticmethod
    def _fts_rowid(ref_kind: str, ref_id: int) -> int:
        # Disjoint rowid space for messages vs media so they never collide.
        return ref_id * 2 + (1 if ref_kind == "media" else 0)

    def _index_fts(self, ref_kind: str, ref_id: int, chat_id: int, body: str) -> None:
        if not body or not body.strip() or not self._has_fts():
            return
        rid = self._fts_rowid(ref_kind, ref_id)
        try:
            self._write("DELETE FROM tg_search WHERE rowid = ?", (rid,))
            self._write(
                "INSERT INTO tg_search (rowid, body, chat_id, ref_kind, ref_id) VALUES (?, ?, ?, ?, ?)",
                (rid, body, chat_id, ref_kind, ref_id),
            )
        except sqlite3.OperationalError as exc:
            logger.debug("FTS index write failed: %s", exc)

    # ── Rooms ─────────────────────────────────────────────────

    def upsert_room(
        self,
        chat_id: int,
        *,
        type: str | None = None,
        title: str | None = None,
        username: str | None = None,
        member_count: int | None = None,
        bot_is_admin: bool | None = None,
        can_post: bool | None = None,
        can_delete: bool | None = None,
        privacy_ok: bool | None = None,
        last_message_at: str | None = None,
        meta: dict[str, Any] | None = None,
        touch_sync: bool = False,
    ) -> None:
        """Insert or merge a room. Only non-None fields overwrite existing values."""
        last_synced = _utcnow() if touch_sync else None
        meta_json = json.dumps(meta) if meta is not None else None
        self._write(
            """
            INSERT INTO tg_rooms
                (chat_id, type, title, username, member_count, bot_is_admin,
                 can_post, can_delete, privacy_ok, last_message_at, last_synced, meta_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                type            = COALESCE(excluded.type, tg_rooms.type),
                title           = COALESCE(excluded.title, tg_rooms.title),
                username        = COALESCE(excluded.username, tg_rooms.username),
                member_count    = COALESCE(excluded.member_count, tg_rooms.member_count),
                bot_is_admin    = COALESCE(excluded.bot_is_admin, tg_rooms.bot_is_admin),
                can_post        = COALESCE(excluded.can_post, tg_rooms.can_post),
                can_delete      = COALESCE(excluded.can_delete, tg_rooms.can_delete),
                privacy_ok      = COALESCE(excluded.privacy_ok, tg_rooms.privacy_ok),
                last_message_at = COALESCE(excluded.last_message_at, tg_rooms.last_message_at),
                last_synced     = COALESCE(excluded.last_synced, tg_rooms.last_synced),
                meta_json       = COALESCE(excluded.meta_json, tg_rooms.meta_json)
            """,
            (
                chat_id, type, title, username, member_count,
                _b(bot_is_admin), _b(can_post), _b(can_delete), _b(privacy_ok),
                last_message_at, last_synced, meta_json,
            ),
        )

    def get_room(self, chat_id: int) -> dict[str, Any] | None:
        row = self._read_one(
            """
            SELECT r.*,
                   (SELECT COUNT(*) FROM tg_messages m WHERE m.chat_id = r.chat_id AND m.deleted = 0) AS message_count,
                   (SELECT COUNT(*) FROM tg_media   d WHERE d.chat_id = r.chat_id) AS media_count
            FROM tg_rooms r WHERE r.chat_id = ?
            """,
            (chat_id,),
        )
        return _room_dict(row) if row else None

    def list_rooms(self, *, type: str | None = None, admin_only: bool = False) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if type:
            clauses.append("r.type = ?")
            params.append(type)
        if admin_only:
            clauses.append("r.bot_is_admin = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._read_all(
            f"""
            SELECT r.*,
                   (SELECT COUNT(*) FROM tg_messages m WHERE m.chat_id = r.chat_id AND m.deleted = 0) AS message_count,
                   (SELECT COUNT(*) FROM tg_media   d WHERE d.chat_id = r.chat_id) AS media_count
            FROM tg_rooms r {where}
            ORDER BY r.last_message_at DESC NULLS LAST, r.title
            """,
            tuple(params),
        )
        return [_room_dict(r) for r in rows]

    # ── Messages ──────────────────────────────────────────────

    def upsert_message(
        self,
        chat_id: int,
        message_id: int,
        *,
        sender_id: int | None = None,
        sender_name: str | None = None,
        date: str | None = None,
        text: str | None = None,
        reply_to: int | None = None,
        media_ref: int | None = None,
        kind: str | None = None,
        edited_at: str | None = None,
        raw: dict[str, Any] | None = None,
    ) -> int:
        """Insert or update a message; returns its local ``id``."""
        raw_json = json.dumps(raw) if raw is not None else None
        self._write(
            """
            INSERT INTO tg_messages
                (chat_id, message_id, sender_id, sender_name, date, text,
                 reply_to, media_ref, kind, edited_at, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET
                sender_id   = COALESCE(excluded.sender_id, tg_messages.sender_id),
                sender_name = COALESCE(excluded.sender_name, tg_messages.sender_name),
                date        = COALESCE(excluded.date, tg_messages.date),
                text        = COALESCE(excluded.text, tg_messages.text),
                reply_to    = COALESCE(excluded.reply_to, tg_messages.reply_to),
                media_ref   = COALESCE(excluded.media_ref, tg_messages.media_ref),
                kind        = COALESCE(excluded.kind, tg_messages.kind),
                edited_at   = COALESCE(excluded.edited_at, tg_messages.edited_at),
                raw_json    = COALESCE(excluded.raw_json, tg_messages.raw_json),
                deleted     = 0
            """,
            (
                chat_id, message_id, sender_id, sender_name, date, text,
                reply_to, media_ref, kind or ("text" if media_ref is None else None),
                edited_at, raw_json,
            ),
        )
        row = self._read_one(
            "SELECT id FROM tg_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        mid = int(row["id"]) if row else 0
        if text:
            self._index_fts("message", mid, chat_id, text)
        return mid

    def get_message(self, local_id: int) -> dict[str, Any] | None:
        """Fetch a single message by its local catalog ``id``."""
        row = self._read_one("SELECT * FROM tg_messages WHERE id = ?", (local_id,))
        return _message_dict(row) if row else None

    def get_message_by_ref(self, chat_id: int, message_id: int) -> dict[str, Any] | None:
        """Fetch a single message by its Telegram ``(chat_id, message_id)`` ref.

        Carries ``content`` for a non-file message — by the time the deletion
        alert asks, this row is the only place that description still exists."""
        row = self._read_one(
            "SELECT * FROM tg_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        return _message_dict(row) if row else None

    def get_message_payload(self, chat_id: int, message_id: int) -> dict[str, Any]:
        """The stored raw Telegram payload for one message — forward origin, caption.

        Deliberately separate from :meth:`get_message_by_ref`: listings strip
        ``raw_json`` because it multiplies every row, but provenance needs it for
        exactly one message at a time (whose channel a file was forwarded from is
        the single strongest destination signal there is).
        """
        row = self._read_one(
            "SELECT raw_json FROM tg_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        if not row or not row["raw_json"]:
            return {}
        data = safe_json_loads(row["raw_json"], {})
        return data if isinstance(data, dict) else {}

    def first_message_at(self, chat_id: int) -> str | None:
        """When this chat's oldest cataloged message was RECORDED (``created_at``),
        or None when the chat has never been cataloged.

        Deliberately the record time, not the message ``date``: it answers "since
        when has NAVIG been watching this chat", which is what tells a deletion of
        an unknown message apart — older than the watch (expected) versus a chat
        NAVIG never saw at all (a gap worth knowing about)."""
        row = self._read_one(
            # A tombstone is not a watched message: it is written AT deletion time,
            # so counting it would claim NAVIG had watched a never-seen chat.
            "SELECT MIN(created_at) AS first FROM tg_messages WHERE chat_id = ? "
            "AND raw_json IS NOT ?", (chat_id, _TOMBSTONE_RAW),
        )
        return (row["first"] if row else None) or None

    # ── Media tags / category + link index ────────────────────────

    def set_media_tags(self, media_id: int, *, tags: list[str] | None = None,
                       category: str | None = None) -> None:
        """Tag/categorize a media row (organization). Only non-None fields change."""
        if tags is not None:
            self._write("UPDATE tg_media SET tags = ? WHERE id = ?",
                        (json.dumps(list(tags)), media_id))
        if category is not None:
            self._write("UPDATE tg_media SET category = ? WHERE id = ?", (category, media_id))

    def add_link(self, chat_id: int, url: str, provider: str | None = None, *,
                 message_id: int | None = None) -> None:
        """Persist a link into the link index (deduped per chat+url)."""
        self._write(
            "INSERT OR IGNORE INTO tg_links (chat_id, message_id, url, provider) VALUES (?, ?, ?, ?)",
            (chat_id, message_id, url, provider),
        )

    def list_links(self, chat_id: int | None = None, *, provider: str | None = None,
                   limit: int = 200) -> list[dict[str, Any]]:
        """List indexed links, optionally filtered by chat / provider (tiktok|youtube|url)."""
        where: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            where.append("chat_id = ?")
            params.append(chat_id)
        if provider:
            where.append("provider = ?")
            params.append(provider)
        sql = "SELECT * FROM tg_links"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self._read_all(sql, tuple(params))]

    def update_message_text(self, local_id: int, text: str) -> None:
        """Update a message's stored text (after a successful remote edit)."""
        self._write("UPDATE tg_messages SET text = ?, edited_at = ? WHERE id = ?", (text, _utcnow(), local_id))
        row = self._read_one("SELECT chat_id FROM tg_messages WHERE id = ?", (local_id,))
        if row and text:
            self._index_fts("message", local_id, int(row["chat_id"]), text)

    def chats_for_message(self, message_id: int) -> list[int]:
        """Which catalog chats still hold a live row with this id.

        ``UpdateDeleteMessages`` names message ids but not the chat, so a live
        deletion event can only be attributed when exactly one chat in the catalog
        owns that id — anything else is left to the sweep, which asks per chat.
        """
        rows = self._read_all(
            "SELECT DISTINCT chat_id FROM tg_messages WHERE message_id = ? AND deleted = 0",
            (int(message_id),),
        )
        return [int(r["chat_id"]) for r in rows]

    def live_refs(self, chat_id: int, *, limit: int = 300) -> list[dict[str, Any]]:
        """``[{message_id, date, kind}]`` for live rows — what a sweep asks the server about.

        Deliberately narrow: the sweep only needs the id to ask "does this still
        exist?" and the date to tell a chat's auto-delete timer from a person
        removing a message. Pulling whole rows (with derived content and media)
        for hundreds of messages per chat would be pure overhead.
        """
        rows = self._read_all(
            "SELECT message_id, date, kind FROM tg_messages "
            "WHERE chat_id = ? AND deleted = 0 ORDER BY message_id DESC LIMIT ?",
            (int(chat_id), max(1, min(5000, int(limit)))),
        )
        return [dict(r) for r in rows]

    def mark_message_deleted(
        self, chat_id: int, message_id: int, *, reason: str | None = None,
        tombstone_kind: str | None = None,
    ) -> bool:
        """Soft-delete a message, stamping WHEN (and WHY, when known).

        ``deleted_at`` is only set on the first mark: Telegram can re-deliver a
        deletion, and refreshing the stamp would drag an old deletion back into a
        digest window and report it twice. ``deleted_reason`` follows the same
        first-mark-wins rule, for the same reason.

        ``tombstone_kind`` records a deletion of a message NAVIG never cataloged:
        with no row to mark, the deletion would otherwise leave no trace, and the
        digest (which reads only catalog rows) would never announce it. The
        tombstone carries no content, only that the message existed and went."""
        now = _utcnow()
        cur = self._write(
            "UPDATE tg_messages SET deleted = 1, "
            "deleted_at = COALESCE(deleted_at, ?), "
            "deleted_reason = CASE WHEN deleted = 1 THEN deleted_reason ELSE ? END "
            "WHERE chat_id = ? AND message_id = ?",
            (now, reason, chat_id, message_id),
        )
        if cur.rowcount > 0:
            return True
        if tombstone_kind is None:
            return False
        cur = self._write(
            "INSERT OR IGNORE INTO tg_messages "
            "(chat_id, message_id, kind, deleted, deleted_at, deleted_reason, raw_json) "
            "VALUES (?, ?, ?, 1, ?, ?, ?)",
            (chat_id, message_id, tombstone_kind, now, reason, _TOMBSTONE_RAW),
        )
        return cur.rowcount > 0

    def live_message_count(self, chat_id: int, *, kind: str | None = None) -> int:
        """How many cataloged messages in this chat are NOT deleted.

        Zero right after a batch deletion is how a whole-history clear tells itself
        apart from someone removing a few messages."""
        sql = "SELECT COUNT(*) AS n FROM tg_messages WHERE chat_id = ? AND deleted = 0"
        params: list[Any] = [chat_id]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        row = self._read_one(sql, tuple(params))
        return int((row["n"] if row else 0) or 0)

    def count_deleted(self, *, chat_id: int | None = None) -> int:
        """How many cataloged messages are recorded as deleted — the whole record.

        ``count_deleted_since`` answers "since when"; this answers "how many" for a
        status view, without the caller fetching rows and capping the count."""
        sql = "SELECT COUNT(*) AS n FROM tg_messages WHERE deleted = 1"
        params: list[Any] = []
        if chat_id is not None:
            sql += " AND chat_id = ?"
            params.append(int(chat_id))
        row = self._read_one(sql, tuple(params))
        return int((row["n"] if row else 0) or 0)

    def count_deleted_since(
        self, since: str, *, kind: str | None = None,
        exclude_chats: set[int] | frozenset[int] | None = None,
        exclude_reasons: set[str] | frozenset[str] | None = None,
        until: str | None = None,
    ) -> dict[str, int]:
        """``{"messages": n, "chats": m, "latest": iso|None}`` deleted at or after *since*.

        The digest's headline. A COUNT rather than a fetch because the summary
        needs two numbers and the rows are only read if the operator asks.

        ``latest`` is the newest ``deleted_at`` in the batch — the identity two
        processes can AGREE on. They cannot agree on *since*: with no watermark
        stored, each computes ``now - window`` itself, milliseconds apart.

        ``kind`` / ``exclude_chats`` take the SAME meaning as in
        :meth:`list_deleted`, so a caller can make the count and the list agree —
        the digest card's number and what its Show button reveals must match.
        ``until`` (exclusive) bounds the window from above."""
        where, params = _deleted_filters(since=since, kind=kind, exclude_chats=exclude_chats,
                                         exclude_reasons=exclude_reasons, until=until)
        row = self._read_one(
            "SELECT COUNT(*) AS messages, COUNT(DISTINCT m.chat_id) AS chats, "
            "MAX(m.deleted_at) AS latest "
            f"FROM tg_messages m WHERE {where}",
            tuple(params),
        )
        return {
            "messages": int((row["messages"] if row else 0) or 0),
            "chats": int((row["chats"] if row else 0) or 0),
            "latest": (row["latest"] if row else None) or None,
        }

    def deleted_by_chat_since(
        self, since: str, *, owner_id: int | None = None, kind: str | None = None,
        exclude_chats: set[int] | frozenset[int] | None = None, limit: int = 50,
        exclude_reasons: set[str] | frozenset[str] | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        """Deleted rows since *since*, grouped per chat, biggest first.

        ``[{"chat_id", "title", "count", "mine"}]`` — ``mine`` is how many were the
        owner's own messages, so a digest can say WHOSE messages went, not just how
        many. Same filters as :meth:`count_deleted_since` (the shared builder), so the
        per-chat lines always add up to the number on the card."""
        where, params = _deleted_filters(since=since, kind=kind, exclude_chats=exclude_chats,
                                         exclude_reasons=exclude_reasons, until=until)
        rows = self._read_all(
            "SELECT m.chat_id AS chat_id, r.title AS title, COUNT(*) AS n, "
            "SUM(CASE WHEN m.sender_id = ? THEN 1 ELSE 0 END) AS mine "
            "FROM tg_messages m LEFT JOIN tg_rooms r ON r.chat_id = m.chat_id "
            f"WHERE {where} GROUP BY m.chat_id "
            "ORDER BY n DESC, MAX(m.deleted_at) DESC LIMIT ?",
            # The owner id binds FIRST: it belongs to the SELECT, ahead of WHERE.
            # -1 is never a Telegram user id, so an unknown owner counts nothing as mine.
            (owner_id if owner_id is not None else -1, *params, max(1, min(200, limit))),
        )
        return [
            {"chat_id": r["chat_id"], "title": r["title"],
             "count": int(r["n"] or 0), "mine": int(r["mine"] or 0)}
            for r in rows
        ]

    def business_connection_for(self, chat_id: int) -> str | None:
        """The business connection id on the newest cataloged message of *chat_id*."""
        rows = self._read_all(
            "SELECT raw_json FROM tg_messages WHERE chat_id = ? AND kind = 'business'"
            " ORDER BY message_id DESC LIMIT 20",
            (chat_id,),
        )
        for row in rows:
            data = safe_json_loads(row["raw_json"], {})
            if isinstance(data, dict) and data.get("connection_id"):
                return str(data["connection_id"])
        return None

    def list_messages(
        self,
        chat_id: int,
        *,
        kind: str | None = None,
        q: str | None = None,
        limit: int = 100,
        before_id: int | None = None,
        include_deleted: bool = False,
        deleted_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["m.chat_id = ?"]
        params: list[Any] = [chat_id]
        if deleted_only:
            clauses.append("m.deleted = 1")
        elif not include_deleted:
            clauses.append("m.deleted = 0")
        if kind:
            if kind == "media":
                clauses.append("m.media_ref IS NOT NULL")
            else:
                clauses.append("m.kind = ?")
                params.append(kind)
        if q:
            clauses.append("(m.text LIKE ? OR m.sender_name LIKE ?)")
            params.extend([f"%{q}%", f"%{q}%"])
        if before_id:
            clauses.append("m.message_id < ?")
            params.append(before_id)
        params.append(max(1, min(500, limit)))
        rows = self._read_all(
            f"""
            SELECT m.*, d.kind AS media_kind, d.mime AS media_mime, d.size AS media_size,
                   d.filename AS media_filename, d.analysis_status AS media_status
            FROM tg_messages m
            LEFT JOIN tg_media d ON d.id = m.media_ref
            WHERE {' AND '.join(clauses)}
            ORDER BY m.message_id DESC
            LIMIT ?
            """,
            tuple(params),
        )
        return [_message_dict(r) for r in rows]

    def list_deleted(
        self, *, chat_id: int | None = None, limit: int = 100, since: str | None = None,
        kind: str | None = None, exclude_chats: set[int] | frozenset[int] | None = None,
        exclude_reasons: set[str] | frozenset[str] | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        """Deleted messages across every room, newest first, with the room title.

        *since* filters on **deleted_at** — when the deletion happened, not when
        the message arrived. Filtering on ``created_at`` (as this first did) means
        deleting a month-old message lands outside every digest window, so the one
        case the operator most wants to hear about is the one it drops.

        Ordered deletion-first, falling back to local ``id`` for rows deleted
        before ``deleted_at`` existed. NOT by ``message_id``: ids are per-chat
        counters, so ordering a cross-room list by them interleaves chats
        arbitrarily. Soft-deleted rows are the only record that a message ever
        existed, which is what makes this the answer to "what was deleted".

        ``kind="business"`` keeps only business-chat rows — the deck's own delete
        route marks catalog rows deleted too, and a message the operator deleted
        in a group is not a "business deletion". ``exclude_chats`` drops chats
        (the digest passes the muted set; the browse surfaces do not, because mute
        stops the announcing, not the record). ``until`` (exclusive) bounds the
        window from above, as in :meth:`count_deleted_since`."""
        where, params = _deleted_filters(
            since=since, kind=kind, exclude_chats=exclude_chats, chat_id=chat_id,
            exclude_reasons=exclude_reasons, until=until)
        params.append(max(1, min(500, limit)))
        clauses = [where]
        rows = self._read_all(
            f"""
            SELECT m.*, r.title AS room_title, r.type AS room_type,
                   d.kind AS media_kind, d.mime AS media_mime, d.size AS media_size,
                   d.filename AS media_filename, d.analysis_status AS media_status
            FROM tg_messages m
            LEFT JOIN tg_rooms r ON r.chat_id = m.chat_id
            LEFT JOIN tg_media d ON d.id = m.media_ref
            WHERE {' AND '.join(clauses)}
            ORDER BY m.deleted_at DESC NULLS LAST, m.id DESC
            LIMIT ?
            """,
            tuple(params),
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            d = _message_dict(r)
            d["room_title"] = r["room_title"]
            d["room_type"] = r["room_type"]
            out.append(d)
        return out

    # ── Peer evidence (blocked detection) ─────────────────────

    def record_signal(
        self, chat_id: int, signal: str, *, detail: str | None = None, at: str | None = None
    ) -> None:
        """Upsert one observation: ``first_seen`` sticks, ``seen_count`` grows.

        ``last_seen`` moves forward, so "this has been true since" and "it is still
        true today" are both answerable. A signal observed once and never again is
        still evidence — it just stops being current, which is why nothing deletes
        a row here without :meth:`clear_signals`.
        """
        now = at or _utcnow()
        self._write(
            """
            INSERT INTO tg_peer_signals (chat_id, signal, detail, first_seen, last_seen, seen_count)
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(chat_id, signal) DO UPDATE SET
                last_seen  = excluded.last_seen,
                detail     = COALESCE(excluded.detail, tg_peer_signals.detail),
                seen_count = tg_peer_signals.seen_count + 1
            """,
            (int(chat_id), str(signal), detail, now, now),
        )

    def list_signals(
        self, *, chat_id: int | None = None, limit: int = 500
    ) -> list[dict[str, Any]]:
        """Evidence rows, newest observation first, joined with the room title."""
        where, params = "1 = 1", []
        if chat_id is not None:
            where = "s.chat_id = ?"
            params.append(int(chat_id))
        params.append(max(1, min(2000, int(limit))))
        rows = self._read_all(
            f"""
            SELECT s.*, r.title AS room_title, r.type AS room_type
            FROM tg_peer_signals s
            LEFT JOIN tg_rooms r ON r.chat_id = s.chat_id
            WHERE {where}
            ORDER BY s.last_seen DESC, s.chat_id
            LIMIT ?
            """,
            tuple(params),
        )
        return [dict(r) for r in rows]

    def clear_signals(self, chat_id: int | None = None) -> int:
        """Forget the evidence for one peer (or all of it). Returns rows removed."""
        if chat_id is None:
            cur = self._write("DELETE FROM tg_peer_signals")
        else:
            cur = self._write("DELETE FROM tg_peer_signals WHERE chat_id = ?", (int(chat_id),))
        return int(cur.rowcount or 0)

    # ── Media ─────────────────────────────────────────────────

    def upsert_media(
        self,
        chat_id: int,
        *,
        message_id: int | None = None,
        file_id: str | None = None,
        file_unique_id: str | None = None,
        kind: str | None = None,
        mime: str | None = None,
        size: int | None = None,
        filename: str | None = None,
    ) -> int:
        """Insert (or fetch existing by ``file_unique_id``) a media row; returns its ``id``."""
        if file_unique_id:
            existing = self._read_one(
                "SELECT id FROM tg_media WHERE file_unique_id = ?", (file_unique_id,)
            )
            if existing:
                return int(existing["id"])
        cur = self._write(
            """
            INSERT INTO tg_media
                (chat_id, message_id, file_id, file_unique_id, kind, mime, size, filename)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_unique_id) DO UPDATE SET
                file_id    = COALESCE(excluded.file_id, tg_media.file_id),
                message_id = COALESCE(excluded.message_id, tg_media.message_id)
            """,
            (chat_id, message_id, file_id, file_unique_id, kind, mime, size, filename),
        )
        if cur.lastrowid:
            return int(cur.lastrowid)
        row = self._read_one(
            "SELECT id FROM tg_media WHERE file_unique_id = ?", (file_unique_id,)
        )
        return int(row["id"]) if row else 0

    def get_media(self, media_id: int) -> dict[str, Any] | None:
        row = self._read_one("SELECT * FROM tg_media WHERE id = ?", (media_id,))
        return _media_dict(row) if row else None

    def list_media(self, chat_id: int, *, kind: str | None = None, tag: str | None = None,
                   category: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        clauses = ["chat_id = ?"]
        params: list[Any] = [chat_id]
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if category:
            clauses.append("category = ?")
            params.append(category)
        if tag:
            clauses.append("tags LIKE ?")
            params.append(f'%"{tag}"%')
        params.append(max(1, min(1000, limit)))
        rows = self._read_all(
            f"SELECT * FROM tg_media WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
            tuple(params),
        )
        return [_media_dict(r) for r in rows]

    def pending_media(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM tg_media WHERE analysis_status = 'pending' ORDER BY id ASC LIMIT ?",
            (limit,),
        )
        return [_media_dict(r) for r in rows]

    def set_media_status(self, media_id: int, status: str) -> None:
        self._write("UPDATE tg_media SET analysis_status = ? WHERE id = ?", (status, media_id))

    def set_media_local_path(self, media_id: int, local_path: str) -> None:
        self._write("UPDATE tg_media SET local_path = ? WHERE id = ?", (local_path, media_id))

    def set_analysis(
        self,
        media_id: int,
        *,
        status: str = "done",
        ocr_text: str | None = None,
        transcript: str | None = None,
        ai_description: str | None = None,
        analysis: dict[str, Any] | None = None,
    ) -> None:
        self._write(
            """
            UPDATE tg_media SET
                analysis_status = ?,
                ocr_text       = COALESCE(?, ocr_text),
                transcript     = COALESCE(?, transcript),
                ai_description = COALESCE(?, ai_description),
                analysis_json  = COALESCE(?, analysis_json),
                analyzed_at    = ?
            WHERE id = ?
            """,
            (
                status, ocr_text, transcript, ai_description,
                json.dumps(analysis) if analysis is not None else None,
                _utcnow(), media_id,
            ),
        )
        row = self._read_one("SELECT chat_id, filename FROM tg_media WHERE id = ?", (media_id,))
        if row:
            body = " ".join(p for p in (row["filename"], ocr_text, transcript, ai_description) if p)
            self._index_fts("media", media_id, int(row["chat_id"]), body)

    # ── Search ────────────────────────────────────────────────

    def search(self, q: str, *, chat_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Quick search across messages + media analysis. FTS5 when available."""
        q = (q or "").strip()
        if not q:
            return []
        limit = max(1, min(200, limit))
        if self._has_fts():
            return self._search_fts(q, chat_id, limit)
        return self._search_like(q, chat_id, limit)

    def _search_fts(self, q: str, chat_id: int | None, limit: int) -> list[dict[str, Any]]:
        clauses = ["tg_search MATCH ?"]
        params: list[Any] = [_fts_query(q)]
        if chat_id is not None:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        # Exclude soft-deleted messages: mark_message_deleted sets tg_messages.deleted=1
        # but leaves the FTS row, so without this a deleted message keeps surfacing under
        # the FTS path (the LIKE fallback in _search_like already filters deleted=0). A
        # message's FTS rowid is _fts_rowid('message', id) == id*2 (media is id*2+1), so
        # this can never hide a media hit. Literal subquery — no bind param.
        clauses.append("rowid NOT IN (SELECT id * 2 FROM tg_messages WHERE deleted = 1)")
        params.append(limit)
        try:
            rows = self._read_all(
                f"SELECT ref_kind, ref_id, chat_id, snippet(tg_search, 0, '[', ']', '…', 12) AS snippet "
                f"FROM tg_search WHERE {' AND '.join(clauses)} ORDER BY rank LIMIT ?",
                tuple(params),
            )
        except sqlite3.OperationalError:
            return self._search_like(q, chat_id, limit)
        return [self._hydrate_hit(r["ref_kind"], int(r["ref_id"]), r["snippet"]) for r in rows]

    def _search_like(self, q: str, chat_id: int | None, limit: int) -> list[dict[str, Any]]:
        like = f"%{q}%"
        out: list[dict[str, Any]] = []
        mc = "AND chat_id = ?" if chat_id is not None else ""
        mp: list[Any] = [like]
        if chat_id is not None:
            mp.append(chat_id)
        mp.append(limit)
        for r in self._read_all(
            f"SELECT id FROM tg_messages WHERE text LIKE ? {mc} AND deleted = 0 ORDER BY id DESC LIMIT ?",
            tuple(mp),
        ):
            out.append(self._hydrate_hit("message", int(r["id"]), None))
        dp: list[Any] = [like, like, like]
        dc = "AND chat_id = ?" if chat_id is not None else ""
        if chat_id is not None:
            dp.append(chat_id)
        dp.append(limit)
        for r in self._read_all(
            f"SELECT id FROM tg_media WHERE (ocr_text LIKE ? OR transcript LIKE ? OR ai_description LIKE ?) "
            f"{dc} ORDER BY id DESC LIMIT ?",
            tuple(dp),
        ):
            out.append(self._hydrate_hit("media", int(r["id"]), None))
        return out[:limit]

    def _hydrate_hit(self, ref_kind: str, ref_id: int, snippet: str | None) -> dict[str, Any]:
        if ref_kind == "media":
            m = self.get_media(ref_id) or {}
            return {
                "ref_kind": "media", "ref_id": ref_id, "chat_id": m.get("chat_id"),
                "snippet": snippet or (m.get("ai_description") or m.get("transcript") or m.get("ocr_text") or "")[:200],
                "media": m,
            }
        row = self._read_one("SELECT * FROM tg_messages WHERE id = ?", (ref_id,))
        msg = _message_dict(row) if row else {}
        return {
            "ref_kind": "message", "ref_id": ref_id, "chat_id": msg.get("chat_id"),
            "snippet": snippet or (msg.get("text") or "")[:200],
            "message": msg,
        }


def _deleted_filters(
    *, since: str | None = None, kind: str | None = None,
    exclude_chats: set[int] | frozenset[int] | None = None, chat_id: int | None = None,
    exclude_reasons: set[str] | frozenset[str] | None = None,
    until: str | None = None,
) -> tuple[str, list[Any]]:
    """WHERE clause + params for "deleted rows", shared by the count and the list.

    One builder rather than two copies because the digest shows a number on the
    card (the count) and reveals rows under Show (the list): if the two filters
    ever drift, the card says "3 deleted" and the button shows 2.

    Chat ids are bound as parameters, never formatted in — they arrive from config,
    where `navig config set` stores raw strings."""
    clauses = ["m.deleted = 1"]
    params: list[Any] = []
    if chat_id is not None:
        clauses.append("m.chat_id = ?")
        params.append(chat_id)
    if since:
        clauses.append("m.deleted_at >= ?")
        params.append(since)
    if until:
        # Exclusive, so the next window (which starts at `until`) owns the edge.
        clauses.append("m.deleted_at < ?")
        params.append(until)
    if kind:
        clauses.append("m.kind = ?")
        params.append(kind)
    if exclude_chats:
        ids = sorted(int(c) for c in exclude_chats)
        clauses.append(f"m.chat_id NOT IN ({', '.join('?' for _ in ids)})")
        params.extend(ids)
    if exclude_reasons:
        # NULL = an ordinary deletion, so it must survive a NOT IN (which drops NULLs).
        reasons = sorted(str(r) for r in exclude_reasons)
        clauses.append(
            f"(m.deleted_reason IS NULL OR m.deleted_reason NOT IN "
            f"({', '.join('?' for _ in reasons)}))")
        params.extend(reasons)
    return " AND ".join(clauses), params


# ── Row → dict converters ─────────────────────────────────────


def _b(v: bool | None) -> int | None:
    return None if v is None else (1 if v else 0)


def _room_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "chat_id": row["chat_id"],
        "type": row["type"],
        "title": row["title"],
        "username": row["username"],
        "member_count": row["member_count"],
        "bot_is_admin": _ib(row["bot_is_admin"]),
        "can_post": _ib(row["can_post"]),
        "can_delete": _ib(row["can_delete"]),
        "privacy_ok": _ib(row["privacy_ok"]),
        "last_message_at": row["last_message_at"],
        "last_synced": row["last_synced"],
        "message_count": row["message_count"] if "message_count" in row.keys() else None,
        "media_count": row["media_count"] if "media_count" in row.keys() else None,
        # safe_json_loads: the *_dict mappers run inside `[_room_dict(r) for r in rows]`,
        # so one corrupt blob would take out the whole catalog listing.
        "meta": safe_json_loads(row["meta_json"], {}),
    }


def _message_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Row → message dict.

    ``content`` is DERIVED from the stored payload rather than the payload being
    returned: a non-file message (a location, a poll, a shared story) has no text
    and no media row, so without this it reads back as blank everywhere. The raw
    payload itself stays out — the regular ingest stores the WHOLE Telegram
    message there, which would multiply every list response for one short string.
    ``safe_json_loads`` because one corrupt blob must not take out a listing."""
    keys = row.keys()
    d = {
        "id": row["id"],
        "chat_id": row["chat_id"],
        "message_id": row["message_id"],
        "sender_id": row["sender_id"],
        "sender_name": row["sender_name"],
        "date": row["date"],
        "text": row["text"],
        "reply_to": row["reply_to"],
        "media_ref": row["media_ref"],
        "kind": row["kind"],
        "edited_at": row["edited_at"],
        "deleted": bool(row["deleted"]),
        # NULL for rows deleted before the column existed — "unknown when",
        # which readers must not render as "just now".
        "deleted_at": (row["deleted_at"] if "deleted_at" in row.keys() else None),
        "deleted_reason": (row["deleted_reason"] if "deleted_reason" in keys else None),
    }
    if "raw_json" in keys:
        # True for a deletion of a message NAVIG never saw — no content to show.
        d["tombstone"] = row["raw_json"] == _TOMBSTONE_RAW
        payload = safe_json_loads(row["raw_json"], None)
        if isinstance(payload, dict) and payload.get("content"):
            d["content"] = str(payload["content"])
    if "media_kind" in keys:
        d["media"] = (
            {
                "kind": row["media_kind"],
                "mime": row["media_mime"],
                "size": row["media_size"],
                "filename": row["media_filename"],
                "analysis_status": row["media_status"],
            }
            if row["media_ref"] is not None
            else None
        )
    return d


def _media_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "chat_id": row["chat_id"],
        "message_id": row["message_id"],
        "file_id": row["file_id"],
        "file_unique_id": row["file_unique_id"],
        "kind": row["kind"],
        "mime": row["mime"],
        "size": row["size"],
        "filename": row["filename"],
        "local_path": row["local_path"],
        "analysis_status": row["analysis_status"],
        "ocr_text": row["ocr_text"],
        "transcript": row["transcript"],
        "ai_description": row["ai_description"],
        "analysis": safe_json_loads(row["analysis_json"], None),
        "analyzed_at": row["analyzed_at"],
        "tags": (safe_json_loads(row["tags"], []) if "tags" in row.keys() else []),
        "category": (row["category"] if "category" in row.keys() else None),
    }


def _ib(v: Any) -> bool | None:
    return None if v is None else bool(v)


def _fts_query(q: str) -> str:
    """Turn free text into a safe FTS5 prefix query (avoids operator injection)."""
    import re

    terms = re.findall(r"\w+", q)
    if not terms:
        return '""'
    return " ".join(f'"{t}"*' for t in terms)


# ── Singleton ─────────────────────────────────────────────────

_store: TelegramCatalogStore | None = None


def _default_db_path() -> Path:
    from navig.platform import paths

    return paths.data_dir() / "telegram_catalog.db"


def get_telegram_catalog() -> TelegramCatalogStore:
    """Return the global :class:`TelegramCatalogStore` singleton."""
    global _store
    if _store is None:
        _store = TelegramCatalogStore()
    return _store
