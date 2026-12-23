"""Approval manager for dangerous operations."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from navig.core import incidents as _incidents
from navig.debug_logger import get_debug_logger

from . import journal as _journal
from . import resume as _resume
from .journal import RecentlyResolved as _RecentlyResolved
from .policies import ApprovalLevel, ApprovalPolicy, ApprovalStatus

if TYPE_CHECKING:
    from navig.gateway.audit_log import AuditLog
    from navig.gateway.server import NavigGateway

logger = get_debug_logger()

@dataclass
class ApprovalRequest:
    """A pending approval request."""

    id: str
    command: str
    level: ApprovalLevel
    description: str
    session_key: str
    channel: str
    user_id: str
    created_at: datetime = field(default_factory=datetime.now)
    expires_at: datetime | None = None
    status: ApprovalStatus = ApprovalStatus.PENDING

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "command": self.command,
            "level": self.level.value,
            "description": self.description,
            "session_key": self.session_key,
            "channel": self.channel,
            "user_id": self.user_id,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "status": self.status.value,
        }


def _record_incident(event: str, **data: object) -> None:
    """Best-effort incident write — an observation must never break an approval."""
    try:
        _incidents.record(event, **data)
    except Exception:  # noqa: BLE001
        pass


class ApprovalManager:
    """
    Manages approval flows for dangerous operations.

    Integrates with Gateway session context to route approval
    requests to the appropriate channel/user.
    """

    def __init__(
        self,
        gateway: "NavigGateway" | None = None,
        policy: ApprovalPolicy | None = None,
        audit_log: "AuditLog" | None = None,
    ):
        self.gateway = gateway
        self.policy = policy or ApprovalPolicy()
        self._audit_log: AuditLog | None = audit_log

        # Pending approvals by ID
        self._pending: dict[str, ApprovalRequest] = {}

        # Approval futures for async waiting
        self._futures: dict[str, asyncio.Future] = {}
        #: Ids the turn has already given up on. Without this, a human who answers late is
        #: reported as "request not found" and their tap does nothing, silently.
        self._recently_resolved = _RecentlyResolved()
        # Set by stop(): a request cancelled by shutdown was never answered, so its durable
        # records must survive for the restarted daemon to resolve.
        self._stopping = False

        # Cleanup task
        self._cleanup_task: asyncio.Task | None = None

        # Event callbacks
        self._on_request_callbacks: list = []

        # Registered handlers by name (e.g., 'gateway', 'telegram')
        self._handlers: dict[str, Any] = {}

    def set_audit_log(self, audit_log: "AuditLog") -> None:
        """Wire in the audit log (called from gateway after both are initialised)."""
        self._audit_log = audit_log

    def is_audit_log_live(self) -> bool:
        """Return True when the audit log is wired and its file is writable."""
        if self._audit_log is None:
            return False
        # Probe by checking the parent dir can be created / used
        try:
            path: Path = self._audit_log._path  # type: ignore[attr-defined]
            path.parent.mkdir(parents=True, exist_ok=True)
            return True
        except OSError:
            return False

    def set_auto_evolve(self, enabled: bool) -> None:
        """
        Toggle auto-evolve mode at runtime (called from the VS Code toggle).

        Refuses to enable when the audit log is not live — silent approvals
        without a trace are architecturally forbidden.
        """
        if enabled and not self.is_audit_log_live():
            raise RuntimeError(
                "Cannot enable auto-evolve: audit log is not live. "
                "Ensure ~/.navig/runtime/ is writable and audit_log is wired."
            )
        self.policy.auto_evolve_enabled = enabled
        logger.info("Auto-evolve %s", "ENABLED" if enabled else "DISABLED")
        if self._audit_log:
            self._audit_log.record(
                actor="navig-bridge:toggle",
                action="approval.auto_evolve.toggle",
                policy="allow",
                status="success",
                metadata={"enabled": enabled},
            )

    def register_handler(self, name: str, handler: Any) -> None:
        """Register an approval handler.

        Args:
            name: Handler identifier (e.g., 'gateway', 'telegram')
            handler: Handler instance with handle_request method
        """
        self._handlers[name] = handler
        logger.debug("Registered approval handler: %s", name)

    def unregister_handler(self, name: str) -> None:
        """Unregister an approval handler."""
        if name in self._handlers:
            del self._handlers[name]
            logger.debug("Unregistered approval handler: %s", name)

    def get_handler(self, name: str) -> Any | None:
        """Get a registered handler by name."""
        return self._handlers.get(name)

    async def start(self):
        """Start the approval manager."""
        self._stopping = False
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())
        logger.info("ApprovalManager started")

    async def stop(self):
        """Stop the approval manager."""
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass  # task cancelled; expected during shutdown

        # Cancel all pending futures
        self._stopping = True
        for future in self._futures.values():
            if not future.done():
                future.cancel()

        self._pending.clear()
        self._futures.clear()
        logger.info("ApprovalManager stopped")

    def on_request(self, callback: Callable):
        """Register callback for new approval requests."""
        self._on_request_callbacks.append(callback)

    async def request_approval(
        self,
        command: str,
        session_key: str = "cli:default",
        channel: str = "cli",
        user_id: str = "anonymous",
        description: str | None = None,
        on_created: Callable[[str], None] | None = None,
        resumable: bool = False,
        parameters: dict[str, Any] | None = None,
    ) -> bool:
        """
        Request approval for a command.

        Returns True if approved, False if denied/expired.
        Blocks until user responds or timeout.

        *on_created* is called with the request id once a request is actually
        pending (never for a short-circuit decision) — so a caller that cannot hold
        a connection open for the whole wait (the deck) can answer "pending" with
        that id while this coroutine keeps waiting in the background.

        *resumable* marks an agent-tool request: only then is a late Approve allowed to
        re-enter a turn (`approval.resume`). Missions, gateway policy checks and the generic
        approval API hold their own continuation, which is gone once they stop waiting — a
        resume record for them would start an unrelated agent turn, not the approved work.

        *parameters* are the gated tool call's arguments; they are kept with the
        resume record so a late approval re-authorises exactly that call.
        """
        if not self.policy.enabled:
            return True

        # Check auto-approve users
        if self.policy.is_user_auto_approved(user_id):
            logger.debug("Auto-approved (trusted user): %s", command)
            return True

        # Check auto-evolve (VS Code-side toggle) — gate: audit log must be live
        if self.policy.is_auto_evolve_allowed(command, self.is_audit_log_live()):
            logger.info("Auto-evolve approved: %s", command)
            if self._audit_log:
                self._audit_log.record(
                    actor=f"{channel}:{user_id}",
                    action="approval.auto_evolve",
                    policy="allow",
                    status="success",
                    raw_input=command,
                    metadata={"auto_evolve": True},
                )
            return True

        # Classify command
        level = self.policy.classify_command(command)

        # Auto-approve safe commands
        if level == ApprovalLevel.SAFE:
            logger.debug("Auto-approved (safe): %s", command)
            return True

        # Auto-deny never commands
        if level == ApprovalLevel.NEVER:
            logger.warning("Auto-denied (never): %s", command)
            return False

        # Create approval request
        request_id = str(uuid.uuid4())[:8]
        expires_at = datetime.now() + timedelta(seconds=self.policy.timeout_seconds)

        request = ApprovalRequest(
            id=request_id,
            command=command,
            level=level,
            description=description or f"Execute: {command}",
            session_key=session_key,
            channel=channel,
            user_id=user_id,
            expires_at=expires_at,
        )

        self._pending[request_id] = request
        _journal.record_pending(
            request_id,
            command=command,
            channel=channel,
            user_id=user_id,
            level=getattr(level, "name", str(level)),
            expires_at=getattr(expires_at, "timestamp", lambda: None)(),
        )
        # Enough to RE-ENTER a turn if this is answered after we stop waiting. Recorded
        # up-front because the answer may arrive when this frame is long gone.
        if resumable:
            _resume.record(
                request_id,
                session_key=session_key,
                channel=channel,
                user_id=user_id,
                tool_name=command,
                parameters=parameters,
            )

        # Operator-side narrator: approval requests are high-signal moments
        # (a human needs to look at this). Show a styled block with command +
        # classification so the operator can react without grepping logs.
        try:
            from navig.core import narrator
            narrator.blank()
            narrator.phase(f"Approval requested  ({request_id})", icon="shield")
            narrator.metrics([
                ("command", command[:80] + ("..." if len(command) > 80 else "")),
                ("level", level.name if hasattr(level, "name") else str(level)),
                ("channel", f"{channel}:{user_id}"),
                ("timeout_s", str(self.policy.timeout_seconds)),
            ])
            narrator.step("waiting for response...", icon="radio")
        except Exception:  # noqa: BLE001
            # Narrator output is best-effort, but a failure here means the operator
            # may not see the approval prompt — surface it instead of hiding it.
            logger.warning("Failed to render approval prompt", exc_info=True)

        # Create future for async waiting — get_running_loop() is the correct
        # API inside an async function (get_event_loop is deprecated in 3.10+).
        future = asyncio.get_running_loop().create_future()
        self._futures[request_id] = future

        # Notify callbacks
        for callback in self._on_request_callbacks:
            try:
                if inspect.iscoroutinefunction(callback):
                    await callback(request)
                else:
                    callback(request)
            except Exception as e:
                logger.error("Approval callback error: %s", e)
        if on_created is not None:
            try:
                on_created(request_id)
            except Exception as e:  # noqa: BLE001 — the wait below still decides
                logger.error("Approval on_created callback error: %s", e)

        # True when a timeout auto-approved: the caller proceeds with the action itself.
        auto_approved = False
        try:
            # Wait for response or timeout
            result = await asyncio.wait_for(future, timeout=self.policy.timeout_seconds)
            try:
                from navig.core import narrator
                narrator.verdict(
                    f"Approval {request_id}: " + ("APPROVED" if result else "DENIED"),
                    icon=("check" if result else "cross"),
                )
            except Exception:  # noqa: BLE001
                pass
            return result

        except asyncio.TimeoutError:
            # Timeout - apply default action
            request.status = ApprovalStatus.EXPIRED
            default_approve = self.policy.default_action == "approve"

            if level == ApprovalLevel.DANGEROUS:
                # Dangerous commands default to deny on timeout
                default_approve = False
            if self.policy.fail_closed_timeout:
                # security_level=high: an unanswered question is a blocked
                # packet — EVERY level denies on timeout, whatever
                # default_action says.
                default_approve = False
            auto_approved = default_approve

            logger.info(
                "Approval timeout for %s: %s",
                request_id,
                "approved" if default_approve else "denied",
            )
            # The narrator block below prints to a TERMINAL. Under the daemon there is
            # none, so the operator who was pinged on Telegram would otherwise learn
            # nothing at all. An incident reaches `navig doctor` and the notify path.
            _record_incident(
                _incidents.APPROVAL_EXPIRED,
                request_id=request_id,
                command=command[:200],
                channel=channel,
                user_id=user_id,
                auto="approved" if default_approve else "denied",
                timeout_s=self.policy.timeout_seconds,
            )
            try:
                from navig.core import narrator
                narrator.verdict(
                    f"Approval {request_id}: TIMEOUT -> " + ("approved" if default_approve else "denied"),
                    icon="warn",
                )
            except Exception:  # noqa: BLE001
                pass
            return default_approve

        except asyncio.CancelledError:
            # A shutdown is not a denial: nobody answered, and the restarted daemon must
            # still find the durable records when the operator does.
            request.status = (
                ApprovalStatus.EXPIRED if self._stopping else ApprovalStatus.DENIED
            )
            try:
                from navig.core import narrator
                narrator.verdict(f"Approval {request_id}: CANCELLED", icon="cross")
            except Exception:  # noqa: BLE001
                pass
            return False

        finally:
            # Cleanup. The id is remembered (bounded) so a late answer can be named rather
            # than reported as "not found", and the durable record is dropped so a restart
            # does not resurrect a request nobody is waiting on any more.
            pending = self._pending.pop(request_id, None)
            self._futures.pop(request_id, None)
            # `pending` is None when stop() already cleared the map — the request object
            # still carries the status this frame set.
            outcome = getattr(
                getattr(pending or request, "status", None), "name", "resolved"
            )
            self._recently_resolved.remember(
                request_id, outcome=outcome, command=command
            )
            if not self._stopping:
                _journal.clear_pending(request_id)
            # The resume record exists for the case where nobody answered in time. A turn
            # that reached a decision has already acted on it, so keeping the record would
            # let a stray late tap run the tool a SECOND time — and so would a timeout
            # that auto-approved, since the caller proceeded with the action.
            if outcome != "EXPIRED" or auto_approved:
                _resume.discard(request_id)

    def _answer_arrived_late(
        self,
        request_id: str,
        approved: bool,
        *,
        command: str,
        already: str,
        note: str,
    ) -> bool:
        """An answer arrived for a request nothing is waiting on any more.

        Returns True when the answer was ACCEPTED — an approval that started the resume, or
        a denial that consumed a durable record — so the caller can tell the operator their
        tap took effect rather than "not found" (which invites re-issuing a running action).

        Two ways in, one behaviour: the turn timed out while the daemon stayed up
        (`_recently_resolved`), or the daemon restarted and only the on-disk record is left.
        Either way the inline decision is gone, so an approval must RE-ENTER rather than be
        applied — and a denial must consume the record so a later tap cannot run the tool.

        Kept as one helper deliberately: when these were two copies, a fix to the resume
        path could land on one branch and silently leave the other on the old behaviour.
        """
        logger.warning("Approval %s %s", request_id, note)
        _record_incident(
            _incidents.APPROVAL_ANSWERED_TOO_LATE,
            request_id=request_id,
            command=command[:200],
            already=already,
            answered="approved" if approved else "denied",
        )
        if not approved:
            had_record = _resume.peek(request_id) is not None
            _resume.discard(request_id)
            return had_record
        if _resume.peek(request_id) is None:
            # Not an agent-tool request (or already consumed): nothing can be re-entered.
            return False
        # Re-enter in the background: `respond` is called from a channel callback (a
        # Telegram tap), and a turn can take minutes. `spawn` is the GC-safe
        # fire-and-forget helper — a bare create_task can be collected mid-flight.
        try:
            from navig.core.background import spawn

            spawn(_resume.resume_after_approval(request_id))
        except Exception:  # noqa: BLE001 — never break the callback
            logger.exception("Approval %s: could not start resume", request_id)
            return False
        return True

    async def respond(self, request_id: str, approved: bool, reason: str | None = None) -> bool:
        """
        Respond to an approval request.

        Args:
            request_id: The pending request to resolve.
            approved: True to approve, False to deny.
            reason: Optional human note (e.g. a denial reason from the deck);
                recorded in the audit log but does not change the boolean result.

        Returns True if request was found and responded to — including a late or
        post-restart answer that was accepted from the durable record (an approval that
        re-enters the turn, or a denial that consumed it). False means nothing took effect.
        """
        request = self._pending.get(request_id)
        if not request:
            # Tell "never heard of it" apart from "you answered too late". The second is a
            # human whose tap did nothing; saying so is the whole point.
            late = self._recently_resolved.get(request_id)
            if late is not None:
                return self._answer_arrived_late(
                    request_id,
                    approved,
                    command=str(late.get("command", "")),
                    already=str(late.get("outcome", "resolved")),
                    note=(
                        f"answered too late (already {late.get('outcome', 'resolved')}) "
                        "— the inline decision was NOT applied"
                    ),
                )
            else:
                # Nothing in memory — but `_recently_resolved` is in-memory too, so after a
                # DAEMON RESTART every id looks unknown while `resumable.json` on disk still
                # holds what was asked. Consulting it here is what makes the durable record
                # actually survive the restart it exists for; without this the operator taps
                # Approve after a restart and gets "request not found".
                durable = _resume.peek(request_id)
                if durable is not None:
                    return self._answer_arrived_late(
                        request_id,
                        approved,
                        command=str(durable.get("tool_name", "")),
                        already="lost_to_restart",
                        note=(
                            "answered after a restart — resolving from the durable record"
                        ),
                    )
                else:
                    logger.warning("Approval request not found: %s", request_id)
            return False

        request.status = ApprovalStatus.APPROVED if approved else ApprovalStatus.DENIED

        # Resolve the waiting future
        future = self._futures.get(request_id)
        if future and not future.done():
            future.set_result(approved)

        if self._audit_log:
            try:
                self._audit_log.record(
                    actor=f"{request.channel}:{request.user_id}",
                    action="approval.respond",
                    policy="allow" if approved else "deny",
                    status="success",
                    raw_input=request.command,
                    metadata={"approved": approved, "reason": reason or ""},
                )
            except Exception:  # noqa: BLE001 — audit is best-effort here
                logger.debug("approval respond audit failed", exc_info=True)

        logger.info(
            "Approval %s: %s%s",
            request_id,
            "approved" if approved else "denied",
            f" ({reason})" if reason else "",
        )
        return True

    def get_pending(self, channel: str | None = None, user_id: str | None = None) -> list:
        """Get pending approval requests, optionally filtered."""
        requests = list(self._pending.values())

        if channel:
            requests = [r for r in requests if r.channel == channel]

        if user_id:
            requests = [r for r in requests if r.user_id == user_id]

        return [r.to_dict() for r in requests]

    def list_pending(self) -> list:
        """List pending approval requests. Alias for testing compatibility."""
        return list(self._pending.values())

    def get_request(self, request_id: str) -> dict | None:
        """Get a specific request by ID."""
        request = self._pending.get(request_id)
        return request.to_dict() if request else None

    def format_approval_message(self, request: ApprovalRequest) -> str:
        """Format approval request as user-friendly message."""
        level_emoji = {
            ApprovalLevel.CONFIRM: "⚠️",
            ApprovalLevel.DANGEROUS: "🚨",
        }
        emoji = level_emoji.get(request.level, "❓")

        time_remaining = ""
        if request.expires_at:
            remaining = (request.expires_at - datetime.now()).total_seconds()
            if remaining > 0:
                time_remaining = f" (expires in {int(remaining)}s)"

        return (
            f"{emoji} **Approval Required**{time_remaining}\n\n"
            f"**Command:** `{request.command}`\n"
            f"**Level:** {request.level.value}\n"
            f"**ID:** `{request.id}`\n\n"
            f"Reply with `/approve {request.id}` or `/deny {request.id}`"
        )

    async def _cleanup_loop(self):
        """Periodically clean up expired requests."""
        while True:
            try:
                await asyncio.sleep(30)
                now = datetime.now()

                expired_ids = [
                    req_id
                    for req_id, req in self._pending.items()
                    if req.expires_at and req.expires_at < now
                ]

                for req_id in expired_ids:
                    request = self._pending.pop(req_id, None)
                    if request:
                        request.status = ApprovalStatus.EXPIRED

                    future = self._futures.pop(req_id, None)
                    if future and not future.done():
                        future.set_result(False)  # Deny on expiry

                if expired_ids:
                    logger.debug("Cleaned up %s expired approval requests", len(expired_ids))

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Approval cleanup error: %s", e)
