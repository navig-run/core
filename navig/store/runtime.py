"""
RuntimeStore — Consolidated bot stats, daily log, cache, and runtime state.

Merges data from the legacy ``~/.navig/bot/bot_data.db`` (BotStatsStore)
and ``~/.navig/daily_log.db`` (DailyLog) into a single database at
``~/.navig/runtime.db``.

On first open, if legacy databases exist they are auto-migrated and
renamed to ``*.db.migrated``.

Tables:
    command_stats     — aggregate command counters
    command_log       — individual command executions (30-day retention)
    interactions      — daily log entries (30-day retention)
    daily_summaries   — per-day summaries
    reminders         — user reminders
    ai_state          — AI conversation state per user
    cache             — TTL key-value cache (lazy eviction)
    notes             — user notes
    commit_plans      — NAVIG Reflex plan/commit tokens (v5, additive)
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from navig.platform.paths import config_dir
from navig.store.base import BaseStore, _to_utc_iso, _utcnow

logger = logging.getLogger(__name__)


def _runtime_db_path() -> Path:
    return config_dir() / "runtime.db"


def _utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


class RuntimeStore(BaseStore):
    """
    Consolidated runtime data store.

    Usage::

        store = RuntimeStore()
        store.log_command("run", user_id=1, chat_id=1, duration_ms=120, success=True)
        store.add_interaction(role="user", content="Deploy the app")
    """

    SCHEMA_VERSION = 5
    PRAGMAS = {"cache_size": -8000}  # 8 MB

    def __init__(self, db_path: Path | None = None):
        super().__init__(db_path or _runtime_db_path())
        self._mem_cache: dict[str, dict[str, Any]] = {}
        # Auto-migrate legacy databases
        self._auto_migrate_legacy()

    # ── Schema ────────────────────────────────────────────────

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            -- Command usage statistics
            CREATE TABLE IF NOT EXISTS command_stats (
                command         TEXT PRIMARY KEY,
                count           INTEGER DEFAULT 0,
                last_used       TEXT,
                total_duration_ms INTEGER DEFAULT 0,
                error_count     INTEGER DEFAULT 0
            );

            -- Individual command log
            CREATE TABLE IF NOT EXISTS command_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                command     TEXT NOT NULL,
                user_id     INTEGER,
                chat_id     INTEGER,
                duration_ms INTEGER,
                success     INTEGER,
                error_message TEXT,
                executed_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );
            CREATE INDEX IF NOT EXISTS idx_cmdlog_command
                ON command_log (command, executed_at DESC);
            CREATE INDEX IF NOT EXISTS idx_cmdlog_time
                ON command_log (executed_at DESC);
            -- Covering index for time-series dashboard
            CREATE INDEX IF NOT EXISTS idx_cmdlog_covering
                ON command_log (executed_at DESC, command, success);

            -- Interactions / daily log
            CREATE TABLE IF NOT EXISTS interactions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp   TEXT NOT NULL,
                date        TEXT NOT NULL,
                session_id  TEXT,
                role        TEXT NOT NULL,
                content     TEXT NOT NULL,
                channel     TEXT,
                server      TEXT,
                command     TEXT,
                metadata    TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_interactions_date
                ON interactions (date);
            CREATE INDEX IF NOT EXISTS idx_interactions_session
                ON interactions (session_id, timestamp DESC);

            -- Daily summaries
            CREATE TABLE IF NOT EXISTS daily_summaries (
                date        TEXT PRIMARY KEY,
                summary     TEXT NOT NULL,
                entry_count INTEGER,
                topics      TEXT,
                created_at  TEXT NOT NULL
            );

            -- Reminders
            CREATE TABLE IF NOT EXISTS reminders (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                chat_id     INTEGER NOT NULL,
                message     TEXT NOT NULL,
                remind_at   TEXT NOT NULL,
                created_at  TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                completed   INTEGER DEFAULT 0,
                retry_count INTEGER DEFAULT 0,
                failed_at   TEXT,
                -- v3: deliver into a Telegram Business chat (its business_connection_id)
                -- instead of a plain chat; NULL = the ordinary send path.
                bcid        TEXT,
                -- v3: which process is delivering this row right now. See claim_reminder.
                claimed_at  TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_reminders_due
                ON reminders (remind_at) WHERE completed = 0;
            CREATE INDEX IF NOT EXISTS idx_reminders_user
                ON reminders (user_id);

            -- AI conversation state
            CREATE TABLE IF NOT EXISTS ai_state (
                user_id         INTEGER PRIMARY KEY,
                chat_id         INTEGER,
                mode            TEXT,
                persona         TEXT,
                started_at      TEXT,
                context         TEXT,
                last_active_at  TEXT,
                -- 1 = the user CHOSE this persona (switch_persona). 0 = it was only
                -- ever written as a side effect of an unrelated AI-state update.
                persona_explicit INTEGER DEFAULT 0
            );

            -- TTL cache
            CREATE TABLE IF NOT EXISTS cache (
                key         TEXT PRIMARY KEY,
                value       TEXT,
                expires_at  TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_cache_expires
                ON cache (expires_at);

            -- User notes
            CREATE TABLE IF NOT EXISTS notes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                chat_id     INTEGER NOT NULL,
                text        TEXT NOT NULL,
                created_at  TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );
            CREATE INDEX IF NOT EXISTS idx_notes_user
                ON notes (user_id);

            -- v5: NAVIG Reflex plan/commit tokens (the idempotency key for one action).
            -- plan_json/result_json are the Answer envelope, stored so a replay returns the
            -- SAME result instead of firing the action twice. expires_at is the canonical
            -- '…Z' shape so it string-compares against the clock like every other TTL here.
            CREATE TABLE IF NOT EXISTS commit_plans (
                token        TEXT PRIMARY KEY,
                created_at   TEXT NOT NULL,
                expires_at   TEXT NOT NULL,
                state        TEXT NOT NULL DEFAULT 'pending',
                tool         TEXT,
                profile      TEXT,
                destructive  INTEGER DEFAULT 0,
                plan_json    TEXT,
                result_json  TEXT,
                executed_at  TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_commit_plans_expires
                ON commit_plans (expires_at);
        """
        )

    def _migrate(self, conn: sqlite3.Connection, from_version: int, to_version: int) -> None:
        # AUDIT DECISION:
        # Is this the correct implementation? Yes — migration steps are dispatched
        # incrementally and missing steps fail fast.
        # Does it break any existing callers? No — existing deployments run with matched versions.
        # Is there a simpler alternative? Yes, but a no-op migration can corrupt expectations.
        if from_version >= to_version:
            return

        for version in range(from_version, to_version):
            step_name = f"_migrate_v{version}_to_v{version + 1}"
            step = getattr(self, step_name, None)
            if not callable(step):
                raise RuntimeError(
                    f"RuntimeStore migration path missing: {version} -> {version + 1}. "
                    f"Implement {step_name}() before upgrading schema version."
                )
            step(conn)

    # ── Schema migrations ──────────────────────────────────────

    def _migrate_v1_to_v2(self, conn: sqlite3.Connection) -> None:
        """Add retry_count/failed_at to reminders; add last_active_at to ai_state."""
        safe_alters = [
            "ALTER TABLE reminders ADD COLUMN retry_count INTEGER DEFAULT 0",
            "ALTER TABLE reminders ADD COLUMN failed_at TEXT",
            "ALTER TABLE ai_state ADD COLUMN last_active_at TEXT",
        ]
        for sql in safe_alters:
            try:
                conn.execute(sql)
            except sqlite3.OperationalError:
                pass  # column already exists on this deployment

    def _migrate_v2_to_v3(self, conn: sqlite3.Connection) -> None:
        """Add the business-chat target and the delivery claim. Each ALTER guarded:
        `_create_schema` runs first, so on an opened database the columns may exist."""
        for sql in (
            "ALTER TABLE reminders ADD COLUMN bcid TEXT",
            "ALTER TABLE reminders ADD COLUMN claimed_at TEXT",
        ):
            try:
                conn.execute(sql)
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise

    def _migrate_v3_to_v4(self, conn: sqlite3.Connection) -> None:
        """Add ai_state.persona_explicit; un-invent the incidental "assistant" persona.

        Every unrelated AI-state write (continuation pause, auto-reply toggles…)
        used to save ``state.get("persona") or "assistant"``, so users who never
        picked a persona ended up on "assistant" instead of the NAVIG default.
        Those rows carry no explicit choice, so they go back to "default". The
        schema-version marker makes this run exactly once.
        """
        try:
            conn.execute("ALTER TABLE ai_state ADD COLUMN persona_explicit INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass  # column already exists on this deployment
        self._reset_incidental_assistant_persona(conn)

    @staticmethod
    def _reset_incidental_assistant_persona(conn: sqlite3.Connection) -> int:
        """``persona='assistant'`` with no explicit choice → ``'default'``. Idempotent."""
        cur = conn.execute(
            "UPDATE ai_state SET persona = 'default' "
            "WHERE persona = 'assistant' AND COALESCE(persona_explicit, 0) = 0"
        )
        changed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        if changed:
            logger.info(
                "Reset %d incidental 'assistant' persona(s) to the NAVIG default "
                "(never explicitly chosen)",
                changed,
            )
        return changed

    def _migrate_v4_to_v5(self, conn: sqlite3.Connection) -> None:
        """Add ``commit_plans`` — the NAVIG Reflex's plan/commit token table.

        Additive and idempotent, following ``board.py``'s v5→v6 precedent: the table is
        created by ``_create_schema`` (``IF NOT EXISTS``) on every open, so an existing
        v4 database only needs this step to record that the schema moved; there is no
        data to rewrite and nothing to backfill.
        """
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS commit_plans (
                token        TEXT PRIMARY KEY,
                created_at   TEXT NOT NULL,
                expires_at   TEXT NOT NULL,
                state        TEXT NOT NULL DEFAULT 'pending',
                tool         TEXT,
                profile      TEXT,
                destructive  INTEGER DEFAULT 0,
                plan_json    TEXT,
                result_json  TEXT,
                executed_at  TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_commit_plans_expires ON commit_plans (expires_at)"
        )

    # ── Legacy migration ──────────────────────────────────────

    def _auto_migrate_legacy(self) -> None:
        """One-time migration from legacy bot_data.db + daily_log.db."""
        navig_dir = self.db_path.parent

        legacy_bot = navig_dir / "bot" / "bot_data.db"
        legacy_daily = navig_dir / "daily_log.db"

        if legacy_bot.exists() and not legacy_bot.with_suffix(".db.migrated").exists():
            try:
                self._copy_tables_from(
                    legacy_bot,
                    [
                        "command_stats",
                        "command_log",
                        "reminders",
                        "ai_state",
                        "cache",
                        "notes",
                    ],
                )
                legacy_bot.rename(legacy_bot.with_suffix(".db.migrated"))
                logger.info("Migrated bot_data.db → runtime.db")
            except Exception as exc:
                logger.warning("Legacy bot_data.db migration failed: %s", exc)

        if legacy_daily.exists() and not legacy_daily.with_suffix(".db.migrated").exists():
            try:
                self._copy_tables_from(
                    legacy_daily,
                    ["interactions", "daily_summaries"],
                )
                legacy_daily.rename(legacy_daily.with_suffix(".db.migrated"))
                logger.info("Migrated daily_log.db → runtime.db")
            except Exception as exc:
                logger.warning("Legacy daily_log.db migration failed: %s", exc)

    def _copy_tables_from(self, source_db: Path, tables: list[str]) -> None:
        """Copy rows from *source_db* into this store's matching tables."""
        src = sqlite3.connect(str(source_db))
        src.row_factory = sqlite3.Row
        conn = self._get_conn()

        try:
            for table in tables:
                # Check table exists in source
                exists = src.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                if not exists:
                    continue

                rows = src.execute(f"SELECT * FROM {table}").fetchall()  # noqa: S608
                if not rows:
                    continue

                columns = rows[0].keys()
                # Filter to columns that exist in our schema
                our_cols_row = conn.execute(f"PRAGMA table_info({table})").fetchall()
                our_cols = {r["name"] for r in our_cols_row}
                shared_cols = [c for c in columns if c in our_cols]

                if not shared_cols:
                    continue

                cols_str = ", ".join(shared_cols)
                placeholders = ", ".join("?" * len(shared_cols))

                with self._lock:
                    with conn:
                        for row in rows:
                            try:
                                conn.execute(
                                    f"INSERT OR IGNORE INTO {table} ({cols_str}) VALUES ({placeholders})",  # noqa: S608
                                    tuple(row[c] for c in shared_cols),
                                )
                            except sqlite3.IntegrityError:
                                pass  # duplicate row; skip
                        if table == "ai_state":
                            # Legacy rows predate persona_explicit — same reset as v3→v4.
                            self._reset_incidental_assistant_persona(conn)
        finally:
            src.close()

    # ── Command Stats ─────────────────────────────────────────

    def log_command(
        self,
        command: str,
        user_id: int = 0,
        chat_id: int = 0,
        duration_ms: int = 0,
        success: bool = True,
        error_message: str | None = None,
    ) -> None:
        """Log a command execution and update aggregate stats."""
        now = _utcnow()
        with self._lock:
            conn = self._get_conn()
            with conn:
                conn.execute(
                    """
                    INSERT INTO command_log
                        (command, user_id, chat_id, duration_ms, success, error_message, executed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        command,
                        user_id,
                        chat_id,
                        duration_ms,
                        1 if success else 0,
                        error_message,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO command_stats (command, count, last_used, total_duration_ms, error_count)
                    VALUES (?, 1, ?, ?, ?)
                    ON CONFLICT(command) DO UPDATE SET
                        count = count + 1,
                        last_used = excluded.last_used,
                        total_duration_ms = total_duration_ms + excluded.total_duration_ms,
                        error_count = error_count + excluded.error_count
                    """,
                    (command, now, duration_ms, 0 if success else 1),
                )

    def get_stats_summary(self) -> dict[str, Any]:
        """Aggregate command statistics."""
        conn = self._get_conn()
        today_start = _utc_now_dt().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()

        commands_today = conn.execute(
            "SELECT COUNT(*) FROM command_log WHERE executed_at >= ?",
            (today_start,),
        ).fetchone()[0]

        total_row = conn.execute("SELECT SUM(count) FROM command_stats").fetchone()
        total_commands = total_row[0] or 0

        errors_today = conn.execute(
            "SELECT COUNT(*) FROM command_log WHERE executed_at >= ? AND success = 0",
            (today_start,),
        ).fetchone()[0]

        top_commands = conn.execute(
            "SELECT command, count FROM command_stats ORDER BY count DESC LIMIT 5"
        ).fetchall()

        active_reminders = conn.execute(
            "SELECT COUNT(*) FROM reminders WHERE completed = 0 AND remind_at > ?",
            (_utcnow(),),
        ).fetchone()[0]

        return {
            "commands_today": commands_today,
            "total_commands": total_commands,
            "errors_today": errors_today,
            "top_commands": [(r["command"], r["count"]) for r in top_commands],
            "active_reminders": active_reminders,
        }

    def get_command_stats(self) -> list[dict[str, Any]]:
        """Per-command statistics."""
        rows = self._read_all(
            "SELECT command, count, last_used, total_duration_ms, error_count "
            "FROM command_stats ORDER BY count DESC"
        )
        return [
            {
                "command": r["command"],
                "count": r["count"],
                "last_used": r["last_used"],
                "avg_duration_ms": (r["total_duration_ms"] / r["count"] if r["count"] else 0),
                "error_count": r["error_count"],
            }
            for r in rows
        ]

    # ── Interactions / Daily Log ──────────────────────────────

    def add_interaction(
        self,
        role: str,
        content: str,
        channel: str | None = None,
        server: str | None = None,
        command: str | None = None,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        """Add a daily-log interaction entry."""
        now = _utc_now_dt()
        cursor = self._write(
            """
            INSERT INTO interactions
                (timestamp, date, session_id, role, content, channel, server, command, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now.isoformat(),
                now.strftime("%Y-%m-%d"),
                session_id,
                role,
                content,
                channel,
                server,
                command,
                json.dumps(metadata) if metadata else None,
            ),
        )
        return cursor.lastrowid  # type: ignore[return-value]

    def get_recent_interactions(self, hours: int = 24, limit: int = 50) -> list[dict[str, Any]]:
        """Recent interaction entries."""
        cutoff = (_utc_now_dt() - timedelta(hours=hours)).isoformat()
        rows = self._read_all(
            """
            SELECT * FROM interactions
            WHERE timestamp > ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (cutoff, limit),
        )
        return [dict(r) for r in rows]

    def get_interactions_for_date(self, date: str) -> list[dict[str, Any]]:
        """Entries for a specific date (YYYY-MM-DD)."""
        rows = self._read_all(
            "SELECT * FROM interactions WHERE date = ? ORDER BY timestamp ASC",
            (date,),
        )
        return [dict(r) for r in rows]

    def save_daily_summary(
        self,
        date: str,
        summary: str,
        entry_count: int = 0,
        topics: str | None = None,
    ) -> None:
        """Save or replace a daily summary."""
        self._write(
            """
            INSERT OR REPLACE INTO daily_summaries (date, summary, entry_count, topics, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (date, summary, entry_count, topics, _utcnow()),
        )

    # ── Reminders ─────────────────────────────────────────────

    def create_reminder(
        self,
        user_id: int,
        chat_id: int,
        message: str,
        remind_at: datetime,
        *,
        bcid: str | None = None,
    ) -> int:
        """Create a reminder. Returns the row id.

        ``bcid`` (a Telegram business_connection_id) makes the poller deliver into that
        Business chat rather than a plain chat.

        ``remind_at`` is normalized to the canonical UTC ``…Z`` string via :func:`_to_utc_iso`
        so it sorts correctly against ``_utcnow()`` (the readers use a plain string compare). A
        NAIVE datetime is treated as server-local and converted to UTC — passing a naive local
        wall-clock time (e.g. ``datetime.now()``) used to be stored as-if-UTC and fired off by
        the server's UTC offset.
        """
        cursor = self._write(
            """
            INSERT INTO reminders (user_id, chat_id, message, remind_at, created_at, bcid)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, chat_id, message, _to_utc_iso(remind_at), _utcnow(), bcid or None),
        )
        return cursor.lastrowid  # type: ignore[return-value]

    def get_due_reminders(self) -> list[dict[str, Any]]:
        """Reminders whose time has come."""
        rows = self._read_all(
            "SELECT * FROM reminders WHERE completed = 0 AND remind_at <= ? ORDER BY remind_at",
            (_utcnow(),),
        )
        return [dict(r) for r in rows]

    def get_user_reminders(self, user_id: int, limit: int = 20) -> list[dict[str, Any]]:
        """Active reminders for a user, soonest first."""
        rows = self._read_all(
            """
            SELECT * FROM reminders
            WHERE user_id = ? AND completed = 0 AND remind_at > ?
            ORDER BY remind_at LIMIT ?
            """,
            (user_id, _utcnow(), max(1, int(limit))),
        )
        return [dict(r) for r in rows]

    def get_reminder(self, reminder_id: int) -> dict[str, Any] | None:
        row = self._read_one("SELECT * FROM reminders WHERE id = ?", (int(reminder_id),))
        return dict(row) if row else None

    def list_upcoming(self, limit: int = 50) -> list[dict[str, Any]]:
        """Every pending reminder, any user, soonest first — the Planner's view."""
        rows = self._read_all(
            "SELECT * FROM reminders WHERE completed = 0 AND remind_at > ?"
            " ORDER BY remind_at LIMIT ?",
            (_utcnow(), max(1, int(limit))),
        )
        return [dict(r) for r in rows]

    def claim_reminder(self, reminder_id: int, *, stale_seconds: int = 300) -> bool:
        """Take the right to deliver this row. True for exactly ONE caller.

        Two gateway processes poll the same table. Without a claim both read a due row
        before either marks it complete, and the ping goes out twice — tolerable in
        the operator's own DM, not in a client's Business chat. A claim older than
        ``stale_seconds`` belongs to a process that died mid-send and may be retaken.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=stale_seconds)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )[:-3] + "Z"
        cursor = self._write(
            "UPDATE reminders SET claimed_at = ?"
            " WHERE id = ? AND completed = 0 AND (claimed_at IS NULL OR claimed_at < ?)",
            (_utcnow(), reminder_id, cutoff),
        )
        return cursor.rowcount == 1

    def complete_reminder(self, reminder_id: int) -> None:
        self._write("UPDATE reminders SET completed = 1 WHERE id = ?", (reminder_id,))

    def acknowledge_reminder(self, reminder_id: int) -> None:
        """The operator pressed Done: close the row for good (see ``is_delivered``)."""
        self._write(
            "UPDATE reminders SET completed = 1, claimed_at = NULL WHERE id = ?", (reminder_id,)
        )

    @staticmethod
    def is_delivered(row: dict[str, Any]) -> bool:
        """Closed by its delivery, not yet answered by the operator.

        A delivered row keeps the poller's claim; Done clears it, and a failed or
        never-sent row has ``failed_at`` or no claim at all.
        """
        return bool(
            int(row.get("completed") or 0) and row.get("claimed_at") and not row.get("failed_at")
        )

    def snooze_reminder(
        self, reminder_id: int, *, seconds: int = 3600, reopen_delivered: bool = False
    ) -> str | None:
        """Push one pending reminder *seconds* into the future; returns its new ISO time.

        The "+1 h" button on a ping had no counterpart in the store: the only way to
        move a reminder was to create a new row, which left the original to fire again.
        The bookkeeping is rewound with it — a snoozed row is a fresh delivery, so a
        stale claim (a poller that died mid-send) and the retry counter must not carry
        over, or the retry bound would eat the snooze.
        """
        row = self.get_reminder(reminder_id)
        if not row:
            return None
        if int(row.get("completed") or 0) and not (reopen_delivered and self.is_delivered(row)):
            return None
        when = datetime.now(timezone.utc) + timedelta(seconds=max(60, int(seconds)))
        stamp = _to_utc_iso(when)
        self._write(
            "UPDATE reminders SET remind_at = ?, completed = 0, claimed_at = NULL,"
            " retry_count = 0 WHERE id = ?",
            (stamp, int(reminder_id)),
        )
        return stamp

    def increment_reminder_retry(self, reminder_id: int, reschedule_seconds: int = 60) -> None:
        """Increment retry_count and push remind_at forward by *reschedule_seconds*.

        ``remind_at`` MUST be written in the same ISO-8601 'T'/'Z' shape the rest of the
        lifecycle uses (``create_reminder`` → ``_to_utc_iso()``; the readers compare against
        ``_utcnow()``). SQLite's ``datetime('now', …)`` returns a *space-separated*,
        Z-less string ("2026-07-19 15:31:00"); since ``remind_at`` comparisons are plain
        string compares, at column 10 that space (0x20) sorts *before* the readers' 'T'
        (0x54), so a freshly-rescheduled reminder looked ``<= now`` (due immediately) —
        the backoff was ignored, retries fired every poll tick, and a transient failure
        burned all retries in seconds and dropped the reminder. strftime keeps the shape
        homogeneous.
        """
        self._write(
            """
            UPDATE reminders
            SET retry_count = retry_count + 1,
                remind_at   = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ? || ' seconds'),
                claimed_at  = NULL
            WHERE id = ?
            """,
            (str(reschedule_seconds), reminder_id),
        )

    def fail_reminder(self, reminder_id: int) -> None:
        """Mark a reminder as permanently failed (stops retrying)."""
        self._write(
            "UPDATE reminders SET completed = 1, failed_at = ? WHERE id = ?",
            (_utcnow(), reminder_id),
        )

    def cancel_reminder(self, reminder_id: int, user_id: int) -> bool:
        cursor = self._write(
            "DELETE FROM reminders WHERE id = ? AND user_id = ?",
            (reminder_id, user_id),
        )
        return cursor.rowcount > 0

    # ── AI State ──────────────────────────────────────────────

    def get_ai_state(self, user_id: int) -> dict[str, Any] | None:
        row = self._read_one("SELECT * FROM ai_state WHERE user_id = ?", (user_id,))
        if not row:
            return None
        keys = row.keys()
        state: dict[str, Any] = {
            "user_id": row["user_id"],
            "chat_id": row["chat_id"],
            "mode": row["mode"],
            "persona": row["persona"],
            "persona_explicit": bool(row["persona_explicit"])
            if "persona_explicit" in keys
            else False,
            "started_at": row["started_at"],
            "context": json.loads(row["context"]) if row["context"] else None,
            "last_active_at": row["last_active_at"] if "last_active_at" in keys else None,
            "session_expired": False,
        }
        if state["mode"] == "active" and state["last_active_at"]:
            try:
                last_active = datetime.fromisoformat(state["last_active_at"].rstrip("Z")).replace(
                    tzinfo=timezone.utc
                )
                age_hours = (_utc_now_dt() - last_active).total_seconds() / 3600
                if age_hours >= 24:
                    self._write(
                        "UPDATE ai_state SET mode = 'inactive' WHERE user_id = ?",
                        (user_id,),
                    )
                    state["mode"] = "inactive"
                    state["session_expired"] = True
            except Exception:
                pass  # parse failure is non-critical; leave state unchanged
        return state

    def set_ai_state(
        self,
        user_id: int,
        chat_id: int,
        mode: str,
        persona: str | None = None,
        context: dict | None = None,
        persona_explicit: bool | None = None,
    ) -> None:
        """Upsert a user's AI state.

        ``persona=None`` keeps the stored persona (an unrelated mode/context update
        must never change who the agent is), and ``persona_explicit=None`` keeps the
        stored "the user chose this" flag. Only :func:`navig.personas.store.set_active_persona`
        records an explicit choice.
        """
        now = _utcnow()
        explicit = None if persona_explicit is None else int(bool(persona_explicit))
        self._write(
            """
            INSERT INTO ai_state
                (user_id, chat_id, mode, persona, started_at, context, last_active_at,
                 persona_explicit)
            VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0))
            ON CONFLICT(user_id) DO UPDATE SET
                chat_id        = excluded.chat_id,
                mode           = excluded.mode,
                persona        = COALESCE(?, ai_state.persona),
                persona_explicit = COALESCE(?, ai_state.persona_explicit),
                started_at     = CASE
                    WHEN excluded.mode = 'active' AND ai_state.mode != 'active'
                    THEN excluded.started_at ELSE ai_state.started_at END,
                context        = excluded.context,
                last_active_at = excluded.last_active_at
            """,
            (
                user_id,
                chat_id,
                mode,
                persona,
                now,
                json.dumps(context) if context else None,
                now,  # always touch last_active_at on every set_ai_state call
                explicit,
                persona,
                explicit,
            ),
        )

    def clear_ai_state(self, user_id: int) -> None:
        self._write(
            "UPDATE ai_state SET mode = 'inactive', context = NULL WHERE user_id = ?",
            (user_id,),
        )

    # ── Cache ─────────────────────────────────────────────────

    def cache_get(self, key: str) -> Any | None:
        """Get cached value if not expired. Checks in-memory first."""
        if key in self._mem_cache:
            cached = self._mem_cache[key]
            if cached["expires_at"] > _utcnow():
                return cached["value"]
            del self._mem_cache[key]

        row = self._read_one("SELECT value, expires_at FROM cache WHERE key = ?", (key,))
        if not row:
            return None

        if row["expires_at"] and row["expires_at"] <= _utcnow():
            self._write("DELETE FROM cache WHERE key = ?", (key,))
            return None

        value = json.loads(row["value"])
        self._mem_cache[key] = {
            "value": value,
            "expires_at": row["expires_at"],
        }
        return value

    def cache_set(self, key: str, value: Any, ttl_seconds: int = 60) -> None:
        # Canonical '…Z' (via _to_utc_iso) so it string-compares homogeneously against the
        # _utcnow() the reads use — `.isoformat()` writes '+00:00', which sorts differently
        # from '…Z' at the sub-second boundary (short-TTL cache rows self-heal to the new shape).
        expires_at = _to_utc_iso(_utc_now_dt() + timedelta(seconds=ttl_seconds))
        value_json = json.dumps(value)
        self._mem_cache[key] = {"value": value, "expires_at": expires_at}
        self._write(
            """
            INSERT INTO cache (key, value, expires_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, expires_at = excluded.expires_at
            """,
            (key, value_json, expires_at),
        )

    def cache_delete(self, key: str) -> None:
        self._mem_cache.pop(key, None)
        self._write("DELETE FROM cache WHERE key = ?", (key,))

    def cache_clear_expired(self) -> int:
        """Purge expired cache entries. Returns count deleted."""
        now = _utcnow()
        self._mem_cache = {k: v for k, v in self._mem_cache.items() if v["expires_at"] > now}
        cursor = self._write("DELETE FROM cache WHERE expires_at <= ?", (now,))
        return cursor.rowcount

    # ── Notes ─────────────────────────────────────────────────

    def save_note(self, user_id: int, chat_id: int, text: str) -> int:
        cursor = self._write(
            "INSERT INTO notes (user_id, chat_id, text, created_at) VALUES (?, ?, ?, ?)",
            (user_id, chat_id, text, _utcnow()),
        )
        return cursor.lastrowid  # type: ignore[return-value]

    def get_user_notes(self, user_id: int, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT id, text, created_at FROM notes WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        )
        return [dict(r) for r in rows]

    def delete_note(self, note_id: int, user_id: int) -> bool:
        cursor = self._write(
            "DELETE FROM notes WHERE id = ? AND user_id = ?",
            (note_id, user_id),
        )
        return cursor.rowcount > 0

    # ── Retention / Maintenance ───────────────────────────────

    def get_task_last_run(self, task_name: str) -> str | None:
        """Return the last-run date string (YYYY-MM-DD) for a scheduled task, or None."""
        return self.cache_get(f"sched:{task_name}:last_run")  # type: ignore[return-value]

    def set_task_last_run(self, task_name: str, date_str: str) -> None:
        """Persist the last-run date for a scheduled task with a 48-hour TTL."""
        self.cache_set(f"sched:{task_name}:last_run", date_str, ttl_seconds=48 * 3600)

    def prune(self, command_log_days: int = 30, interaction_days: int = 30) -> dict[str, int]:
        """Purge old data. Returns counts deleted.

        Same ISO-shape threshold rule as ``increment_reminder_retry`` (see its note): the
        columns are stored 'T'/'Z' (``strftime`` DEFAULT / ``isoformat()``), so a
        ``datetime('now', …)`` cutoff mis-compared here too. Here the direction was
        *safe* — a boundary-date row sorts greater, so ``<`` under-deleted (kept rows up
        to a day longer) and never dropped one it should keep — but strftime makes the
        retention cutoff exact and keeps every threshold in this store homogeneous.
        """
        deleted = {}
        deleted["command_log"] = self._write(
            "DELETE FROM command_log "
            "WHERE executed_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ? || ' days')",
            (str(-command_log_days),),
        ).rowcount
        deleted["interactions"] = self._write(
            "DELETE FROM interactions "
            "WHERE timestamp < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ? || ' days')",
            (str(-interaction_days),),
        ).rowcount
        deleted["cache"] = self.cache_clear_expired()
        deleted["reminders"] = self._write(
            "DELETE FROM reminders WHERE completed = 1 "
            "AND remind_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-30 days')",
            (),
        ).rowcount
        return deleted

    def get_full_stats(self) -> dict[str, Any]:
        """Overall runtime store statistics."""
        conn = self._get_conn()
        stats: dict[str, Any] = {}

        for table in [
            "command_stats",
            "command_log",
            "interactions",
            "daily_summaries",
            "reminders",
            "ai_state",
            "cache",
            "notes",
        ]:
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()  # noqa: S608
            stats[f"{table}_count"] = row[0] if row else 0

        db_size = self.db_path.stat().st_size if self.db_path.exists() else 0
        stats["db_size_bytes"] = db_size
        stats["db_size_mb"] = round(db_size / 1024 / 1024, 2)

        return stats


# ── Module-level singleton ────────────────────────────────────

_store: RuntimeStore | None = None


def get_runtime_store(db_path: Path | None = None) -> RuntimeStore:
    """Get or create the global RuntimeStore instance.

    The cache is keyed by the database it points at: the caller that runs FIRST must not pin
    the store for the whole process. When the data directory is redirected — a test's isolated
    ``NAVIG_DATA_DIR``, a per-project store — the cached store stayed bound to the first path,
    and once that path was gone the reopened database had no schema ("no such table: ai_state",
    measured 2026-10-30 in the Telegram suite). A changed path now gets a fresh store.
    """
    global _store
    target = Path(db_path) if db_path is not None else _runtime_db_path()
    if _store is None or _store.db_path != target:
        _store = RuntimeStore(db_path)
    return _store
