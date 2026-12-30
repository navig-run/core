"""
AuditStore — Unified audit log for all NAVIG operations.

Consolidates the PG ``navig_audit`` table and the vault ``audit_log``
into a single, local-first SQLite database at ``~/.navig/audit.db``.

Features:
- Append-only event log with structured JSON details
- Partial index on failures for fast error dashboards
- Keyset pagination (no OFFSET)
- Retention: rows past ``retention.audit_days`` (default 90) move to a compressed archive
  (:meth:`AuditStore.archive_older_than`, run by :mod:`navig.agent.retention`)
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from navig.platform.paths import config_dir
from navig.store.base import BaseStore, _to_utc_iso, _utcnow

logger = logging.getLogger(__name__)

# ── Default path ──────────────────────────────────────────────

_DEFAULT_PATH: Path | None = None

def _audit_db_path() -> Path:
    """Default audit.db location."""
    return config_dir() / "audit.db"

class AuditStore(BaseStore):
    """
    Append-only audit event store.

    Usage::

        store = AuditStore()
        store.log_event(action="command.run", actor="user", target="host:prod",
                        details={"cmd": "ls -la"}, channel="cli")
        events = store.query_events(action="command.run", limit=50)
    """

    SCHEMA_VERSION = 1
    PRAGMAS = {"cache_size": -4000}  # 4 MB — append-heavy, rarely read

    def __init__(self, db_path: Path | None = None):
        super().__init__(db_path or _audit_db_path())

    # ── Schema ────────────────────────────────────────────────

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                action      TEXT NOT NULL,
                actor       TEXT NOT NULL DEFAULT 'navig',
                target      TEXT,
                details     TEXT DEFAULT '{}',
                channel     TEXT,
                host        TEXT,
                session_id  TEXT,
                status      TEXT DEFAULT 'success',
                duration_ms INTEGER
            );

            -- Time-range scans
            CREATE INDEX IF NOT EXISTS idx_audit_timestamp
                ON audit_events (timestamp DESC);
            -- Action filtering
            CREATE INDEX IF NOT EXISTS idx_audit_action
                ON audit_events (action, timestamp DESC);
            -- Actor filtering
            CREATE INDEX IF NOT EXISTS idx_audit_actor
                ON audit_events (actor, timestamp DESC);
            -- Host filtering
            CREATE INDEX IF NOT EXISTS idx_audit_host
                ON audit_events (host, timestamp DESC);
            -- Fast error dashboard (partial index)
            CREATE INDEX IF NOT EXISTS idx_audit_failures
                ON audit_events (timestamp DESC) WHERE status != 'success';
            -- Covering index for common dashboard query
            CREATE INDEX IF NOT EXISTS idx_audit_covering
                ON audit_events (action, timestamp DESC, status, actor);
        """
        )

    def _migrate(
        self, conn: sqlite3.Connection, from_version: int, to_version: int
    ) -> None:
        # AUDIT DECISION:
        # Is this the correct implementation? Yes — explicit step dispatch performs
        # incremental migrations and fails fast when a required step is undefined.
        # Does it break any existing callers? No — current schema versions are equal in normal flows.
        # Is there a simpler alternative? Yes, but silent no-op migration masks data risks.
        if from_version >= to_version:
            return

        for version in range(from_version, to_version):
            step_name = f"_migrate_v{version}_to_v{version + 1}"
            step = getattr(self, step_name, None)
            if not callable(step):
                raise RuntimeError(
                    f"AuditStore migration path missing: {version} -> {version + 1}. "
                    f"Implement {step_name}() before upgrading schema version."
                )
            step(conn)

    # ── Write ─────────────────────────────────────────────────

    def log_event(
        self,
        action: str,
        actor: str = "navig",
        target: str | None = None,
        details: dict[str, Any] | None = None,
        channel: str | None = None,
        host: str | None = None,
        session_id: str | None = None,
        status: str = "success",
        duration_ms: int | None = None,
    ) -> int:
        """
        Record a single audit event. Returns the row id.
        """
        cursor = self._write(
            """
            INSERT INTO audit_events
                (timestamp, action, actor, target, details, channel, host, session_id, status, duration_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _utcnow(),
                action,
                actor,
                target,
                json.dumps(details) if details else "{}",
                channel,
                host,
                session_id,
                status,
                duration_ms,
            ),
        )

        # Best-effort PG mirror
        try:
            from navig.store.pg_mirror import get_pg_mirror

            mirror = get_pg_mirror()
            if mirror.enabled:
                mirror.emit(
                    "navig_audit",
                    "INSERT",
                    {
                        # Stable per event, so a retried flush cannot duplicate it.
                        "event_uuid": str(uuid.uuid4()),
                        "action": action,
                        "actor": actor,
                        "target": target,
                        "details": details or {},
                        "channel": channel,
                        "host": host,
                        "session_id": session_id,
                        "status": status,
                        "duration_ms": duration_ms,
                    },
                )
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        return cursor.lastrowid  # type: ignore[return-value]

    def log_events_batch(self, events: list[dict[str, Any]]) -> int:
        """
        Batch-insert multiple events in a single transaction.

        Each dict should have keys: action, actor, target, details, channel,
        host, session_id, status, duration_ms (all optional except action).
        """
        now = _utcnow()
        params = [
            (
                now,
                e["action"],
                e.get("actor", "navig"),
                e.get("target"),
                json.dumps(e.get("details", {})),
                e.get("channel"),
                e.get("host"),
                e.get("session_id"),
                e.get("status", "success"),
                e.get("duration_ms"),
            )
            for e in events
        ]
        return self._write_many(
            """
            INSERT INTO audit_events
                (timestamp, action, actor, target, details, channel, host, session_id, status, duration_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            params,
        )

    # ── Read ──────────────────────────────────────────────────
    #
    # Time-window filters must build their threshold in the SAME lexical shape the
    # rows are stored in — ISO-8601 with a 'T' separator and 'Z' suffix (see
    # ``_utcnow`` and the column DEFAULT). SQLite's ``datetime('now', …)`` returns a
    # *space-separated*, suffix-less string ("2026-07-18 12:00:00"), and ``timestamp``
    # comparisons are plain string compares. At column 10 a stored value has 'T' (0x54)
    # while such a threshold has ' ' (0x20), so 'T' > ' ' makes **every** row on the
    # threshold's calendar date compare as greater regardless of its time-of-day —
    # over-counting a whole boundary day. ``strftime`` with the stored format keeps the
    # comparison homogeneous.
    #
    # The threshold is built in Python, not with SQLite ``strftime('%f')``: that gives
    # only MILLISECONDS ("…00.123Z") while rows carry microseconds ("…00.123456Z"), and
    # '4' < 'Z' made a row up to 1 ms NEWER than the cutoff sort older than it — dropped
    # by the window reads and deleted early by ``prune()``.
    @staticmethod
    def _cutoff(**delta: float) -> str:
        return _to_utc_iso(datetime.now(timezone.utc) - timedelta(**delta))

    def events_between(self, start_iso: str, end_iso: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """Events with ``start_iso <= timestamp <= end_iso``, newest first.

        Timestamps are ISO-8601 UTC text (``_utcnow``), which sorts lexically, so
        this is a plain range on the column. ``query_events`` pages by id and has
        no notion of time; this exists for "what ran around THEN" questions — the
        daemon-death incident is the first caller.
        """
        rows = self._read_all(
            """
            SELECT id, timestamp, action, actor, target, details,
                   channel, host, session_id, status, duration_ms
            FROM audit_events
            WHERE timestamp >= ? AND timestamp <= ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (start_iso, end_iso, int(limit)),
        )
        return [dict(r) for r in rows]

    def query_events(
        self,
        action: str | None = None,
        actor: str | None = None,
        host: str | None = None,
        status: str | None = None,
        after_id: int = 0,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """
        Query events with optional filters and keyset pagination.
        """
        clauses = ["id > ?"]
        params: list = [after_id]

        if action:
            clauses.append("action = ?")
            params.append(action)
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if host:
            clauses.append("host = ?")
            params.append(host)
        if status:
            clauses.append("status = ?")
            params.append(status)

        where = " AND ".join(clauses)
        params.append(limit)

        rows = self._read_all(
            f"""
            SELECT id, timestamp, action, actor, target, details,
                   channel, host, session_id, status, duration_ms
            FROM audit_events
            WHERE {where}
            ORDER BY id ASC
            LIMIT ?
            """,
            tuple(params),
        )
        return [dict(r) for r in rows]

    def get_failures(
        self,
        hours: int = 24,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Get recent failures (uses partial index)."""
        rows = self._read_all(
            f"""
            SELECT id, timestamp, action, actor, target, details, status
            FROM audit_events
            WHERE status != 'success'
              AND timestamp > ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (self._cutoff(hours=hours), limit),
        )
        return [dict(r) for r in rows]

    def count_events(
        self,
        action: str | None = None,
        hours: int | None = None,
    ) -> int:
        """Count events with optional filters."""
        clauses: list = []
        params: list = []

        if action:
            clauses.append("action = ?")
            params.append(action)
        if hours:
            clauses.append("timestamp > ?")
            params.append(self._cutoff(hours=hours))

        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        row = self._read_one(f"SELECT COUNT(*) FROM audit_events{where}", tuple(params))
        return row[0] if row else 0

    def get_stats(self) -> dict[str, Any]:
        """Summary statistics for the audit store."""
        conn = self._get_conn()

        total = conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
        today_count = conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE timestamp > ?",
            (self._cutoff(hours=24),),
        ).fetchone()[0]
        failure_count = conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE status != 'success'"
        ).fetchone()[0]

        top_actions = conn.execute(
            """
            SELECT action, COUNT(*) as cnt
            FROM audit_events
            GROUP BY action
            ORDER BY cnt DESC
            LIMIT 5
            """
        ).fetchall()

        db_size = self.db_path.stat().st_size if self.db_path.exists() else 0

        return {
            "total_events": total,
            "events_24h": today_count,
            "total_failures": failure_count,
            "top_actions": [(r["action"], r["cnt"]) for r in top_actions],
            "db_size_bytes": db_size,
            "db_size_mb": round(db_size / 1024 / 1024, 2),
        }

    # ── Retention ─────────────────────────────────────────────

    def prune(self, days: int = 90) -> int:
        """Delete events older than *days*. Returns count deleted.

        Same ISO-shape threshold as the read queries (see the Read section note). The
        old ``datetime('now', …)`` form mis-compared here too, but in the *safe*
        direction — a boundary-date row always sorts greater, so ``<`` under-deleted
        (kept rows up to a day longer) and never dropped anything it should keep. The
        microsecond cutoff (built like the rows are) makes the retention cutoff exact.
        """
        cursor = self._write(
            "DELETE FROM audit_events WHERE timestamp < ?",
            (self._cutoff(days=days),),
        )
        return cursor.rowcount

    def oldest_timestamp(self) -> str | None:
        """Timestamp of the oldest event, or None when the log is empty. Index-only."""
        row = self._read_one("SELECT MIN(timestamp) FROM audit_events")
        return row[0] if row else None

    def has_older_than(self, days: float) -> bool:
        oldest = self.oldest_timestamp()
        return oldest is not None and oldest < self._cutoff(days=days)

    def archive_older_than(
        self, days: int, dest_dir: Path, *, batch: int = 1000
    ) -> tuple[int, Path | None]:
        """Move events older than *days* into one ``audit-*.jsonl.gz``. Returns (count, file).

        The archive is written, flushed to disk and read back BEFORE any row is deleted, so a
        full disk or a crash leaves the log whole. A crash between the two steps archives the
        same rows twice (each line keeps its ``id``); it never loses one.

        Rows are deleted in short transactions: every `navig` command writes its own audit row
        inside a one-second exit budget, and one long delete would make them drop it.
        """
        cutoff = self._cutoff(days=days)
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        # The pid keeps two processes sweeping in the same second off each other's file.
        final = dest_dir / f"audit-{cutoff[:10]}-{stamp}-{os.getpid()}.jsonl.gz"
        partial = final.with_name(final.name + ".partial")

        ids: list[int] = []
        try:
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as raw:
                with gzip.GzipFile(fileobj=raw, mode="wb", filename="") as out:
                    rows = self._get_conn().execute(
                        "SELECT * FROM audit_events WHERE timestamp < ? ORDER BY timestamp, id",
                        (cutoff,),
                    )
                    for row in rows:
                        out.write(json.dumps(dict(row), ensure_ascii=False).encode("utf-8") + b"\n")
                        ids.append(row["id"])
                raw.flush()
                os.fsync(raw.fileno())
            if not ids:
                partial.unlink()
                return 0, None
            with gzip.open(partial, "rt", encoding="utf-8") as check:
                if [json.loads(line)["id"] for line in check] != ids:
                    raise OSError(f"audit archive {partial.name} did not read back as written")
            os.replace(partial, final)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise

        for start in range(0, len(ids), batch):
            self._write_many(
                "DELETE FROM audit_events WHERE id = ?",
                [(i,) for i in ids[start : start + batch]],
            )
        return len(ids), final

# ── Module-level singleton ────────────────────────────────────

_store: AuditStore | None = None

def get_audit_store(db_path: Path | None = None) -> AuditStore:
    """Get or create the global AuditStore instance."""
    global _store
    if _store is None:
        _store = AuditStore(db_path)
    return _store
