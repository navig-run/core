"""
RuntimeStore — durable in-memory store for Node, Mission, and ExecutionReceipt.

Persistence: JSON files in ~/.navig/runtime/ (auto-created on first write).
Restart recovery: loaded from disk on init.

Thread safety: single-process access assumed (asyncio-friendly reads/writes),
except receipts: flush() folds in receipts another process wrote, under a
cross-process lock, so two concurrent `receipt record` runs both persist.
"""

from __future__ import annotations

import contextlib
import json
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

from navig.contracts.capability import TrustScore
from navig.contracts.execution_receipt import (
    ExecutionReceipt,
    ReceiptOutcome,
    result_digest,
    sign_receipt,
)
from navig.contracts.mission import CLAIM_KEY, Mission, MissionStatus
from navig.contracts.node import Node, NodeStatus
from navig.core.dict_utils import now_iso
from navig.core.yaml_io import atomic_write_text as _atomic_write_text
from navig.core.yaml_io import read_text_retrying
from navig.debug_logger import get_debug_logger
from navig.platform.paths import config_dir

logger = get_debug_logger()

def _default_store_dir() -> Path:
    """Resolve the runtime-store dir at CALL time — never import time.

    ``config_dir()`` honours ``NAVIG_CONFIG_DIR``; a module-level constant
    would freeze the real user home before test/daemon isolation applies,
    pointing the node/mission/receipt registry at the operator's real state
    (see ``navig/vault/migrate.py:_legacy_db_path``).
    """
    return config_dir() / "runtime"

# Terminal MissionStatus → ReceiptOutcome, for receipts the executor records
# directly on the timeout / cancel paths (succeed/fail go via complete_mission).
_STATUS_TO_OUTCOME = {
    MissionStatus.SUCCEEDED: ReceiptOutcome.SUCCEEDED,
    MissionStatus.FAILED: ReceiptOutcome.FAILED,
    MissionStatus.CANCELLED: ReceiptOutcome.CANCELLED,
    MissionStatus.TIMED_OUT: ReceiptOutcome.TIMED_OUT,
}


#: ``{process, pid}`` stamped by the executor of THIS process when it starts a mission.
RUNNER_KEY = "runner"
#: Identifies this process's lifetime. Boot recovery closes only missions some OTHER
#: (earlier) process started: a mission started here after recovery copied the active
#: set is live, not interrupted.
PROCESS_RUN_ID: str = uuid.uuid4().hex

#: ``{receipt_id, at}`` on a mission closed by :meth:`RuntimeStore.recover_interrupted`.
RECOVERY_KEY = "recovery"

#: How long a claim is honoured when the mission declares no timeout of its own.
DEFAULT_CLAIM_SECS: float = 600.0
#: Slack after a claim's own deadline before the Brain gives up on the claimant:
#: a node that is merely slow to report must not lose a mission it finished.
CLAIM_GRACE_SECS: float = 120.0


class StaleClaim(ValueError):
    """A completion presented a claim token that no longer owns the mission.

    Raised when the mission was re-queued and re-claimed by someone else, when the
    Brain already timed the claim out, or when the token never matched. A
    ``ValueError`` so callers that only know the state-machine error still refuse.
    """


@contextlib.contextmanager
def _dir_lock(directory: Path) -> Iterator[None]:
    """Exclusive cross-process lock on *directory*'s ``.flush.lock`` file."""
    with open(directory / ".flush.lock", "a+", encoding="utf-8") as fh:
        if sys.platform == "win32":
            import msvcrt  # noqa: PLC0415

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)  # retries ~10 s, then OSError
        else:
            import fcntl  # noqa: PLC0415

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                if sys.platform == "win32":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError as exc:  # closing the handle releases it anyway
                logger.debug("[RuntimeStore] unlock: %s", exc)


def _result_artifacts(result) -> dict:
    """Receipt artifacts for a mission result: its digest, so the signature covers it."""
    digest = result_digest(result)
    return {"result_digest": digest} if digest else {}


class RuntimeStore:
    """
    Central registry for Nodes, Missions, and ExecutionReceipts.

    Lifecycle:
        store = RuntimeStore()          # loads from disk automatically
        store.register_node(node)
        mission = store.create_mission(mission)
        store.advance_mission(mission_id, "running")
        receipt = store.complete_mission(mission_id, succeeded=True)
        store.flush()                   # write all to disk
    """

    def __init__(self, store_dir: Path | None = None) -> None:
        self._dir = Path(store_dir) if store_dir else _default_store_dir()
        self._nodes: dict[str, Node] = {}
        self._missions: dict[str, Mission] = {}
        self._receipts: dict[str, ExecutionReceipt] = {}
        # Files that EXIST on disk but could not be read/parsed (a transient
        # Windows lock that survived retries, or on-disk corruption). flush()
        # refuses to overwrite these — otherwise a failed READ becomes a
        # destructive WRITE that wipes the whole audit trail. See _load / flush.
        self._load_failed: set[str] = set()
        self._load()

    # ── Node CRUD ─────────────────────────────────────────────────────

    def register_node(self, node: Node) -> Node:
        self._nodes[node.node_id] = node
        return node

    def get_node(self, node_id: str) -> Node | None:
        return self._nodes.get(node_id)

    def list_nodes(
        self,
        status: NodeStatus | None = None,
    ) -> list[Node]:
        nodes = list(self._nodes.values())
        if status is not None:
            nodes = [n for n in nodes if n.status == status]
        return nodes

    def update_node(self, node: Node) -> None:
        if node.node_id not in self._nodes:
            raise KeyError(f"Node {node.node_id!r} not found")
        self._nodes[node.node_id] = node

    # ── Mission CRUD ──────────────────────────────────────────────────

    def create_mission(self, mission: Mission) -> Mission:
        self._missions[mission.mission_id] = mission
        return mission

    def get_mission(self, mission_id: str) -> Mission | None:
        return self._missions.get(mission_id)

    def list_missions(
        self,
        node_id: str | None = None,
        status: MissionStatus | None = None,
        limit: int = 100,
        capability: str | None = None,
    ) -> list[Mission]:
        missions = list(self._missions.values())
        if node_id:
            missions = [m for m in missions if m.node_id == node_id]
        if status:
            missions = [m for m in missions if m.status == status]
        if capability:
            # Before the limit: a caller looking for one capability must not have
            # its older matches crowded out by newer missions of other kinds.
            wanted = capability.lower()
            missions = [m for m in missions if (m.capability or "").lower() == wanted]
        # newest first
        missions.sort(key=lambda m: m.created_at, reverse=True)
        return missions[:limit]

    def advance_mission(self, mission_id: str, action: str) -> Mission:
        """
        Apply a lifecycle action to a Mission.

        action: "start" | "succeed" | "fail:<msg>" | "cancel:<reason>" | "timeout"

        The action is decided and persisted under the store lock against the record
        ON DISK, like a claim: applying it to this process's copy let a later merge
        adopt a further-along disk row (a node's claim or renewal) and silently drop
        an operator's acknowledged cancel. An invalid transition against the current
        record raises ``ValueError`` and writes nothing.
        """
        self._dir.mkdir(parents=True, exist_ok=True)
        with _dir_lock(self._dir):
            self._sync_missions_from_disk(strict=True)
            mission = self._advance_locked(mission_id, action)
            self._write_missions_locked()
            self._write_receipts_locked()
        return mission

    def _advance_locked(self, mission_id: str, action: str) -> Mission:
        mission = self.get_mission(mission_id)
        if mission is None:
            raise KeyError(f"Mission {mission_id!r} not found")
        was_terminal = mission.is_terminal
        if action == "start":
            mission.start()
        elif action == "timeout":
            mission.timeout()
        elif action.startswith("succeed"):
            result = action[8:] if len(action) > 8 else None
            mission.succeed(result)
        elif action.startswith("fail:"):
            mission.fail(action[5:])
        elif action.startswith("cancel:"):
            mission.cancel(action[7:])
        elif action == "cancel":
            mission.cancel()
        elif action == "retry":
            mission.retry()
        else:
            raise ValueError(f"Unknown mission action: {action!r}")
        if mission.is_terminal and not was_terminal:
            # Every terminal transition leaves a signed receipt — the public
            # advance route included, not only complete_mission's callers.
            self.record_receipt_from_mission(mission)
        return mission

    def claim_mission(
        self,
        mission_id: str,
        *,
        claimant: str,
        token: str | None = None,
        lease_secs: float | None = None,
        now: float | None = None,
    ) -> Mission:
        """Win ``queued`` → ``running`` for *claimant*, across processes, or raise.

        The compare-and-set runs under the store directory's lock against the copy
        ON DISK, and the result is written before the lock is released. Checking
        only this process's memory let two processes (the gateway and a
        ``navig missions work`` on the same machine) both "win" the same mission.

        *token* makes the claim idempotent: a claimant whose first request timed
        out after the server applied it retries with the same token and is told it
        already holds the mission, instead of losing it to itself. The claim carries
        a deadline (the mission's timeout, or :data:`DEFAULT_CLAIM_SECS`, plus
        :data:`CLAIM_GRACE_SECS`); :meth:`recover_interrupted` times out a claim
        past it. Raises ``KeyError`` (no such mission) or ``ValueError`` (not
        queued — somebody else owns it). An unreadable store raises ``OSError``:
        a claim that cannot see the record must not be granted.
        """
        token = token or uuid.uuid4().hex
        stamp = time.time() if now is None else now
        self._dir.mkdir(parents=True, exist_ok=True)
        with _dir_lock(self._dir):
            self._sync_missions_from_disk(strict=True)
            mission = self.get_mission(mission_id)
            if mission is None:
                raise KeyError(f"Mission {mission_id!r} not found")
            held = mission.claim
            if mission.status == MissionStatus.RUNNING and held.get("token") == token:
                return mission  # our own retried claim: already ours, nothing to apply
            mission.start()  # ValueError unless queued: the state machine decides
            window = float(lease_secs or mission.timeout_secs or DEFAULT_CLAIM_SECS)
            mission.metadata[CLAIM_KEY] = {
                "token": token,
                "claimant": claimant,
                "claimed_at": stamp,
                "deadline": stamp + window + CLAIM_GRACE_SECS,
                "completed": False,
            }
            self._write_missions_locked()
        return mission

    def renew_claim(
        self,
        mission_id: str,
        *,
        token: str,
        lease_secs: float | None = None,
        now: float | None = None,
    ) -> Mission:
        """Extend a live claim's deadline — the node's heartbeat for a long mission.

        Only the token that holds the RUNNING mission may renew it; anything else
        (expired and timed out, retried and re-claimed, finished) raises
        :class:`StaleClaim`, which is how a node learns to stop working on it. The
        new deadline is ``now + window + grace``, never shortened.
        """
        stamp = time.time() if now is None else now
        self._dir.mkdir(parents=True, exist_ok=True)
        with _dir_lock(self._dir):
            self._sync_missions_from_disk(strict=True)
            mission = self.get_mission(mission_id)
            if mission is None:
                raise KeyError(f"Mission {mission_id!r} not found")
            claim = mission.claim
            if mission.status != MissionStatus.RUNNING or claim.get("token") != token:
                raise StaleClaim(
                    f"Mission {mission_id!r} is no longer held by this claim "
                    f"(status {mission.status.value}); renewal refused"
                )
            window = float(lease_secs or mission.timeout_secs or DEFAULT_CLAIM_SECS)
            try:
                current = float(claim.get("deadline") or 0)
            except (TypeError, ValueError):
                current = 0.0
            claim["deadline"] = max(current, stamp + window + CLAIM_GRACE_SECS)
            claim["renewed_at"] = stamp
            mission.metadata[CLAIM_KEY] = claim
            # A renewal is a change other processes must adopt on merge, or a stale
            # flush would roll the deadline back and recovery would time it out.
            mission.metadata["revision"] = mission.revision + 1
            self._write_missions_locked()
        return mission

    def complete_mission(
        self,
        mission_id: str,
        succeeded: bool,
        result=None,
        error: str | None = None,
        *,
        claim_token: str | None = None,
    ) -> ExecutionReceipt:
        """
        Mark a mission complete and create its ExecutionReceipt atomically.
        Returns the receipt.

        With *claim_token* (a node finishing a mission it claimed) the completion is
        fenced on the claim: a token that no longer owns the mission raises
        :class:`StaleClaim`, and a REPEAT of a completion that already landed (its
        acknowledgment was lost and the node retried) returns the receipt that was
        signed the first time instead of failing or signing a second one.
        """
        if claim_token:
            return self._complete_claimed(
                mission_id, succeeded=succeeded, result=result, error=error, token=claim_token
            )
        mission = self.get_mission(mission_id)
        if mission is None:
            raise KeyError(f"Mission {mission_id!r} not found")
        return self._complete(mission, succeeded=succeeded, result=result, error=error)

    def _complete_claimed(
        self, mission_id: str, *, succeeded: bool, result, error: str | None, token: str
    ) -> ExecutionReceipt:
        self._dir.mkdir(parents=True, exist_ok=True)
        with _dir_lock(self._dir):
            self._sync_missions_from_disk(strict=True)
            mission = self.get_mission(mission_id)
            if mission is None:
                raise KeyError(f"Mission {mission_id!r} not found")
            claim = mission.claim
            if claim.get("token") != token:
                raise StaleClaim(
                    f"Mission {mission_id!r} is no longer held by this claim "
                    f"(status {mission.status.value}); the result was not recorded"
                )
            if mission.is_terminal:
                if not claim.get("completed"):
                    raise StaleClaim(
                        f"Mission {mission_id!r} was already closed as "
                        f"{mission.status.value} before this claim reported; the late "
                        "result was not recorded"
                    )
                self._ingest(
                    "receipts.json", self._receipts, ExecutionReceipt.from_dict, "receipt_id",
                    prefer_memory=True,
                )
                # Replay THIS attempt's receipt, by the id the claim recorded — never
                # "the latest receipt for the mission id": a retried mission also has
                # the previous attempt's receipt, and a crash between the two writes
                # below would otherwise acknowledge this attempt with that one.
                prior = self.get_receipt(str(claim.get("receipt_id") or ""))
                if prior is not None:
                    return prior  # a retried acknowledgment: replay, never re-sign
                receipt = self.record_receipt_from_mission(mission)  # its write was lost
                claim["receipt_id"] = receipt.receipt_id
                mission.metadata[CLAIM_KEY] = claim
            else:
                receipt = self._complete(mission, succeeded=succeeded, result=result, error=error)
                claim["completed"] = True
                claim["receipt_id"] = receipt.receipt_id
                mission.metadata[CLAIM_KEY] = claim
            # The verdict and its receipt land on disk together, before the answer is
            # sent: a crash after the reply must not leave a mission "completed" with
            # no receipt to replay.
            self._write_missions_locked()
            self._write_receipts_locked()
        return receipt

    def recover_interrupted(
        self,
        *,
        active: set[str] | frozenset[str] = frozenset(),
        boot: bool = False,
        now: float | None = None,
        run_id: str | None = None,
    ) -> list[Mission]:
        """Close RUNNING missions nobody is executing any more. Returns what it closed.

        * a **claimed** mission past its claim deadline is ``timed_out`` — the node
          disconnected or died; ``retry`` re-queues it under a fresh claim and the old
          token is then refused;
        * at **boot** (``boot=True``) an unclaimed RUNNING mission that an EARLIER
          process started (its ``runner`` stamp is not this process's
          :data:`PROCESS_RUN_ID`) and that is not in *active* is ``failed`` — the Brain
          stopped while it ran. A mission this process started is never closed here,
          even if it began after *active* was copied.

        Neither is re-run automatically: a mission may already have had side effects,
        and running it twice is worse than saying it was interrupted. Every closed
        mission leaves a signed receipt.
        """
        stamp = time.time() if now is None else now
        run_id = run_id or PROCESS_RUN_ID
        closed: list[Mission] = []
        self._dir.mkdir(parents=True, exist_ok=True)
        with _dir_lock(self._dir):
            self._sync_missions_from_disk(strict=True)
            self._ingest(
                "receipts.json", self._receipts, ExecutionReceipt.from_dict, "receipt_id",
                prefer_memory=True,
            )
            # A crash between the two writes below (missions first) leaves a mission
            # closed by recovery with no receipt on disk. The mission names the receipt
            # it was closed with, so the missing one is re-signed here, never lost.
            repaired = False
            for mission in self._missions.values():
                marker = mission.metadata.get(RECOVERY_KEY)
                if not isinstance(marker, dict) or not mission.is_terminal:
                    continue
                if self.get_receipt(str(marker.get("receipt_id") or "")) is None:
                    receipt = self.record_receipt_from_mission(mission)
                    mission.metadata[RECOVERY_KEY] = {**marker, "receipt_id": receipt.receipt_id}
                    repaired = True
            for mission in list(self._missions.values()):
                if mission.status != MissionStatus.RUNNING or mission.mission_id in active:
                    continue
                claim = mission.claim
                if claim:
                    try:
                        deadline = float(claim.get("deadline") or 0)
                    except (TypeError, ValueError):
                        deadline = 0.0
                    if stamp <= deadline:
                        continue  # the claimant still has time
                    mission.timeout()
                    mission.error = (
                        f"claim by {claim.get('claimant') or 'an unknown node'} expired "
                        "with no completion (the node disconnected or stopped)"
                    )
                elif boot:
                    runner = mission.metadata.get(RUNNER_KEY)
                    if isinstance(runner, dict) and runner.get("process") == run_id:
                        continue  # started by THIS process: live, whatever the snapshot said
                    mission.fail(
                        "interrupted: the Brain stopped while this mission was running; "
                        "it was not re-run automatically (retry it to run it again)"
                    )
                else:
                    continue
                receipt = self.record_receipt_from_mission(mission)
                mission.metadata[RECOVERY_KEY] = {"receipt_id": receipt.receipt_id, "at": stamp}
                closed.append(mission)
            if closed or repaired:
                self._write_missions_locked()
                self._write_receipts_locked()
        return closed

    def _complete(
        self, mission: Mission, *, succeeded: bool, result, error: str | None
    ) -> ExecutionReceipt:
        """Drive the succeed/fail transition and sign its receipt (in memory)."""
        if succeeded:
            mission.succeed(result)
            outcome = ReceiptOutcome.SUCCEEDED
        else:
            mission.fail(error or "unspecified error")
            outcome = ReceiptOutcome.FAILED

        receipt = ExecutionReceipt.from_mission(
            mission_id=mission.mission_id,
            node_id=mission.node_id or "",
            title=mission.title,
            capability=mission.capability,
            outcome=outcome,
            completed_at=mission.completed_at or now_iso(),
            started_at=mission.started_at,
            duration_secs=mission.duration_secs,
            error=mission.error,
            artifacts=_result_artifacts(result),
        )
        sign_receipt(receipt)
        self._receipts[receipt.receipt_id] = receipt
        return receipt

    def record_receipt_from_mission(
        self,
        mission: Mission,
        outcome: ReceiptOutcome | None = None,
    ) -> ExecutionReceipt:
        """Build + store an ExecutionReceipt for an already-terminal mission.

        Unlike ``complete_mission`` (which drives the succeed/fail transition
        itself), this does NOT mutate the mission — the caller has already moved
        it to its terminal state via ``mission.timeout()`` / ``mission.cancel()``.
        Used by the MissionExecutor for the TIMED_OUT / CANCELLED paths so every
        terminal mission leaves an audit receipt.
        """
        if outcome is None:
            outcome = _STATUS_TO_OUTCOME.get(mission.status, ReceiptOutcome.FAILED)
        receipt = ExecutionReceipt.from_mission(
            mission_id=mission.mission_id,
            node_id=mission.node_id or "",
            title=mission.title,
            capability=mission.capability,
            outcome=outcome,
            completed_at=mission.completed_at or now_iso(),
            started_at=mission.started_at,
            duration_secs=mission.duration_secs,
            error=mission.error,
            artifacts=_result_artifacts(mission.result),
        )
        sign_receipt(receipt)
        self._receipts[receipt.receipt_id] = receipt
        return receipt

    def record_receipt(self, receipt: ExecutionReceipt) -> ExecutionReceipt:
        """Store a pre-built ExecutionReceipt (append-only)."""
        self._receipts[receipt.receipt_id] = receipt
        return receipt

    # ── Receipt access ────────────────────────────────────────────────

    def get_receipt(self, receipt_id: str) -> ExecutionReceipt | None:
        return self._receipts.get(receipt_id)

    def list_receipts(
        self,
        node_id: str | None = None,
        mission_id: str | None = None,
        limit: int = 100,
    ) -> list[ExecutionReceipt]:
        receipts = list(self._receipts.values())
        if node_id:
            receipts = [r for r in receipts if r.node_id == node_id]
        if mission_id:
            receipts = [r for r in receipts if r.mission_id == mission_id]
        receipts.sort(key=lambda r: r.recorded_at, reverse=True)
        return receipts[:limit]

    # ── TrustScore computation ────────────────────────────────────────

    def compute_trust_score(self, node_id: str) -> TrustScore:
        receipts = self.list_receipts(node_id=node_id, limit=500)
        return TrustScore.compute(node_id, receipts)

    # ── Persistence ───────────────────────────────────────────────────

    def _collections(self):
        """(filename, in-memory dict, row→obj parser, id attribute) for each file.

        The dicts are returned by reference, so callers mutate the instance state.
        """
        return (
            ("nodes.json", self._nodes, Node.from_dict, "node_id"),
            ("missions.json", self._missions, Mission.from_dict, "mission_id"),
            ("receipts.json", self._receipts, ExecutionReceipt.from_dict, "receipt_id"),
        )

    def flush(self) -> None:
        """Write current state to disk.

        A collection whose on-disk file EXISTS but could not be read at load time
        is NOT overwritten here — writing our (necessarily partial) in-memory copy
        over it would destroy every row we failed to read, turning a transient read
        blip into a full wipe of the node/mission/receipt audit trail. Before
        skipping, we retry the read once: a lock may have cleared, in which case the
        on-disk rows are folded back in (in-session updates win) and we persist safely.
        """
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            with _dir_lock(self._dir):
                for name, target, parser, id_attr in self._collections():
                    if name == "missions.json":
                        # Missions are written by more than one process (the gateway,
                        # `navig missions work`, the MCP tools). Writing this process's
                        # copy wholesale rolled back another process's claim and dropped
                        # the missions it created: fold in every row whose revision is
                        # further along, and every row we have never seen.
                        self._sync_missions_from_disk(strict=False)
                    elif name in self._load_failed or name == "receipts.json":
                        # self-heal: the transient failure may be gone now. Receipts
                        # are append-only: fold in any another process wrote since we
                        # loaded, or last-writer-wins drops its signed verdict.
                        self._ingest(name, target, parser, id_attr, prefer_memory=True)
                    if name in self._load_failed:
                        logger.warning(
                            "[RuntimeStore] %s still unreadable — skipping write to "
                            "avoid overwriting unread data",
                            name,
                        )
                        continue
                    self._write_file(name, [obj.to_dict() for obj in target.values()])
        except Exception as e:
            logger.warning("[RuntimeStore] Flush failed: %s", e)

    def _sync_missions_from_disk(self, *, strict: bool) -> None:
        """Merge ``missions.json`` into memory. The caller holds the directory lock.

        A row on disk with a HIGHER revision replaces the in-memory copy *in place*
        (callers holding the object see the new state); a row we have never seen is
        added; on a tie this process's copy wins (it is the one being written).
        ``strict`` raises when the file exists but cannot be read — a claim must
        not be granted on a record it could not see.
        """
        name = "missions.json"
        try:
            rows = self._read_file(name)
        except Exception as exc:  # noqa: BLE001
            self._load_failed.add(name)
            if strict:
                raise OSError(f"{name} unreadable; refusing to decide on it: {exc}") from exc
            logger.warning("[RuntimeStore] %s unreadable (preserved on disk): %s", name, exc)
            return
        self._load_failed.discard(name)
        for raw in rows:
            try:
                disk = Mission.from_dict(raw)
            except Exception:  # noqa: BLE001 — one bad row must not drop the file
                continue
            mine = self._missions.get(disk.mission_id)
            if mine is None:
                self._missions[disk.mission_id] = disk
            elif disk.revision > mine.revision:
                vars(mine).update(vars(disk))

    def _write_missions_locked(self) -> None:
        self._write_file("missions.json", [m.to_dict() for m in self._missions.values()])

    def _write_receipts_locked(self) -> None:
        self._ingest(
            "receipts.json", self._receipts, ExecutionReceipt.from_dict, "receipt_id",
            prefer_memory=True,
        )
        if "receipts.json" not in self._load_failed:
            self._write_file("receipts.json", [r.to_dict() for r in self._receipts.values()])

    def _load(self) -> None:
        """Load state from disk. A missing file is an empty collection; a file that
        exists but is unreadable is recorded in ``_load_failed`` so flush() can't
        later wipe it (see flush)."""
        for name, target, parser, id_attr in self._collections():
            self._ingest(name, target, parser, id_attr)

    def _ingest(self, name, target, parser, id_attr, *, prefer_memory: bool = False) -> None:
        """Read one JSON file into ``target``, distinguishing 'absent' (→ empty,
        safe) from 'unreadable' (→ recorded in ``_load_failed``, never treated as
        empty). One malformed row is skipped, not fatal to the whole file."""
        try:
            rows = self._read_file(name)
        except Exception as e:  # noqa: BLE001 — file exists but unreadable/corrupt
            self._load_failed.add(name)
            logger.warning("[RuntimeStore] %s unreadable (preserved on disk): %s", name, e)
            return
        self._load_failed.discard(name)
        for raw in rows:
            try:
                obj = parser(raw)
                key = getattr(obj, id_attr)
                if prefer_memory and key in target:
                    continue  # keep the in-session copy over the stale on-disk one
                target[key] = obj
            except Exception:  # noqa: BLE001
                pass  # best-effort per row; one bad row must not drop the file

    def _write_file(self, name: str, data) -> None:
        path = self._dir / name
        _atomic_write_text(path, json.dumps(data, indent=2))

    def _read_file(self, name: str) -> list:
        """Parsed JSON list. ``[]`` for a genuinely-absent file; RAISES for a file
        that exists but can't be read/parsed (a transient lock that survived retries,
        or corruption) — the caller must never mistake 'unreadable' for 'empty',
        because collapsing the two is how a read blip becomes a data wipe."""
        path = self._dir / name
        if not path.exists():
            return []
        return json.loads(read_text_retrying(path))

    # ── Stats ─────────────────────────────────────────────────────────

    def stats(self) -> dict:
        return {
            "nodes": len(self._nodes),
            "missions": len(self._missions),
            "receipts": len(self._receipts),
        }

    def __repr__(self) -> str:
        s = self.stats()
        return (
            f"<RuntimeStore nodes={s['nodes']} missions={s['missions']} receipts={s['receipts']}>"
        )


# ── Singleton ──────────────────────────────────────────────────────────────────

_instance: RuntimeStore | None = None


def get_runtime_store() -> RuntimeStore:
    global _instance
    if _instance is None:
        _instance = RuntimeStore()
    return _instance


def reset_runtime_store(store_dir: Path | None = None) -> RuntimeStore:
    """Create a fresh store (use in tests)."""
    global _instance
    _instance = RuntimeStore(store_dir)
    return _instance


# ── Helpers ───────────────────────────────────────────────────────────────────

