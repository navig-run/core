"""
Operation Recorder for NAVIG - Command Replay & Time Travel

Records all CLI operations with full context for:
- Replaying successful commands
- Undoing reversible operations
- Auditing command history
- Exporting operation logs

Storage: ~/.navig/history/operations.jsonl (JSON Lines format)

Hash chain (T-067): every appended entry additionally carries ``prev`` (the
previous chained entry's hash) and ``hash`` (sha256 over prev + the entry's
canonical JSON) — see ``navig.ledger_chain``. Tamper-evident, not
tamper-proof; ``navig ledger verify`` re-walks the chain.
"""

import hashlib
import json
import logging
import os
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# "Read everything" sentinel: used by export_json/export_csv/count when no
# row limit is wanted. Caps at a value well above any realistic history size.
_UNBOUNDED_SCAN_LIMIT: int = 100_000


class OperationType(str, Enum):
    """Categories of operations for filtering and undo logic."""

    FILE_CREATE = "file_create"
    FILE_DELETE = "file_delete"
    FILE_MODIFY = "file_modify"
    FILE_UPLOAD = "file_upload"
    FILE_DOWNLOAD = "file_download"
    REMOTE_COMMAND = "remote_command"
    LOCAL_COMMAND = "local_command"
    #: Pure read — `navig config get`, `host list`, `db tables`, ... No side
    #: effect, so reversibility is "none" (navig.reversibility), never a
    #: yellow/red scare label (T-068 follow-up).
    READ_QUERY = "read_query"
    DATABASE_QUERY = "database_query"
    DATABASE_DUMP = "database_dump"
    CONFIG_CHANGE = "config_change"
    HOST_SWITCH = "host_switch"
    TUNNEL_START = "tunnel_start"
    TUNNEL_STOP = "tunnel_stop"
    SERVICE_RESTART = "service_restart"
    DOCKER_COMMAND = "docker_command"
    WORKFLOW_RUN = "workflow_run"
    OTHER = "other"


class OperationStatus(str, Enum):
    """Outcome status of an operation."""

    SUCCESS = "success"
    FAILED = "failed"
    PARTIAL = "partial"  # Some parts succeeded
    CANCELLED = "cancelled"
    PENDING = "pending"
    #: The owning process died before recording a terminal status (SIGKILL, or a
    #: SIGTERM that never reached the atexit completer). Written only by the
    #: in-flight reaper (navig.operation_inflight) — never a working step and
    #: never a warnable failure (its real outcome is unknown), so `skill distill`
    #: treats it as neither, and `navig undo` (SUCCESS-only) never targets it.
    INTERRUPTED = "interrupted"


@dataclass
class OperationRecord:
    """
    Complete record of a CLI operation.

    Stores enough information to:
    - Replay the command
    - Undo reversible operations
    - Audit who did what when
    """

    # Unique identifier
    id: str = ""

    # When
    timestamp: str = ""
    duration_ms: float = 0

    # What
    command: str = ""  # Full CLI command
    operation_type: OperationType = OperationType.OTHER

    # Context
    host: str | None = None
    app: str | None = None
    working_dir: str = ""

    # Result
    status: OperationStatus = OperationStatus.PENDING
    output: str = ""
    error: str = ""
    exit_code: int = 0

    # For replay
    args: dict[str, Any] = field(default_factory=dict)
    env_vars: dict[str, str] = field(default_factory=dict)

    # For undo (T-068): `reversibility` is the green/yellow/red label
    # (navig.reversibility) computed at record time; `reversible` is kept in
    # sync with it (True iff green) for backward compatibility.
    reversible: bool = False
    undo_data: dict[str, Any] = field(default_factory=dict)
    reversibility: str = ""

    # Metadata
    tags: list[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        d = asdict(self)
        d["operation_type"] = self.operation_type.value
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "OperationRecord":
        """Create from dictionary.

        Keeps only known dataclass fields: chain fields (``prev``/``hash``/
        ``sig`` — navig.ledger_chain) live on the JSONL line, not on the
        record, and any FUTURE field a newer writer adds must not crash an
        older reader (forward compatibility — the ledger is append-only and
        long-lived). Also copies instead of mutating the caller's dict.
        """
        from dataclasses import fields as dc_fields

        known = {f.name for f in dc_fields(cls)}
        data = {k: v for k, v in data.items() if k in known}
        # Unknown enum values (a ledger written by a NEWER navig) must degrade,
        # not raise: one foreign line would otherwise break every history/undo
        # iteration. OTHER classifies red and is never undoable — safe default.
        try:
            data["operation_type"] = OperationType(data.get("operation_type", "other"))
        except ValueError:
            data["operation_type"] = OperationType.OTHER
        try:
            data["status"] = OperationStatus(data.get("status", "pending"))
        except ValueError:
            data["status"] = OperationStatus.PENDING
        return cls(**data)


class OperationRecorder:
    """
    Records CLI operations for replay, undo, and auditing.

    Storage format: JSON Lines (one JSON object per line)
    Location: ~/.navig/history/operations.jsonl

    Features:
    - Append-only for reliability
    - Automatic rotation (configurable max entries)
    - Fast querying with in-memory index
    - Export to various formats
    """

    DEFAULT_MAX_ENTRIES = 10000

    def __init__(
        self,
        history_dir: Path | None = None,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ):
        """
        Initialize the operation recorder.

        Args:
            history_dir: Directory for history files. Defaults to ~/.navig/history/
            max_entries: Maximum entries before rotation
        """
        if history_dir is None:
            from navig.config import get_config_manager

            config = get_config_manager()
            history_dir = config.base_dir / "history"

        self.history_dir = Path(history_dir)
        self.history_file = self.history_dir / "operations.jsonl"
        self.max_entries = max_entries

        # Serializes tail-read + append (+ rotation) so concurrent in-process
        # writers cannot fork the hash chain or interleave lines.
        self._write_lock = threading.Lock()

        # Ensure directory exists
        self.history_dir.mkdir(parents=True, exist_ok=True)

        # In-memory index for fast queries
        self._index_loaded = False
        self._operation_ids: list[str] = []
        self._operations_by_id: dict[str, int] = {}  # id -> line number

    def _generate_id(self) -> str:
        """Generate unique operation ID."""
        timestamp = datetime.now(timezone.utc).isoformat()
        random_bits = hashlib.sha256(f"{timestamp}{id(self)}".encode()).hexdigest()[:8]
        return f"op-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{random_bits}"

    def _get_timestamp(self) -> str:
        """Get current timestamp in ISO 8601 format."""
        return datetime.now(timezone.utc).isoformat()

    def _load_index(self):
        """Load operation IDs into memory for fast lookup."""
        if self._index_loaded:
            return

        self._operation_ids = []
        self._operations_by_id = {}

        if not self.history_file.exists():
            self._index_loaded = True
            return

        try:
            with open(self.history_file, encoding="utf-8") as f:
                for line_num, line in enumerate(f):
                    if not line.strip():
                        continue
                    try:
                        data = json.loads(line)
                        op_id = data.get("id")
                        if op_id:
                            self._operation_ids.append(op_id)
                            self._operations_by_id[op_id] = line_num
                    except json.JSONDecodeError:
                        continue  # malformed JSON; skip line
        except OSError:
            pass  # best-effort cleanup

        self._index_loaded = True

    def _redirect_to_global(self) -> None:
        """Point recording at the GLOBAL history (``~/.navig/history``) after the
        resolved project-local dir has vanished mid-run.

        ``navig repo remove`` deletes a worktree whose ``.navig`` this recorder may
        have resolved to at startup; by the time the atexit completion writes, that
        dir is gone. Recreating it in place would resurrect the removed worktree as
        an orphan, so we degrade to the global ledger instead — the record survives
        and the hash chain simply continues in the global file (its own chain).
        Idempotent and safe when the global dir is already the target.
        """
        from navig.config import get_config_manager

        global_hist = get_config_manager().global_config_dir / "history"
        global_hist.mkdir(parents=True, exist_ok=True)
        self.history_dir = global_hist
        self.history_file = global_hist / "operations.jsonl"
        self._index_loaded = False

    def record(self, record: OperationRecord) -> str:
        """
        Record an operation.

        The appended JSONL line carries the record plus the hash-chain fields
        ``prev`` and ``hash`` (navig.ledger_chain): the chain head is re-read
        from the file tail at every append, so it survives rotation, restarts
        cleanly after ``clear_history()``, and stays fresh across processes.

        Args:
            record: The operation record to store

        Returns:
            The operation ID
        """
        return self._record_with_outcome(record)[0]

    def _record_with_outcome(self, record: OperationRecord) -> tuple[str, bool]:
        """:meth:`record`, also returning whether the ledger line was written.

        The completion path reads THIS call's outcome to decide whether the in-flight
        marker may be cleared: clearing it for a line that was never written removes
        the LAST trace of the operation — the marker is exactly what `navig ledger
        reap` turns into an honest `interrupted` entry. It must not read recorder-wide
        state: on the singleton a concurrent successful append would reset it.
        """
        written = False
        self._last_record_failed = False  # kept for callers that inspect it

        # Generate ID if not set
        if not record.id:
            record.id = self._generate_id()

        # Set timestamp if not set
        if not record.timestamp:
            record.timestamp = self._get_timestamp()

        # Reversibility label (T-068): computed here so EVERY appended entry
        # carries one, whatever path built the record. An explicit preset
        # label wins; `reversible` is kept in sync (green ⇔ True) so the two
        # fields can never disagree on a committed line.
        from navig.reversibility import Reversibility, classify

        if not record.reversibility:
            record.reversibility = classify(
                record.operation_type.value, record.undo_data or None, record.tags
            ).value
        record.reversible = record.reversibility == Reversibility.GREEN.value

        # Write to file
        try:
            from navig.file_lock import file_lock
            from navig.ledger_chain import compute_entry_hash, read_tail_hash

            with self._write_lock:
                # The resolved history dir is project-local (``<app_root>/.navig/
                # history``) and can be deleted mid-run — most often when ``navig
                # repo remove`` deletes the very worktree whose ``.navig`` this
                # recorder resolved to at startup (find_app_root walks up to the
                # first ``.navig/``, and a worktree of a repo that tracks one has
                # its own). Recreating it here would resurrect the just-removed
                # worktree as an orphan dir, so instead fall back to the GLOBAL
                # ledger and record there — the operation is never lost and no
                # orphan is reborn. No-op when the dir is present (the common case).
                if not self.history_dir.exists():
                    self._redirect_to_global()

                # One writer at a time ACROSS PROCESSES, not just across threads.
                # Two commands finishing in the same second both read the tail hash
                # and both append a child of it; the chain then reports a
                # tampering-shaped `prev-hash mismatch` on a file nobody edited
                # (found on NEURON 2026-10-26: two `vault get` lines sharing
                # prev=sha256:7cbd3). The lock lives on a sidecar file, so rotation
                # renaming the ledger cannot orphan it.
                with file_lock(self.history_file):
                    entry = record.to_dict()
                    prev = read_tail_hash(self.history_file)
                    entry["prev"] = prev
                    entry["hash"] = compute_entry_hash(prev, entry)

                    with open(self.history_file, "a", encoding="utf-8") as f:
                        f.write(json.dumps(entry) + "\n")

                    # Rebuild index from file so operation_id -> file line mapping
                    # stays correct even when history includes blank/malformed lines.
                    self._index_loaded = False
                    self._load_index()

                    # Check for rotation
                    if len(self._operation_ids) > self.max_entries:
                        self._rotate()
            written = True

        except OSError as e:
            from navig import console_helper as ch

            # `ch.dim` before — the quietest sink available for the loss of an audit
            # line. The operation ITSELF already happened; what is missing is the only
            # record of it, so `navig undo` cannot find the id this call still returns
            # and `navig insights` under-reports without any gap to notice.
            self._last_record_failed = True
            ch.warning(
                f"Operation NOT recorded in the history ledger: {e}\n"
                f"  The command itself ran. `navig undo` cannot revert it and "
                f"`navig insights` will not count it.\n"
                f"  Ledger: {self.history_file}"
            )
            try:
                from navig.core import incidents

                incidents.record(
                    incidents.STORE_WRITE_FAILED,
                    store="operations",
                    path=str(self.history_file),
                    error=str(e)[:200],
                )
            except Exception:  # noqa: BLE001 - a health note must never break recording
                pass

        return record.id, written

    def start_operation(
        self,
        command: str,
        operation_type: OperationType = OperationType.OTHER,
        host: str | None = None,
        app: str | None = None,
        args: dict[str, Any] | None = None,
        reversible: bool = False,
        tags: list[str] | None = None,
    ) -> OperationRecord:
        """
        Create a new operation record at the start of a command.

        Call complete_operation() when the operation finishes.

        Returns:
            The operation record (call complete_operation() when done)
        """
        record = OperationRecord(
            id=self._generate_id(),
            timestamp=self._get_timestamp(),
            command=command,
            operation_type=operation_type,
            host=host,
            app=app,
            working_dir=str(Path.cwd()),
            args=args or {},
            reversible=reversible,
            tags=tags or [],
            status=OperationStatus.PENDING,
        )
        return record

    def complete_operation(
        self,
        record: OperationRecord,
        success: bool,
        output: str = "",
        error: str = "",
        exit_code: int = 0,
        duration_ms: float = 0,
        undo_data: dict[str, Any] | None = None,
        status: OperationStatus | None = None,
    ) -> str:
        """
        Complete and record an operation.

        Args:
            record: The operation record started with start_operation()
            success: Whether the operation succeeded
            output: Command output
            error: Error message if failed
            exit_code: Exit code
            duration_ms: Execution duration in milliseconds
            undo_data: Data needed to undo this operation
            status: Explicit terminal status. When given it WINS over *success*
                — lets callers record CANCELLED / PARTIAL (a Ctrl-C'd command is
                a cancel, not a failure), not just the SUCCESS/FAILED binary.
                When ``None`` (default) the status is ``SUCCESS if success else
                FAILED`` — identical to every existing caller.

        Returns:
            The operation ID
        """
        effective_status = (
            status
            if status is not None
            else (OperationStatus.SUCCESS if success else OperationStatus.FAILED)
        )
        record.status = effective_status
        record.output = self._truncate_output(output)
        record.error = error
        record.exit_code = exit_code
        record.duration_ms = duration_ms

        if undo_data:
            record.undo_data = undo_data

        # ── The AUTHORITATIVE write goes FIRST. Order is load-bearing here. ──
        # This runs inside a one-second budget: navig.cli.middleware's atexit
        # completer joins its writer thread with timeout=1.0. A non-daemon thread
        # started INSIDE an atexit handler is never waited for — threading's own
        # shutdown join has already run by then — so anything unfinished when that
        # join times out is abandoned outright, not merely delayed. Measured on a
        # cold config dir: constructing the audit store below costs 50–407 ms
        # (disk + schema + lock contention) against 3 ms for this append. Charging
        # the best-effort side-channel first spent up to 40% of the budget before
        # the ledger — the only authoritative record of the command — was touched
        # at all, and under load the operation vanished from `navig ledger show`
        # entirely. Keep every best-effort write after this point.
        recorded_id, written = self._record_with_outcome(record)
        # The op reached a terminal status → drop its in-flight marker (if any).
        # A marker outliving its process is what the reaper turns into an honest
        # `interrupted` line; clearing it here is the normal, non-interrupted path.
        #
        # UNLESS the append failed. Then there is no terminal line, and the marker is
        # the only remaining evidence the operation ever ran — clearing it would erase
        # the last trace of a command that really executed. Keeping it lets
        # `navig ledger reap` record it honestly instead.
        if written:
            self.clear_inflight(record.id)

        # Dual-write: also log to audit.db. Best-effort, and therefore LAST —
        # it may only ever spend budget the authoritative append no longer needs.
        try:
            from navig.store.audit import get_audit_store

            # Who ran it. `session_id` was always None here, so two agents on one
            # machine were indistinguishable in the audit — and when the daemon
            # died at 20:01 with another session's `cdp stop --all` at the same
            # second, nothing could say whose it was. The same best-effort
            # identity the repo guard and host locks use (NAVIG_SESSION_ID →
            # CLAUDE_*_SESSION_ID → terminal → user@host).
            try:
                from navig.core.host_lock import session_id as _session_id

                _sid = _session_id()
            except Exception:  # noqa: BLE001
                _sid = None
            get_audit_store().log_event(
                action=f"{record.operation_type.value}",
                actor="user",
                session_id=_sid,
                target=record.host or record.app,
                details={
                    "command": record.command,
                    "exit_code": exit_code,
                    "error": error[:500] if error else "",
                },
                channel="cli",
                host=record.host,
                status=effective_status.value,
                duration_ms=int(duration_ms) if duration_ms else None,
            )
        except Exception as _exc:
            logger.debug("audit log skipped: %s", _exc)  # Never let audit failure block recording

        return recorded_id

    # ------------------------------------------------------------------
    # In-flight registry + reaper (navig.operation_inflight)
    #
    # A completion writes the ledger line; a hard kill writes nothing. These
    # sidecar markers make an interrupted operation observable so the reaper can
    # record it honestly as `interrupted` — a chain-safe APPEND, never a rewrite.
    # ------------------------------------------------------------------

    def mark_inflight(self, record: OperationRecord, pid: int | None = None) -> None:
        """Write a per-operation in-flight marker so a hard kill leaves a trace.

        Best-effort — a marker-write hiccup must never break the command.
        Cleared by :meth:`complete_operation` on any terminal status; a marker
        that outlives its process is what :meth:`reap_inflight` ages out.
        """
        try:
            from navig import operation_inflight as _inflight

            _inflight.write_marker(
                self.history_dir,
                op_id=record.id,
                command=record.command,
                host=record.host,
                operation_type=record.operation_type.value,
                working_dir=record.working_dir,
                pid=pid,
            )
        except Exception as exc:  # noqa: BLE001 — recording plumbing must never raise
            logger.debug("mark_inflight skipped: %s", exc)

    def clear_inflight(self, op_id: str) -> None:
        """Remove an operation's in-flight marker (no-op when absent)."""
        try:
            from navig import operation_inflight as _inflight

            _inflight.clear_marker(self.history_dir, op_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("clear_inflight skipped: %s", exc)

    def iter_inflight(self) -> list[Any]:
        """Every parseable in-flight marker (running or interrupted)."""
        try:
            from navig import operation_inflight as _inflight

            return _inflight.iter_markers(self.history_dir)
        except Exception as exc:  # noqa: BLE001
            logger.debug("iter_inflight skipped: %s", exc)
            return []

    def in_flight_summary(self) -> tuple[int, int]:
        """``(running, never_completed)`` counts over the in-flight markers.

        ``running`` counts a live owner. ``never_completed`` counts a marker whose
        process is gone AND whose operation has no ledger line — exactly the set
        ``navig ledger reap`` writes an ``interrupted`` line for. A dead marker whose
        line already exists is stale bookkeeping (the completion raced the marker
        delete), not a missing operation: counting it told the operator "12
        operation(s) never completed" while ``reap`` (correctly) reaped one
        (NEURON, 2026-10-26).
        """
        from navig import operation_inflight as _inflight

        markers = self.iter_inflight()
        if not markers:
            return 0, 0
        # Fresh index: a completion may have landed since this recorder loaded it.
        self._index_loaded = False
        self._load_index()

        running = never_completed = 0
        for marker in markers:
            try:
                alive = _inflight.pid_is_alive(marker.pid, marker.create_time)
            except Exception:  # noqa: BLE001 — indeterminate → assume alive, never over-report
                alive = True
            if alive:
                running += 1
            elif marker.op_id not in self._operations_by_id:
                never_completed += 1
        return running, never_completed

    def reap_inflight(
        self,
        max_age_seconds: float | None = None,
        now: float | None = None,
        dry_run: bool = False,
    ) -> list[dict[str, Any]]:
        """Age out interrupted operations to a terminal ``interrupted`` status.

        A marker whose owning process is gone AND which is older than
        *max_age_seconds* gets exactly ONE ``interrupted`` ledger line appended
        (chain-safe — never a rewrite), then its marker is removed. Safe and
        idempotent:

        - a marker with a live PID is never reaped (a running op is protected by
          process liveness, not any age guess);
        - a marker whose op id already has a ledger line (a completion that raced
          the marker delete) is just cleared — no duplicate, no false status;
        - reaping twice does not double-write (the marker is gone after the
          first pass; a concurrent reaper loses the atomic claim).

        Returns a summary dict per reaped op (or per would-be-reaped op under
        *dry_run*).
        """
        import time

        from navig import operation_inflight as _inflight

        if max_age_seconds is None:
            max_age_seconds = _inflight.DEFAULT_REAP_MAX_AGE_SECONDS
        now = time.time() if now is None else now

        markers = _inflight.iter_markers(self.history_dir)
        if not markers:
            return []

        # Refresh the id index once so a completion that raced the marker delete
        # is detected and does not produce a duplicate `interrupted` line.
        self._index_loaded = False
        self._load_index()

        reaped: list[dict[str, Any]] = []
        for marker in markers:
            if _inflight.pid_is_alive(marker.pid, marker.create_time):
                continue  # currently running — never reap
            if marker.age_seconds(now) < max_age_seconds:
                continue  # dead but within the grace window
            if marker.op_id in self._operations_by_id:
                # Already recorded — the completion raced the marker delete.
                if not dry_run:
                    _inflight.clear_marker(self.history_dir, marker.op_id)
                continue

            summary = {
                "id": marker.op_id,
                "command": marker.command,
                "host": marker.host,
                "operation_type": marker.operation_type,
                "started_at": marker.started_at,
                "age_seconds": round(marker.age_seconds(now), 1),
                "pid": marker.pid,
            }
            if dry_run:
                reaped.append(summary)
                continue

            claimed = _inflight.claim_marker(marker)
            if claimed is None:
                continue  # another reaper claimed it first
            try:
                self._record_interrupted(marker)
                reaped.append(summary)
            finally:
                _inflight.remove_claimed(claimed)
        return reaped

    def _record_interrupted(self, marker: Any) -> str:
        """Append the single terminal ``interrupted`` ledger line for an op whose
        process died before completing. A chain-safe APPEND via :meth:`record`,
        never a rewrite (T-067)."""
        rec = OperationRecord.from_dict(
            {
                "id": marker.op_id,
                "timestamp": marker.started_at,
                "command": marker.command,
                "operation_type": marker.operation_type,
                "host": marker.host,
                "working_dir": marker.working_dir,
                "status": OperationStatus.INTERRUPTED.value,
                "exit_code": -1,
                "error": "process exited without completing (reaped by navig ledger reap)",
                "tags": ["reaped", "interrupted"],
                "notes": (
                    f"reaped after the owning process (pid {marker.pid}) exited "
                    "before recording a terminal status"
                ),
            }
        )
        return self.record(rec)

    def _truncate_output(self, output: str, max_bytes: int = 10240) -> str:
        """Truncate output to prevent huge history files."""
        if not output:
            return output

        output_bytes = output.encode("utf-8", errors="replace")
        if len(output_bytes) <= max_bytes:
            return output

        truncated = output_bytes[:max_bytes].decode("utf-8", errors="replace")
        return f"{truncated}\n... [TRUNCATED - {len(output_bytes)} bytes total]"

    def _rotate(self):
        """Rotate history file, keeping most recent entries.

        Operates on RAW lines — never re-serializes — so chained entries keep
        their exact bytes and the hash chain survives rotation: the first
        retained entry's ``prev`` still names the hash of a rotated-out entry,
        which ``navig ledger verify`` reports as the chain anchor (wrinkle 1
        of plan-evidence-ledger.md). Called with ``_write_lock`` held (from
        ``record()``); must not re-acquire it.
        """
        # Bound BEFORE the try: the handler below has to be able to put this back, and a
        # failure at the very first `open()` would otherwise leave the name unbound and
        # turn the rollback into a NameError inside an exception handler.
        backup_file = self.history_file.with_suffix(".jsonl.bak")
        try:
            # Read all raw lines (blank lines dropped, content untouched)
            with open(self.history_file, encoding="utf-8") as fh:
                lines = [line for line in fh if line.strip()]

            # Keep only recent entries
            keep_count = self.max_entries // 2  # Keep 50% on rotation
            recent_lines = lines[-keep_count:]

            # Write back
            self.history_file.rename(backup_file)

            _tmp_path: Path | None = None
            try:
                _fd, _tmp = tempfile.mkstemp(dir=self.history_file.parent, suffix=".tmp")
                _tmp_path = Path(_tmp)
                with os.fdopen(_fd, "w", encoding="utf-8") as _fh:
                    for line in recent_lines:
                        _fh.write(line if line.endswith("\n") else line + "\n")
                os.replace(_tmp_path, self.history_file)
                _tmp_path = None
            finally:
                if _tmp_path is not None:
                    _tmp_path.unlink(missing_ok=True)

            # Update index
            self._index_loaded = False
            self._load_index()

            # Remove backup
            backup_file.unlink()

        except OSError as e:
            from navig import console_helper as ch

            # The rename above moves the ledger ASIDE before the replacement is written, so a
            # failure between the two (disk full, an AV/indexer lock, permissions) left NO
            # operations.jsonl at all — every historical entry stranded in the .bak, the next
            # record() starting a FRESH hash chain, and `navig undo` / `ledger verify` seeing
            # an empty history. All of that behind a soft "Could not rotate history".
            #
            # Rotation is a housekeeping step; losing the ledger to it is not acceptable, so
            # put the original back and keep the un-rotated file. The only cost is that the
            # file stays oversized until the next successful rotation.
            recovered = False
            if not self.history_file.exists() and backup_file.exists():
                try:
                    backup_file.rename(self.history_file)
                    recovered = True
                except OSError:
                    pass  # reported below as the un-recovered case
            # The index was invalidated mid-rotation; rebuild it from whatever is on disk now.
            self._index_loaded = False

            if recovered:
                ch.warning(
                    f"Could not rotate the history ledger: {e}\n"
                    f"  The original was restored, so nothing was lost — it stays oversized "
                    f"until the next rotation succeeds."
                )
            elif not self.history_file.exists() and backup_file.exists():
                ch.error(
                    f"History ledger rotation FAILED and the original could not be restored: {e}\n"
                    f"  Your operation history is intact but under the wrong name.\n"
                    f"  Recover it with:  mv {backup_file} {self.history_file}"
                )
            else:
                ch.warning(f"Could not rotate history: {e}")

    def get_operation(self, op_id: str) -> OperationRecord | None:
        """Get a specific operation by ID."""
        self._load_index()

        if op_id not in self._operations_by_id:
            return None

        line_num = self._operations_by_id[op_id]

        try:
            with open(self.history_file, encoding="utf-8") as f:
                for i, line in enumerate(f):
                    if i == line_num and line.strip():
                        return OperationRecord.from_dict(json.loads(line))
        except (OSError, json.JSONDecodeError):
            pass  # file unreadable or malformed; skip record

        return None

    def iter_operations(
        self,
        limit: int = 100,
        offset: int = 0,
        operation_type: OperationType | None = None,
        host: str | None = None,
        status: OperationStatus | None = None,
        since: str | None = None,
        search: str | None = None,
        reverse: bool = True,  # Most recent first
    ):
        """
        Iterate over operations with filtering.

        Args:
            limit: Maximum number of results
            offset: Number of results to skip
            operation_type: Filter by operation type
            host: Filter by host
            status: Filter by status
            since: Filter by timestamp (ISO format)
            search: Search in command text
            reverse: If True, most recent first

        Yields:
            OperationRecord objects matching filters
        """
        if limit <= 0:
            # `count >= limit` is checked AFTER the yield, so limit=0 used to emit one
            # record — "maximum number of results: 0" returning a result. Harmless for
            # a listing, but `navig history undo 0` computed limit=0 and then indexed
            # [-1] into that single record, so it undid the most recent operation.
            return

        if not self.history_file.exists():
            return

        try:
            # Read all lines
            with open(self.history_file, encoding="utf-8") as f:
                lines = [line for line in f if line.strip()]

            if reverse:
                lines = reversed(lines)

            count = 0
            skipped = 0

            for line in lines:
                try:
                    data = json.loads(line)
                    record = OperationRecord.from_dict(data)

                    # Apply filters
                    if operation_type and record.operation_type != operation_type:
                        continue
                    if host and record.host != host:
                        continue
                    if status and record.status != status:
                        continue
                    if since and record.timestamp < since:
                        continue
                    if search and search.lower() not in record.command.lower():
                        continue

                    # Handle offset
                    if skipped < offset:
                        skipped += 1
                        continue

                    yield record
                    count += 1

                    if count >= limit:
                        break

                except json.JSONDecodeError:
                    continue  # malformed JSON; skip line

        except OSError:
            pass  # best-effort cleanup

    def get_last_n(self, n: int = 10) -> list[OperationRecord]:
        """Get the last N operations."""
        return list(self.iter_operations(limit=n, reverse=True))

    def get_by_command(self, command_pattern: str, limit: int = 10) -> list[OperationRecord]:
        """Find operations matching a command pattern."""
        return list(self.iter_operations(limit=limit, search=command_pattern))

    def export_json(self, output_file: Path, **filters) -> int:
        """
        Export operations to JSON file.

        Returns:
            Number of operations exported
        """
        limit = filters.pop("limit", None) or _UNBOUNDED_SCAN_LIMIT
        operations = list(self.iter_operations(limit=limit, **filters))

        with open(output_file, "w", encoding="utf-8") as f:
            json.dump([op.to_dict() for op in operations], f, indent=2)

        return len(operations)

    def export_csv(self, output_file: Path, **filters) -> int:
        """
        Export operations to CSV file.

        Returns:
            Number of operations exported
        """
        import csv

        limit = filters.pop("limit", None) or _UNBOUNDED_SCAN_LIMIT
        operations = list(self.iter_operations(limit=limit, **filters))

        if not operations:
            return 0

        fieldnames = [
            "timestamp",
            "command",
            "operation_type",
            "host",
            "status",
            "duration_ms",
            "exit_code",
        ]

        with open(output_file, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()

            for op in operations:
                writer.writerow(
                    {
                        "timestamp": op.timestamp,
                        "command": op.command,
                        "operation_type": op.operation_type.value,
                        "host": op.host or "",
                        "status": op.status.value,
                        "duration_ms": op.duration_ms,
                        "exit_code": op.exit_code,
                    }
                )

        return len(operations)

    def clear_history(self) -> int:
        """
        Clear all history.

        Legitimately ends the hash chain: the next recorded operation starts
        a fresh chain (``prev: null``), which ``navig ledger verify`` reports
        as a clean restart — never a failure (wrinkle 2 of
        plan-evidence-ledger.md).

        Returns:
            Number of operations cleared
        """
        self._load_index()
        count = len(self._operation_ids)

        if self.history_file.exists():
            self.history_file.unlink()

        self._operation_ids = []
        self._operations_by_id = {}

        return count

    def count(self, **filters) -> int:
        """Count operations matching filters."""
        return sum(1 for _ in self.iter_operations(limit=_UNBOUNDED_SCAN_LIMIT, **filters))


def claim_cli_operation(
    match: tuple[str, ...] = (),
) -> tuple["OperationRecord | None", float | None]:
    """Claim (and detach) the in-flight CLI middleware record for this invocation.

    The middleware (``navig/cli/middleware.py``) starts a coarse record for
    every CLI run and completes it at process exit. A command that knows
    better — precise operation type, captured ``undo_data``, exact
    success/error — claims the record, enriches it, and completes it itself:
    exactly ONE ledger line per invocation, carrying the richest data
    available (T-068).

    Args:
        match: claim only when one of these substrings appears in the
            record's command string. This guards LIBRARY calls: when e.g.
            ``set_config()`` runs inside another command's flow, the outer
            command keeps its own record and the caller falls back to a
            standalone entry.

    Returns:
        ``(record, start_time)`` — or ``(None, None)`` when there is no
        middleware record (library call, tests) or the command doesn't match.
    """
    try:
        # NOT `import click`: Typer 0.27 vendors click and installs no `click` package, and a
        # separately-installed click has a different context stack anyway — either way the
        # claim silently failed and every enriched command wrote TWO ledger lines on a fresh
        # install. See navig.core.click_compat.
        from navig.core.click_compat import get_current_context

        ctx = get_current_context(silent=True)
    except Exception:  # noqa: BLE001 — recording plumbing must never raise
        return None, None
    while ctx is not None:
        obj = getattr(ctx, "obj", None)
        if isinstance(obj, dict):
            record = obj.get("_operation_record")
            if isinstance(record, OperationRecord):
                if match and not any(m in record.command for m in match):
                    return None, None
                obj.pop("_operation_record", None)
                return record, obj.get("_operation_start")
        ctx = getattr(ctx, "parent", None)
    return None, None


# Singleton instance
_recorder: OperationRecorder | None = None
_recorder_lock = threading.Lock()


def get_operation_recorder() -> OperationRecorder:
    """Get the global operation recorder instance."""
    global _recorder
    if _recorder is None:
        with _recorder_lock:
            if _recorder is None:
                _recorder = OperationRecorder()
    return _recorder


# ============================================================================
# OPERATION RECORDING CONTEXT MANAGER
# ============================================================================


class RecordedOperation:
    """
    Context manager for recording CLI operations.

    Usage:
        with RecordedOperation("navig host list", op_type=OperationType.LOCAL_COMMAND) as rec:
            # do work
            rec.output = "success output"
            rec.success = True

        # Or with auto-detected success:
        with RecordedOperation("navig db query", host="myhost") as rec:
            result = run_query()
            rec.output = result
            # success is auto-detected from exceptions
    """

    def __init__(
        self,
        command: str,
        op_type: OperationType = OperationType.OTHER,
        host: str | None = None,
        app: str | None = None,
        args: dict[str, Any] | None = None,
        reversible: bool = False,
        tags: list[str] | None = None,
        filepath: str | None = None,
        session_id: str | None = None,
        claim: tuple[str, ...] = (),
    ):
        """
        Args:
            claim: when the enclosing CLI invocation matches one of these substrings,
                adopt the middleware's in-flight record instead of starting a second one
                (see :func:`claim_cli_operation`). Without it a command wrapped in this
                context manager wrote TWO ledger lines per run — the middleware's and
                its own — which is how `navig apply x --dry-run` showed up as both a
                read-only entry and a red `workflow_run`. Leave empty for library use,
                where the outer command owns the record.
        """
        self.command = command
        self.op_type = op_type
        self.claim = claim
        self.host = host
        self.app = app
        self.args = args
        self.reversible = reversible
        self.tags = tags
        # Optional: path of the file being written/modified — triggers file history checkpoint
        self.filepath = filepath
        self.session_id = session_id

        # Results (can be set during execution)
        self.success: bool | None = None
        self.output: str = ""
        self.error: str = ""
        self.exit_code: int = 0
        self.undo_data: dict[str, Any] | None = None

        # Timing
        self._start_time: float | None = None
        self._record: OperationRecord | None = None
        self._recorder = get_operation_recorder()

    def __enter__(self) -> "RecordedOperation":
        import time

        self._start_time = time.time()
        claimed, claimed_start = (
            claim_cli_operation(match=self.claim) if self.claim else (None, None)
        )
        if claimed is not None:
            # One ledger line per invocation: enrich the middleware's record rather than
            # writing a sibling. The caller's type wins: the middleware's READ_QUERY is
            # only proof of a dry run when the invocation carried `--dry-run` — a block
            # whose id is a read verb (`navig apply status`) lands on the action token
            # and is classified read-only even though it executed writes.
            self._record = claimed
            dry_run_seen = (
                claimed.operation_type == OperationType.READ_QUERY
                and "--dry-run" in (claimed.command or "").split()
            )
            if not dry_run_seen:
                claimed.operation_type = self.op_type
            # Keep the middleware's full invocation: it is the replay/audit command
            # (`history replay` runs it), and the caller's string is a summary that
            # drops --input/--workdir/--yes and the global flags.
            if not claimed.command:
                claimed.command = self.command
            if self.host:
                claimed.host = self.host
            if self.app:
                claimed.app = self.app
            if self.args:
                claimed.args = {**(claimed.args or {}), **self.args}
            if self.tags:
                claimed.tags = list(dict.fromkeys([*(claimed.tags or []), *self.tags]))
            if claimed_start:
                self._start_time = claimed_start
        else:
            self._record = self._recorder.start_operation(
                command=self.command,
                operation_type=self.op_type,
                host=self.host,
                app=self.app,
                args=self.args,
                reversible=self.reversible,
                tags=self.tags,
            )

        # File history checkpoint — snapshot the file before any write/modify
        if self.filepath and self.op_type in (
            OperationType.FILE_MODIFY,
            OperationType.FILE_CREATE,
        ):
            try:
                from navig.file_history import get_file_history_store

                session_id = self.session_id or self._record.id
                backup = get_file_history_store().checkpoint(
                    self.filepath, session_id, turn_id=self._record.id
                )
                if backup and self.undo_data is None:
                    self.undo_data = {"file_history_backup": str(backup)}
            except Exception as _fh_exc:  # noqa: BLE001
                logger.debug("file_history checkpoint skipped: %s", _fh_exc)

        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        import time

        duration_ms = (time.time() - self._start_time) * 1000 if self._start_time else 0

        # Auto-detect success from exceptions if not explicitly set
        if self.success is None:
            self.success = exc_type is None

        # Capture exception info
        if exc_type is not None and not self.error:
            self.error = str(exc_val) if exc_val else exc_type.__name__
            self.exit_code = 1

        # Post-state fingerprint (T-068): with a file-history backup captured
        # at __enter__, the sha256 of the file AFTER the operation gives
        # `navig undo` a cheap drift check — it refuses to restore a file
        # that changed again since this operation.
        if (
            self.success
            and self.filepath
            and isinstance(self.undo_data, dict)
            and "file_history_backup" in self.undo_data
        ):
            try:
                _p = Path(self.filepath)
                if _p.is_file():
                    self.undo_data.setdefault("path", str(_p))
                    self.undo_data.setdefault(
                        "after_sha256", hashlib.sha256(_p.read_bytes()).hexdigest()
                    )
            except OSError as _exc:
                logger.debug("undo_data post-hash skipped: %s", _exc)

        # Record the operation
        self._recorder.complete_operation(
            record=self._record,
            success=self.success,
            output=self.output,
            error=self.error,
            exit_code=self.exit_code,
            duration_ms=duration_ms,
            undo_data=self.undo_data,
        )

        # Don't suppress exceptions
        return False


def record_operation(
    command: str,
    op_type: OperationType = OperationType.OTHER,
    host: str | None = None,
    app: str | None = None,
    tags: list[str] | None = None,
):
    """
    Decorator for recording CLI command execution.

    Usage:
        @record_operation("navig host list", op_type=OperationType.LOCAL_COMMAND)
        def host_list():
            ...
    """
    from functools import wraps

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # Build command string from function name and args
            full_command = command
            if kwargs:
                full_command += " " + " ".join(
                    f"--{k}={v}" for k, v in kwargs.items() if v is not None
                )

            with RecordedOperation(
                command=full_command,
                op_type=op_type,
                host=host,
                app=app,
                tags=tags,
            ) as rec:
                try:
                    result = func(*args, **kwargs)
                    rec.success = True
                    if isinstance(result, str):
                        rec.output = result
                    return result
                except Exception as e:
                    rec.success = False
                    rec.error = str(e)
                    raise

        return wrapper

    return decorator


def quick_record(
    command: str,
    host: str | None = None,
    success: bool = True,
    output: str = "",
    error: str = "",
    duration_ms: float = 0,
    op_type: OperationType = OperationType.OTHER,
):
    """
    Quick one-liner to record an operation after the fact.

    Usage:
        quick_record("navig host list", success=True, output="Listed 5 hosts")
    """
    recorder = get_operation_recorder()
    record = recorder.start_operation(
        command=command,
        operation_type=op_type,
        host=host,
    )
    return recorder.complete_operation(
        record=record,
        success=success,
        output=output,
        error=error,
        duration_ms=duration_ms,
    )
