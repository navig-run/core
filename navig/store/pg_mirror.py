"""
Optional PostgreSQL mirror — activated by ``NAVIG_PG_URL`` env var.

When enabled, mirrors SQLite writes to a PostgreSQL instance for
multi-user / server deployments.  When absent, NAVIG runs entirely on
local SQLite — no Docker needed.

Usage::

    # Enable by setting env var:
    export NAVIG_PG_URL="postgresql://navig:pass@localhost:5432/navig"

    # Then any BaseStore subclass will auto-mirror writes:
    from navig.store.audit import get_audit_store
    store = get_audit_store()
    store.log_event(action="test")  # → written to SQLite AND PG
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Protocol

logger = logging.getLogger(__name__)

class SyncTarget(Protocol):
    """Interface for a sync target that receives mirrored writes."""

    def emit(self, table: str, op: str, data: dict[str, Any]) -> None: ...

# Additive upgrades for a ``navig_audit`` created by an older ``deploy/init-db.sql``
# (which also lacked columns the audit store has always mirrored).
_AUDIT_UPGRADES = (
    "ALTER TABLE navig_audit ADD COLUMN IF NOT EXISTS event_uuid UUID",
    "ALTER TABLE navig_audit ADD COLUMN IF NOT EXISTS channel VARCHAR(255)",
    "ALTER TABLE navig_audit ADD COLUMN IF NOT EXISTS host VARCHAR(255)",
    "ALTER TABLE navig_audit ADD COLUMN IF NOT EXISTS session_id VARCHAR(255)",
    "ALTER TABLE navig_audit ADD COLUMN IF NOT EXISTS status VARCHAR(64)",
    "ALTER TABLE navig_audit ADD COLUMN IF NOT EXISTS duration_ms BIGINT",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_event_uuid ON navig_audit (event_uuid)",
)

# ── PgMirror ──────────────────────────────────────────────────

class PgMirror:
    """
    Opt-in PostgreSQL sync emitter.

    Writes are buffered in-memory and flushed to PG in batches or on
    explicit flush.  All PG operations are best-effort — a PG failure
    never blocks or breaks the local SQLite write path.

    Parameters
    ----------
    pg_url : str, optional
        PostgreSQL connection URL.  Defaults to ``NAVIG_PG_URL`` env var.
    batch_size : int
        Number of events to buffer before auto-flushing (default 50).
    max_buffer : int
        Upper bound on retained (un-flushed) events; when exceeded, the oldest are
        dropped. Bounds memory when PG stays unreachable (default 10000).
    """

    def __init__(
        self,
        pg_url: str | None = None,
        *,
        batch_size: int = 50,
        max_buffer: int = 10_000,
    ):
        self.pg_url = pg_url or os.environ.get("NAVIG_PG_URL", "")
        self._batch_size = batch_size
        # A failed flush now KEEPS its batch buffered for retry, so a persistently-
        # unreachable PG could otherwise grow the buffer without bound — cap it (never
        # below one batch) and drop the oldest when exceeded.
        self._max_buffer = max(max_buffer, batch_size)
        self._buffer: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._conn = None
        # Columns of the PG ``navig_audit`` table, read on connect. None = unknown,
        # and every payload key is sent as before.
        self._audit_columns: set[str] | None = None

    # ── Properties ────────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        return bool(self.pg_url)

    # ── Emit ──────────────────────────────────────────────────

    def emit(self, table: str, op: str, data: dict[str, Any]) -> None:
        """
        Queue a write operation for PG mirroring.

        Parameters
        ----------
        table : str
            Target PG table name (e.g. ``navig_audit``).
        op : str
            SQL operation type: ``INSERT``, ``UPDATE``, ``DELETE``.
        data : dict
            Row data to mirror.
        """
        if not self.enabled:
            return

        entry = {
            "table": table,
            "op": op,
            "data": data,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        with self._lock:
            self._buffer.append(entry)
            if len(self._buffer) >= self._batch_size:
                self._flush_unsafe()
            # A failed flush keeps its batch buffered (so a transient PG blip doesn't drop
            # audit events); bound memory if PG stays unreachable by dropping the OLDEST
            # events — a mirror is best-effort and the most recent events matter most.
            if len(self._buffer) > self._max_buffer:
                dropped = len(self._buffer) - self._max_buffer
                del self._buffer[:dropped]
                logger.warning(
                    "PG mirror buffer over cap (%d) — dropped %d oldest event(s); is PG reachable?",
                    self._max_buffer,
                    dropped,
                )

    # ── Flush ─────────────────────────────────────────────────

    def flush(self) -> int:
        """Flush buffered writes to PG.  Returns count flushed."""
        with self._lock:
            return self._flush_unsafe()

    def _flush_unsafe(self) -> int:
        """Flush buffered writes to PG (caller holds the lock).

        Buffered events are removed ONLY after the PG commit succeeds. If PG is
        unreachable, or the connection drops mid-flush, or the commit fails, the batch
        stays buffered and is retried on the next flush instead of being dropped — the
        previous code cleared the buffer up front, so a transient PG blip silently lost
        audit events. Memory is bounded by the cap enforced in ``emit``.
        """
        if not self._buffer:
            return 0

        conn = self._get_conn()
        if conn is None:
            # PG is unavailable right now — keep the buffer and retry on the next flush.
            return 0

        batch = self._buffer[:]
        try:
            cursor = conn.cursor()
            flushed = 0

            for entry in batch:
                try:
                    self._execute_mirror(cursor, entry)
                    flushed += 1
                except Exception as exc:
                    logger.warning(
                        "PG mirror skip %s.%s: %s",
                        entry["table"],
                        entry["op"],
                        exc,
                    )

            conn.commit()

        except Exception as exc:
            # Transient failure (connection dropped mid-flush, commit error). Keep the
            # batch buffered so nothing is lost, and drop the connection so the next
            # flush reconnects.
            logger.error("PG mirror flush failed, will retry: %s", exc)
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None
            return 0

        # Commit succeeded — now it is safe to drop exactly the rows we sent. The lock is
        # held throughout, so no concurrent emit changed the buffer; slicing off
        # len(batch) rather than clear() is still the defensively-correct removal.
        del self._buffer[: len(batch)]
        return flushed

    # ── Connection ────────────────────────────────────────────

    def _get_conn(self):
        """Lazy PG connection.  Returns None if psycopg2 unavailable."""
        if self._conn is not None:
            try:
                # Quick health check
                self._conn.cursor().execute("SELECT 1")
                return self._conn
            except Exception:
                self._conn = None

        try:
            import psycopg2

            self._conn = psycopg2.connect(self.pg_url)
            self._conn.autocommit = False
            logger.info("PG mirror connected to %s", self.pg_url.split("@")[-1])
            self._prepare_audit_table(self._conn)
            return self._conn
        except ImportError:
            logger.warning("psycopg2 not installed — PG mirror disabled")
            self.pg_url = ""  # Disable permanently for this session
            return None
        except Exception as exc:
            logger.error("PG mirror connection failed: %s", exc)
            return None

    def _prepare_audit_table(self, conn) -> None:
        """Bring ``navig_audit`` up to the shape the mirror writes. Additive only.

        ``event_uuid`` (unique) is what makes a retry safe: after a commit whose
        acknowledgement was lost, the kept batch is sent again and
        ``ON CONFLICT DO NOTHING`` drops the rows PG already has. A role without
        ALTER rights keeps its table: columns it lacks are left out of the insert
        (so no de-duplication there, as before).
        """
        try:
            cursor = conn.cursor()
            for statement in _AUDIT_UPGRADES:
                cursor.execute(statement)
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("PG mirror could not upgrade navig_audit: %s", exc)
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'navig_audit'"
            )
            names = {row[0] for row in cursor.fetchall()}
            conn.commit()
            self._audit_columns = names or None
        except Exception as exc:  # noqa: BLE001
            logger.debug("PG mirror could not read the navig_audit columns: %s", exc)
            self._audit_columns = None
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass

    # ── SQL execution ─────────────────────────────────────────

    def _execute_mirror(self, cursor, entry: dict[str, Any]) -> None:
        """Execute a single mirrored write on PG."""
        table = entry["table"]
        op = entry["op"]
        data = entry["data"]

        if op == "INSERT":
            if table == "navig_audit" and self._audit_columns is not None:
                data = {k: v for k, v in data.items() if k in self._audit_columns}
            columns = list(data.keys())
            placeholders = ", ".join(["%s"] * len(columns))
            col_str = ", ".join(columns)

            # Serialize dict/list values to JSON strings for PG
            values = []
            for v in data.values():
                if isinstance(v, (dict, list)):
                    values.append(json.dumps(v))
                else:
                    values.append(v)

            sql = f"INSERT INTO {table} ({col_str}) VALUES ({placeholders}) ON CONFLICT DO NOTHING"  # noqa: S608
            cursor.execute(sql, values)

        elif op == "UPDATE":
            # Not implemented yet — most mirrored writes are inserts
            logger.debug("PG mirror UPDATE not implemented for %s", table)

        elif op == "DELETE":
            logger.debug("PG mirror DELETE not implemented for %s", table)

    # ── Lifecycle ─────────────────────────────────────────────

    def close(self) -> None:
        """Flush remaining buffer and close PG connection."""
        with self._lock:
            self._flush_unsafe()
        if self._conn:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical
            self._conn = None

    def __repr__(self) -> str:
        status = "enabled" if self.enabled else "disabled"
        buf = len(self._buffer)
        return f"<PgMirror status={status} buffered={buf}>"

# ── Module-level singleton ────────────────────────────────────

_mirror: PgMirror | None = None

def get_pg_mirror() -> PgMirror:
    """Get or create the global PG mirror instance."""
    global _mirror
    if _mirror is None:
        _mirror = PgMirror()
    return _mirror
