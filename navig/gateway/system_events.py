"""
System Events - Background task event queue

Handles:
- Event emission and subscription
- Event persistence for recovery
- Priority-based processing
- Event history
"""

import asyncio
import inspect
import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from navig.debug_logger import get_debug_logger

if TYPE_CHECKING:
    pass

logger = get_debug_logger()


class EventPriority(Enum):
    """Event priority levels."""

    LOW = 0
    NORMAL = 1
    HIGH = 2
    CRITICAL = 3


@dataclass
class SystemEvent:
    """A system event."""

    id: str
    event_type: str
    payload: dict[str, Any]
    priority: EventPriority
    timestamp: datetime
    processed: bool = False
    error: str | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "event_type": self.event_type,
            "payload": self.payload,
            "priority": self.priority.name,
            "timestamp": self.timestamp.isoformat(),
            "processed": self.processed,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SystemEvent":
        return cls(
            id=data["id"],
            event_type=data["event_type"],
            payload=data["payload"],
            priority=EventPriority[data["priority"]],
            timestamp=datetime.fromisoformat(data["timestamp"]),
            processed=data.get("processed", False),
            error=data.get("error"),
        )


# Event handler type
EventHandler = Callable[[SystemEvent], Any]


class SystemEventQueue:
    """
    Persistent event queue for background tasks.

    Features:
    - Priority-based processing
    - Event persistence to disk
    - Subscription model
    - Event history
    """

    def __init__(self, storage_path: Path, max_history: int = 1000):
        self.storage_path = storage_path
        self.max_history = max_history

        # Event queue (priority queue simulation)
        self._queue: asyncio.Queue = asyncio.Queue()

        # Pending events (not yet processed)
        self._pending: dict[str, SystemEvent] = {}

        # Event history
        self._history: list[SystemEvent] = []

        # Subscribers by event type
        self._subscribers: dict[str, list[EventHandler]] = {}

        # Wildcard subscribers (receive all events)
        self._wildcard_subscribers: list[EventHandler] = []

        # Running state
        self._running = False
        self._processor_task: asyncio.Task | None = None

        # Event counter for ID generation
        self._event_counter = 0
        # Set when the queue file exists but could not be read/parsed;
        # `_save_events` refuses while it stands so pending events survive.
        self._load_failed = False
        # True once a processor has run against this queue file. It is persisted, so
        # a backlog written AFTER that point is recovery data (a crash after emit(),
        # a handler cancelled at shutdown) and is replayed, not discarded as stale.
        self._processor_ran = False
        # Ids of the pending events read from disk: the only ones a replay queues —
        # events emitted earlier in THIS process are already in the live queue.
        self._loaded_ids: list[str] = []

        # Load persisted events
        self._load_events()

        # Register as the process-global queue so modules without a gateway
        # reference (e.g. channel ingestion) can emit deck events.
        global _GLOBAL_QUEUE
        _GLOBAL_QUEUE = self

    def _get_events_path(self) -> Path:
        return self.storage_path / "events.json"

    def _load_events(self) -> None:
        """Load pending events from disk.

        A failed READ must never become a destructive WRITE. This left `_pending`
        empty on any failure, and every mutation ends in `_save_events()`, whose
        atomic write then replaced the queue file with that empty set — silently
        dropping every event the operator had not yet seen. `_event_counter` reset
        to 0 with it, so `_generate_id` began re-issuing `evt_1_…` (the embedded
        timestamp makes an actual collision unlikely, but the counter is no longer
        monotonic across a failed load).

        `load_json_for_update` rides out transient locks and distinguishes "absent
        or genuinely empty" (safe to overwrite) from "has content but could not be
        read" (never overwrite); the failure is remembered so `_save_events` refuses.
        """
        from navig.core.json_io import JsonReadError, load_json_for_update

        self._load_failed = False
        events_path = self._get_events_path()

        try:
            data = load_json_for_update(events_path, default={})
        except JsonReadError as e:
            self._load_failed = True
            logger.error("Failed to load events: %s", e)
            return

        for event_data in data.get("pending", []):
            try:
                event = SystemEvent.from_dict(event_data)
            except Exception as e:  # noqa: BLE001 — one bad row must not drop the rest
                self._load_failed = True
                logger.error("Failed to load a pending event: %s", e)
                return
            self._pending[event.id] = event
            self._loaded_ids.append(event.id)

        self._event_counter = data.get("counter", 0)
        self._processor_ran = bool(data.get("processor_ran", False))
        if data:
            logger.info("Loaded %s pending events", len(self._pending))

    def _save_events(self) -> None:
        """Save pending events to disk. Refuses after a failed load.

        Recorded rather than silent — a queue that quietly stops persisting looks
        exactly like a queue that is empty. Runs on the gateway, so it must not raise.
        """
        if getattr(self, "_load_failed", False):
            from navig.core import incidents

            incidents.record(
                incidents.STORE_WRITE_REFUSED,
                store="system_events",
                path=str(self._get_events_path()),
            )
            logger.warning(
                "Refusing to persist events: %s could not be read, so writing now "
                "would drop every pending event it still holds.",
                self._get_events_path(),
            )
            return

        self.storage_path.mkdir(parents=True, exist_ok=True)

        data = {
            "counter": self._event_counter,
            "pending": [e.to_dict() for e in self._pending.values()],
            "processor_ran": self._processor_ran,
        }

        _events_file = self._get_events_path()
        _tmp_path: Path | None = None
        try:
            _fd, _tmp = tempfile.mkstemp(dir=_events_file.parent, suffix=".tmp")
            _tmp_path = Path(_tmp)
            with os.fdopen(_fd, "w", encoding="utf-8") as _fh:
                _fh.write(json.dumps(data, indent=2))
            os.replace(_tmp_path, _events_file)
            _tmp_path = None
        finally:
            if _tmp_path is not None:
                _tmp_path.unlink(missing_ok=True)

    def _generate_id(self) -> str:
        """Generate unique event ID."""
        self._event_counter += 1
        return f"evt_{self._event_counter}_{datetime.now().strftime('%Y%m%d%H%M%S')}"

    async def start(self, *, replay_pending: bool | None = True) -> None:
        """Start event processor.

        Args:
            replay_pending: Re-queue events persisted from earlier runs. Pass
                False when the backlog is known-stale (e.g. the processor was
                never running when they were emitted) — they are moved to
                history as discarded instead of bursting every live subscriber
                (SSE clients, the cloud uplink, the event bridge) at boot.
                Pass None to decide from the queue file: replay when a processor
                had already run against it (the backlog is recovery data),
                discard when it predates the processor ever running.
        """
        if self._running:
            return

        if replay_pending is None:
            replay_pending = self._processor_ran
        self._running = True
        self._processor_ran = True

        if replay_pending:
            # Queue the events persisted by earlier runs; ones emitted earlier in
            # this process are already queued, and queueing them again would
            # dispatch them twice.
            loaded = set(self._loaded_ids)
            for event in sorted(
                (e for e in self._pending.values() if e.id in loaded),
                key=lambda e: (e.priority.value, e.timestamp),
                reverse=True,  # Higher priority first
            ):
                await self._queue.put(event)
        elif self._pending:
            discarded = len(self._pending)
            for event in self._pending.values():
                event.processed = True
                event.error = "discarded: stale backlog (processor was not running when emitted)"
                self._history.append(event)
            self._pending.clear()
            # Events emitted earlier in THIS process (before start) sit in the
            # live queue too — drain them, or the processor would dispatch and
            # history the just-discarded events a second time.
            while not self._queue.empty():
                try:
                    self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            if len(self._history) > self.max_history:
                self._history = self._history[-self.max_history :]
            self._save_events()
            logger.warning(
                "Event queue discarded %s stale pending event(s) from earlier runs "
                "(kept in history, capped at %s)",
                discarded,
                self.max_history,
            )

        # Start processor
        self._processor_task = asyncio.create_task(self._process_loop())

        logger.info("Event queue started")

    async def stop(self) -> None:
        """Stop event processor."""
        self._running = False

        if self._processor_task:
            self._processor_task.cancel()
            try:
                await self._processor_task
            except asyncio.CancelledError:
                pass  # task cancelled; expected during shutdown

        # Save pending events
        self._save_events()

        logger.info("Event queue stopped")

    async def emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        priority: EventPriority = EventPriority.NORMAL,
    ) -> str:
        """
        Emit an event.

        Args:
            event_type: Type of event (e.g., 'host_check', 'config_reloaded')
            payload: Event data
            priority: Processing priority

        Returns:
            Event ID
        """
        event = SystemEvent(
            id=self._generate_id(),
            event_type=event_type,
            payload=payload or {},
            priority=priority,
            timestamp=datetime.now(),
        )

        # Add to pending
        self._pending[event.id] = event
        self._save_events()

        # Queue for processing
        await self._queue.put(event)

        logger.debug("Event emitted: %s (id=%s)", event_type, event.id)

        return event.id

    def subscribe(self, event_type: str, handler: EventHandler) -> None:
        """
        Subscribe to events of a specific type.

        Args:
            event_type: Event type to subscribe to, or '*' for all
            handler: Callback function
        """
        if event_type == "*":
            self._wildcard_subscribers.append(handler)
        else:
            if event_type not in self._subscribers:
                self._subscribers[event_type] = []
            self._subscribers[event_type].append(handler)

        logger.debug("Subscribed to event: %s", event_type)

    def unsubscribe(self, event_type: str, handler: EventHandler) -> None:
        """Unsubscribe from events."""
        if event_type == "*":
            if handler in self._wildcard_subscribers:
                self._wildcard_subscribers.remove(handler)
        else:
            if event_type in self._subscribers:
                if handler in self._subscribers[event_type]:
                    self._subscribers[event_type].remove(handler)

    async def _process_loop(self) -> None:
        """Main event processing loop."""
        while self._running:
            try:
                # Get event with timeout
                try:
                    event = await asyncio.wait_for(self._queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue

                await self._process_event(event)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Error in event processor: %s", e)

    async def _process_event(self, event: SystemEvent) -> None:
        """Process a single event."""
        logger.debug("Processing event: %s (id=%s)", event.event_type, event.id)

        handlers = []

        # Get type-specific handlers
        if event.event_type in self._subscribers:
            handlers.extend(self._subscribers[event.event_type])

        # Add wildcard handlers
        handlers.extend(self._wildcard_subscribers)

        # Call all handlers
        errors = []
        for handler in handlers:
            try:
                if inspect.iscoroutinefunction(handler):
                    await handler(event)
                else:
                    handler(event)
            except Exception as e:
                errors.append(str(e))
                logger.error("Handler error for %s: %s", event.event_type, e)

        # Mark as processed
        event.processed = True
        if errors:
            event.error = "; ".join(errors)

        # Move to history
        if event.id in self._pending:
            del self._pending[event.id]

        self._history.append(event)

        # Trim history
        if len(self._history) > self.max_history:
            self._history = self._history[-self.max_history :]

        self._save_events()

    # ── Public health accessors (status route / doctor) ──────────────
    # A stopped processor is silent by design: emit() succeeds, the queue
    # grows, nothing errors. These expose just enough state for a health
    # surface to notice without reaching into privates.

    @property
    def running(self) -> bool:
        """True while the background processor loop is draining the queue."""
        return self._running

    @property
    def pending_count(self) -> int:
        """Emitted-but-unprocessed events. Growth while not running means
        events are piling up undrained (the start()-never-called failure)."""
        return len(self._pending)

    @property
    def history_count(self) -> int:
        """Processed events retained in history (capped at max_history)."""
        return len(self._history)

    def get_pending(self) -> list[SystemEvent]:
        """Get all pending events."""
        return list(self._pending.values())

    def get_history(self, event_type: str | None = None, limit: int = 50) -> list[SystemEvent]:
        """Get event history."""
        events = self._history

        if event_type:
            events = [e for e in events if e.event_type == event_type]

        return events[-limit:]


# ── Process-global accessor ───────────────────────────────────
# Set in SystemEventQueue.__init__ so modules without a gateway reference
# (e.g. channel ingestion) can emit deck events best-effort.

_GLOBAL_QUEUE: "SystemEventQueue | None" = None


def get_system_events() -> "SystemEventQueue | None":
    """Return the process-global :class:`SystemEventQueue`, or ``None``."""
    return _GLOBAL_QUEUE


# Common event types
class EventTypes:
    """Standard event type constants."""

    # Host events
    HOST_CHECK = "host_check"
    HOST_DOWN = "host_down"
    HOST_UP = "host_up"
    HOST_DISK_WARNING = "host_disk_warning"
    HOST_DISK_OK = "host_disk_ok"
    HOST_MEMORY_WARNING = "host_memory_warning"
    HOST_MEMORY_OK = "host_memory_ok"
    HOST_CPU_WARNING = "host_cpu_warning"
    HOST_CPU_OK = "host_cpu_ok"

    # Certificate events
    CERT_EXPIRY_WARNING = "cert_expiry_warning"
    CERT_EXPIRED = "cert_expired"
    CERT_OK = "cert_ok"

    # Site uptime events (the site-probe monitor)
    SITE_DOWN = "site_down"
    SITE_UP = "site_up"

    # Service events
    SERVICE_DOWN = "service_down"
    SERVICE_UP = "service_up"
    SERVICE_RESTARTED = "service_restarted"

    # Configuration events
    CONFIG_RELOADED = "config_reloaded"
    CONFIG_ERROR = "config_error"

    # Session events
    SESSION_CREATED = "session_created"
    SESSION_EXPIRED = "session_expired"

    # Heartbeat events
    HEARTBEAT_START = "heartbeat_start"
    HEARTBEAT_COMPLETE = "heartbeat_complete"
    HEARTBEAT_FAILED = "heartbeat_failed"

    # Cron events
    CRON_JOB_START = "cron_job_start"
    CRON_JOB_COMPLETE = "cron_job_complete"
    CRON_JOB_FAILED = "cron_job_failed"

    # Notification events
    NOTIFICATION_SENT = "notification_sent"
    NOTIFICATION_SUPPRESSED = "notification_suppressed"

    # Workspace events
    WORKSPACE_FILE_CHANGED = "workspace_file_changed"


class SmartNotificationFilter:
    """
    Filters notifications based on context and patterns.

    Features:
    - HEARTBEAT_OK suppression
    - Duplicate suppression
    - Rate limiting
    - Priority-based delivery
    """

    def __init__(
        self,
        event_queue: SystemEventQueue,
        cooldown_seconds: int = 300,  # 5 minutes
        quiet_hours_enabled: bool = False,
        quiet_hours_start: int = 23,
        quiet_hours_end: int = 7,
        notifications_enabled: bool = True,
    ):
        self.event_queue = event_queue
        self.cooldown_seconds = cooldown_seconds
        self.quiet_hours_enabled = bool(
            quiet_hours_enabled
            if quiet_hours_enabled is not None
            else _env_bool("NAVIG_QUIET_HOURS_ENABLED", False)
        )
        self.quiet_hours_start = int(os.getenv("NAVIG_QUIET_HOURS_START", quiet_hours_start))
        self.quiet_hours_end = int(os.getenv("NAVIG_QUIET_HOURS_END", quiet_hours_end))
        self.notifications_enabled = bool(
            notifications_enabled
            if notifications_enabled is not None
            else _env_bool("NAVIG_NOTIFICATIONS_ENABLED", True)
        )

        # Track recent notifications for dedup
        self._recent: dict[str, datetime] = {}

        # Subscribe to notification events
        event_queue.subscribe(EventTypes.NOTIFICATION_SENT, self._on_notification)

    async def should_notify(
        self,
        notification_type: str,
        message: str,
        priority: EventPriority = EventPriority.NORMAL,
    ) -> bool:
        """
        Determine if a notification should be sent.

        Returns False for:
        - HEARTBEAT_OK messages
        - Duplicate messages within cooldown
        - Low priority during quiet hours
        """
        if not self.notifications_enabled:
            await self.event_queue.emit(
                EventTypes.NOTIFICATION_SUPPRESSED,
                {"reason": "notifications_disabled", "type": notification_type},
            )
            return False

        # Check for HEARTBEAT_OK
        if "HEARTBEAT_OK" in message:
            logger.debug("Suppressing HEARTBEAT_OK notification")
            await self.event_queue.emit(
                EventTypes.NOTIFICATION_SUPPRESSED,
                {"reason": "heartbeat_ok", "type": notification_type},
            )
            return False

        # Check for duplicates
        cache_key = f"{notification_type}:{hash(message)}"
        now = datetime.now()

        if cache_key in self._recent:
            last_sent = self._recent[cache_key]
            if (now - last_sent).total_seconds() < self.cooldown_seconds:
                logger.debug("Suppressing duplicate notification: %s", notification_type)
                await self.event_queue.emit(
                    EventTypes.NOTIFICATION_SUPPRESSED,
                    {"reason": "duplicate", "type": notification_type},
                )
                return False

        # Critical priority always goes through
        if priority == EventPriority.CRITICAL:
            return True

        # Quiet hours suppression for non-urgent traffic
        if self.quiet_hours_enabled and self._is_quiet_hours():
            if priority in (EventPriority.LOW, EventPriority.NORMAL):
                await self.event_queue.emit(
                    EventTypes.NOTIFICATION_SUPPRESSED,
                    {"reason": "quiet_hours", "type": notification_type},
                )
                return False

        return True

    async def notify(
        self,
        notification_type: str,
        message: str,
        channel: str,
        recipient: str,
        priority: EventPriority = EventPriority.NORMAL,
    ) -> bool:
        """
        Send a notification if it passes filters.

        Returns True if notification was sent.
        """
        if not await self.should_notify(notification_type, message, priority):
            return False

        # Record notification
        cache_key = f"{notification_type}:{hash(message)}"
        self._recent[cache_key] = datetime.now()

        # Emit event
        await self.event_queue.emit(
            EventTypes.NOTIFICATION_SENT,
            {
                "type": notification_type,
                "channel": channel,
                "recipient": recipient,
                "message_length": len(message),
            },
        )

        return True

    def _on_notification(self, event: SystemEvent) -> None:
        """Track sent notifications."""
        # Cleanup old entries
        now = datetime.now()
        old_keys = [
            k
            for k, v in self._recent.items()
            if (now - v).total_seconds() > self.cooldown_seconds * 2
        ]
        for k in old_keys:
            del self._recent[k]

    def _is_quiet_hours(self) -> bool:
        now_hour = datetime.now().hour
        start = self.quiet_hours_start % 24
        end = self.quiet_hours_end % 24
        if start == end:
            return False
        # Wrap-around window (e.g. 23 -> 7)
        if start > end:
            return now_hour >= start or now_hour < end
        return start <= now_hour < end


def _env_bool(name: str, default: bool) -> bool:
    from navig.core.coerce import coerce_bool

    return coerce_bool(os.getenv(name), default)
