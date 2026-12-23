"""
Proactive Engagement System — User State Tracker

Tracks operator state signals to enable context-aware proactive interactions:
- Activity patterns (last message, response times, active hours)
- Interaction sentiment (message tone, request complexity)
- Usage patterns (frequent commands, underused features, feature discovery)
- Temporal context (time of day, day of week, work patterns)

A session-scoped context awareness and HEARTBEAT.md
operator health monitoring, adapted for NAVIG's persistent daemon model.
"""

import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from navig.debug_logger import get_debug_logger
from navig.platform.paths import config_dir

logger = get_debug_logger()

# How old a state file must be before its (mtime, size, inode) stamp is trusted to change
# on every write: longer than any filesystem's timestamp granularity in use (1s on
# ext3/HFS+, the scheduler tick on NTFS).
_STAMP_SETTLE_SECONDS = 2.0


class OperatorState(Enum):
    """Current operator state inference."""

    UNKNOWN = "unknown"
    ACTIVE = "active"  # Interacting right now
    IDLE = "idle"  # No recent activity (<2h)
    AWAY = "away"  # No activity for hours
    DEEP_WORK = "deep_work"  # Long session, minimal chat
    JUST_ARRIVED = "just_arrived"  # First message after long gap
    WINDING_DOWN = "winding_down"  # Late hours, decreasing activity


class TimeOfDay(Enum):
    """Time-of-day classification."""

    EARLY_MORNING = "early_morning"  # 05:00-08:00
    MORNING = "morning"  # 08:00-12:00
    AFTERNOON = "afternoon"  # 12:00-17:00
    EVENING = "evening"  # 17:00-21:00
    NIGHT = "night"  # 21:00-00:00
    LATE_NIGHT = "late_night"  # 00:00-05:00


@dataclass
class UserPreferences:
    """Per-user preferences persisted across sessions."""

    # The canonical AGENT mode (standard | creative). Legacy focus-mode ids
    # (work/deep-focus/planning/creative/relax/sleep) migrate to "standard" on
    # load — see `_load_state`. A stored "creative" from the OLD system becomes
    # "standard"; only a write made under this schema keeps "creative".
    chat_mode: str = "standard"
    # True once this file has been through the agent-mode migration. Without it,
    # a stored value is pre-migration and "creative" means the retired tone mode.
    mode_migrated: bool = False
    verbosity: str = "normal"  # brief, normal, detailed
    voice_enabled: bool = False  # Whether voice responses are on
    quiet_hours_start: int = 23  # 24h format  (hour to START quiet)
    quiet_hours_end: int = 7  # 24h format  (hour to END quiet)
    autonomy_level: str = "balanced"  # cautious, balanced, autonomous
    notifications_enabled: bool = True
    # Do-not-disturb, decoupled from the agent mode: a migrated deep-focus/sleep
    # user stays held; `chat_mode` itself never gates suppression anymore.
    dnd_enabled: bool = False

    # Valid values for each field
    _VALID_MODES = ("standard", "creative")
    _VALID_VERBOSITY = ("brief", "normal", "detailed")
    _VALID_AUTONOMY = ("cautious", "balanced", "autonomous")
    # The retired focus-mode vocabulary — named only so load-migration can map
    # every one of these (including the old "creative") onto "standard".
    _LEGACY_MODES = ("work", "deep-focus", "planning", "creative", "relax", "sleep")
    # Legacy modes that held notifications; their users migrate with DND armed.
    _LEGACY_DND_MODES = ("deep-focus", "sleep")


@dataclass
class InteractionRecord:
    """A single interaction event."""

    timestamp: float
    message_type: str  # 'command', 'chat', 'greeting', 'question'
    command: str | None = None
    response_time_ms: float | None = None
    sentiment: str | None = None  # 'positive', 'neutral', 'frustrated'


@dataclass
class UsageStats:
    """Aggregated usage statistics."""

    total_messages: int = 0
    total_commands: int = 0
    command_counts: dict[str, int] = field(default_factory=dict)
    first_seen: float | None = None
    last_seen: float | None = None
    active_days: int = 0
    avg_session_length_min: float = 0.0
    peak_hours: list[int] = field(default_factory=list)
    features_used: dict[str, int] = field(default_factory=dict)
    last_greeting: float | None = None
    last_checkin: float | None = None
    last_capability_promo: float | None = None
    last_feedback_ask: float | None = None
    last_idle_nudge: float | None = None  # BUG-3: own cooldown bucket
    last_wrapup: float | None = None      # BUG-3: own cooldown bucket
    feedback_responses: list[dict[str, Any]] = field(default_factory=list)


class UserStateTracker:
    """
    Tracks and infers operator state for proactive engagement decisions.

    This is the sensory layer — it observes interaction patterns and maintains
    a live model of the user's current state, without initiating any actions.
    The EngagementCoordinator reads this state to decide what proactive
    actions to take.
    """

    # BUG-10: operator-state thresholds as class constants (single source of truth)
    IDLE_THRESHOLD_MIN: int = 15
    AWAY_THRESHOLD_HOURS: int = 1
    JUST_ARRIVED_THRESHOLD_HOURS: int = 2

    def __init__(self, state_dir: Path | None = None):
        self.state_dir = state_dir or config_dir() / "engagement"
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # In-memory state
        self._interactions: list[InteractionRecord] = []
        self._max_interactions = 500
        self.stats = UsageStats()
        self.preferences = UserPreferences()
        # Set when the state file exists but could not be read/parsed; `_save_state`
        # refuses while it stands, so defaults never replace real preferences.
        self._load_failed = False

        # Active hours configuration (24h format)
        self.active_hours_start = 8  # 8 AM
        self.active_hours_end = 23  # 11 PM
        self.timezone_offset = 0  # Hours from UTC

        # Load persisted state
        self._load_state()

    def record_interaction(
        self,
        message_type: str = "chat",
        command: str | None = None,
        response_time_ms: float | None = None,
        sentiment: str | None = None,
    ):
        """Record a user interaction event."""
        now = time.time()

        record = InteractionRecord(
            timestamp=now,
            message_type=message_type,
            command=command,
            response_time_ms=response_time_ms,
            sentiment=sentiment,
        )
        self._interactions.append(record)

        # Trim old interactions
        if len(self._interactions) > self._max_interactions:
            self._interactions = self._interactions[-self._max_interactions :]

        # Update stats
        self.stats.total_messages += 1
        if not self.stats.first_seen:
            self.stats.first_seen = now
        self.stats.last_seen = now

        if message_type == "command" and command:
            self.stats.total_commands += 1
            self.stats.command_counts[command] = self.stats.command_counts.get(command, 0) + 1

            # Track feature usage (group by command category)
            feature = command.split()[0] if command else "unknown"
            self.stats.features_used[feature] = self.stats.features_used.get(feature, 0) + 1

        # Track peak hours
        hour = datetime.fromtimestamp(now).hour
        if hour not in self.stats.peak_hours:
            # Keep top 5 peak hours based on interaction count
            hour_counts: dict[int, int] = {}
            for rec in self._interactions:
                h = datetime.fromtimestamp(rec.timestamp).hour
                hour_counts[h] = hour_counts.get(h, 0) + 1
            self.stats.peak_hours = sorted(
                hour_counts.keys(), key=lambda h: hour_counts[h], reverse=True
            )[:5]

        # BUG-5: always flush last_seen immediately for restart resilience
        self._flush_last_seen()

        # Auto-save periodically (every 50 interactions)
        if self.stats.total_messages % 50 == 0:
            self._save_state()

    @contextmanager
    def proactive_send_lock(self) -> Iterator[None]:
        """Serialise "is the cooldown over?" + "record the send" across PROCESSES.

        `_refresh_proactive_timestamps` makes SEQUENTIAL decisions in two processes
        agree, but not CONCURRENT ones: the gateway scheduler and the worker's
        proactive engine can both read the old stamp before either records, and both
        send. Holding this lock from the cooldown check through
        `record_proactive_event` makes the second process see the first one's send.

        Best effort, like `navig.telegram.daily_once`: a lock that cannot be taken
        degrades to the previous (unlocked) behaviour, never a failed tick.
        """
        handle = None
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            handle = open(self.state_dir / "user_state.json.lock", "a+b")  # noqa: SIM115
            if sys.platform == "win32":
                import msvcrt  # noqa: PLC0415

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)  # ~10 s, then OSError
            else:
                import fcntl  # noqa: PLC0415

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except OSError as exc:
            logger.debug("proactive send lock unavailable, deciding unlocked: %s", exc)
            if handle is not None:
                handle.close()
                handle = None
        try:
            yield
        finally:
            if handle is not None:
                try:
                    if sys.platform == "win32":
                        import msvcrt  # noqa: PLC0415

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl  # noqa: PLC0415

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass  # closing the handle releases it anyway
                handle.close()

    def record_proactive_event(self, event_type: str):
        """Record when a proactive event was sent (to prevent spamming)."""
        now = time.time()
        if event_type == "greeting":
            self.stats.last_greeting = now
        elif event_type == "checkin":
            self.stats.last_checkin = now
        elif event_type == "capability_promo":
            self.stats.last_capability_promo = now
        elif event_type == "feedback_ask":
            self.stats.last_feedback_ask = now
        elif event_type == "idle_nudge":  # BUG-3: own bucket
            self.stats.last_idle_nudge = now
        elif event_type == "wrapup":      # BUG-3: own bucket
            self.stats.last_wrapup = now
        self._save_state()

    def record_feedback(self, feedback: str, rating: int | None = None):
        """Record user feedback from self-improvement dialogue."""
        self.stats.feedback_responses.append(
            {
                "timestamp": time.time(),
                "feedback": feedback,
                "rating": rating,
            }
        )
        # Keep last 20 feedback entries
        if len(self.stats.feedback_responses) > 20:
            self.stats.feedback_responses = self.stats.feedback_responses[-20:]
        self._save_state()

    def get_operator_state(self) -> OperatorState:
        """Infer current operator state from interaction patterns."""
        now = time.time()

        if not self.stats.last_seen:
            return OperatorState.UNKNOWN

        gap_seconds = now - self.stats.last_seen
        gap_minutes = gap_seconds / 60
        gap_hours = gap_seconds / 3600

        # Just arrived: first message after 2+ hour gap
        if gap_hours >= self.JUST_ARRIVED_THRESHOLD_HOURS:
            return OperatorState.JUST_ARRIVED

        # Away: no activity for 1-2 hours
        if gap_hours >= self.AWAY_THRESHOLD_HOURS:
            return OperatorState.AWAY

        # Check for deep work pattern: long session, few messages
        recent = [r for r in self._interactions if now - r.timestamp < 3600]
        if len(recent) >= 3:
            # Active for 1+ hour but low message rate = deep work
            time_span = now - recent[0].timestamp
            if time_span > 3600 and len(recent) < 10:
                return OperatorState.DEEP_WORK

        # Winding down: late hours + decreasing activity
        hour = datetime.fromtimestamp(now).hour
        if hour >= 21 or hour < 5:
            if gap_minutes > 15:
                return OperatorState.WINDING_DOWN

        # Idle: no activity for N minutes
        if gap_minutes >= self.IDLE_THRESHOLD_MIN:
            return OperatorState.IDLE

        return OperatorState.ACTIVE

    def get_time_of_day(self) -> TimeOfDay:
        """Get current time-of-day classification."""
        hour = datetime.now().hour
        if 5 <= hour < 8:
            return TimeOfDay.EARLY_MORNING
        elif 8 <= hour < 12:
            return TimeOfDay.MORNING
        elif 12 <= hour < 17:
            return TimeOfDay.AFTERNOON
        elif 17 <= hour < 21:
            return TimeOfDay.EVENING
        elif 21 <= hour < 24:
            return TimeOfDay.NIGHT
        else:
            return TimeOfDay.LATE_NIGHT

    def is_within_active_hours(self) -> bool:
        """Check if current time is within configured active hours."""
        hour = datetime.now().hour
        return self.active_hours_start <= hour < self.active_hours_end

    #: The six proactive-send timestamps. Every one is written by
    #: `record_proactive_event` and read by `hours_since`, so every one has the
    #: cross-process staleness described on `_refresh_proactive_timestamps`.
    _PROACTIVE_STAMPS = (
        "last_greeting",
        "last_checkin",
        "last_capability_promo",
        "last_feedback_ask",
        "last_idle_nudge",
        "last_wrapup",
    )

    def _refresh_proactive_timestamps(self) -> None:
        """Adopt any proactive-send timestamp that is NEWER on disk than in memory.

        The cooldowns are per-PROCESS, and NAVIG runs more than one process.
        Measured on the operator's own daemon - two greetings three seconds apart,
        both `state=just_arrived`, against a 12-hour cooldown:

            21:28:10 [navig.agent.proactive.engagement] Proactive engagement: greeting
            21:28:13 [navig.agent.proactive.engagement] Proactive engagement: greeting

        `get_engagement_coordinator` is a "process-level singleton" over a MODULE
        global, which protects the two in-process callers (`proactive/engine.py` and
        `gateway/notifications.py`) from each other and protects nothing at all from
        a second interpreter. The supervisor spawns `navig.daemon.telegram_worker`
        alongside `navig gateway start`, and that worker builds its own
        `NavigGateway`, so two processes each hold their own tracker.

        The WRITE side was already correct: `record_proactive_event` calls
        `_save_state()` immediately, so a send reaches disk at once. The READ side
        was the gap - `_load_state()` runs once, in `__init__`, so each process
        decided from the snapshot it happened to take at ITS OWN startup. Process A
        greeted and persisted; process B consulted a `last_greeting` from before A
        started, saw no greeting, and greeted again.

        Three properties make this safe to call on every read:

        - It takes the MAX of memory and disk, never simply what disk says. A
          timestamp may only move FORWARD, so a stale or partially-written file can
          never move a cooldown backwards and cause *more* messages, which is the
          failure this exists to prevent. It also cannot lose a send this process
          just made but has not re-read.
        - A failed read leaves memory UNTOUCHED. This module's own history is the
          reason to say so explicitly: `_load_state` carries a docstring about a
          failed READ becoming a destructive WRITE, and this must not reopen it. It
          reads the six timestamps and nothing else - never `preferences`, which is
          what carried `autonomy_level` and `quiet_hours_*` into that incident.
        - It re-reads only when the file's stamp (mtime, size, inode) has changed,
          so the common tick costs one `stat()`.
        """
        state_file = self.state_dir / "user_state.json"
        try:
            st = state_file.stat()
        except OSError:
            return  # absent or unreadable - keep what we hold
        # Size rides along with mtime because a filesystem's timestamp granularity
        # can be coarser than the gap between two writes (1s on ext3/HFS+), and the
        # race being fixed here is measured in seconds. The file identity rides too:
        # `_save_state` lands every write with `os.replace`, so each one is a new
        # inode / file id even when its mtime and size collide with the last.
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        # ...and neither tells two writes apart until the clock has MOVED between
        # them. Two same-length writes inside one tick leave an identical stamp, and
        # on Windows the tick is whatever the busiest process asked for - 1ms with a
        # browser open, 15.6ms without. Measured: 300 back-to-back atomic writes
        # never collided at 1ms; the suite's "second send was not adopted" flake is
        # what a collision looks like. So the stamp is only trusted once the file is
        # older than the coarsest granularity it could be sitting on; inside that
        # window the read is a few hundred bytes of JSON, once per heartbeat.
        settled = (time.time() - st.st_mtime) > _STAMP_SETTLE_SECONDS
        if settled and stamp == getattr(self, "_stamps_mtime", None):
            return

        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            stats = data.get("stats") or {}
            if not isinstance(stats, dict):
                return
        except (OSError, ValueError) as exc:
            # Deliberately NOT recorded as a load failure: we changed nothing, and
            # `_load_failed` gates the write paths.
            logger.debug("could not refresh proactive timestamps: %s", exc)
            return

        # Only mark the file consumed once it has actually been parsed, or an
        # unreadable moment would be remembered as "already up to date". And only
        # remember a SETTLED stamp: one read inside the window can be followed by a
        # same-size write in the same tick, and caching it would serve that write's
        # stale predecessor forever once the file settles.
        self._stamps_mtime = stamp if settled else None

        for attr in self._PROACTIVE_STAMPS:
            on_disk = stats.get(attr)
            if not isinstance(on_disk, (int, float)):
                continue
            in_memory = getattr(self.stats, attr, None)
            if in_memory is None or on_disk > in_memory:
                setattr(self.stats, attr, float(on_disk))

    def hours_since(self, event_type: str) -> float | None:
        """Get hours since a specific proactive event type.

        Consults disk first: another NAVIG process may have sent this very event
        since we loaded our state. See `_refresh_proactive_timestamps`.
        """
        self._refresh_proactive_timestamps()
        now = time.time()
        ts = None
        if event_type == "greeting":
            ts = self.stats.last_greeting
        elif event_type == "checkin":
            ts = self.stats.last_checkin
        elif event_type == "capability_promo":
            ts = self.stats.last_capability_promo
        elif event_type == "feedback_ask":
            ts = self.stats.last_feedback_ask
        elif event_type == "idle_nudge":      # BUG-3: own bucket
            ts = self.stats.last_idle_nudge
        elif event_type == "wrapup":          # BUG-3: own bucket
            ts = self.stats.last_wrapup
        elif event_type == "last_interaction":
            ts = self.stats.last_seen

        if ts is None:
            return None
        return (now - ts) / 3600

    def get_underused_features(self, known_features: list[str]) -> list[str]:
        """Identify features the user hasn't tried or rarely uses."""
        used = set(self.stats.features_used.keys())
        never_used = [f for f in known_features if f not in used]

        # Also find features used < 3 times
        rarely_used = [
            f for f, count in self.stats.features_used.items() if count < 3 and f in known_features
        ]

        return never_used + rarely_used

    def get_frequent_commands(self, top_n: int = 5) -> list[tuple]:
        """Get most frequently used commands."""
        sorted_cmds = sorted(self.stats.command_counts.items(), key=lambda x: x[1], reverse=True)
        return sorted_cmds[:top_n]

    # ── Preference management ──────────────────────────────────

    def set_preference(self, key: str, value: Any) -> bool:
        """Set a user preference. Returns True if value was valid and set."""
        if key == "chat_mode":
            if value not in UserPreferences._VALID_MODES:
                return False
            self.preferences.chat_mode = value
            # A write under the new vocabulary is itself proof the migration
            # happened — a later load must never re-map this "creative" to
            # "standard" (that would silently switch capability authoring off).
            self.preferences.mode_migrated = True
        elif key == "verbosity":
            if value not in UserPreferences._VALID_VERBOSITY:
                return False
            self.preferences.verbosity = value
        elif key == "voice_enabled":
            self.preferences.voice_enabled = bool(value)
        elif key == "quiet_hours_start":
            self.preferences.quiet_hours_start = int(value) % 24
        elif key == "quiet_hours_end":
            self.preferences.quiet_hours_end = int(value) % 24
        elif key == "autonomy_level":
            if value not in UserPreferences._VALID_AUTONOMY:
                return False
            self.preferences.autonomy_level = value
        elif key == "notifications_enabled":
            self.preferences.notifications_enabled = bool(value)
        elif key == "dnd_enabled":
            from navig.core.coerce import coerce_bool

            self.preferences.dnd_enabled = coerce_bool(value, default=False)
        else:
            return False
        self._save_state()
        return True

    def get_preference(self, key: str, default: Any = None) -> Any:
        """Get a user preference by key."""
        return getattr(self.preferences, key, default)

    def is_quiet_hours(self) -> bool:
        """Check if current time falls within quiet hours."""
        hour = datetime.now().hour
        start = self.preferences.quiet_hours_start
        end = self.preferences.quiet_hours_end
        if start <= end:
            return start <= hour < end
        else:
            # Wraps midnight: e.g. 23..07
            return hour >= start or hour < end

    def is_do_not_disturb(self) -> bool:
        """True when DND is armed or notifications are disabled.

        Decoupled from the agent mode (2026-10-20): the retired focus modes
        deep-focus/sleep used to gate this; suppression now hangs off the
        dedicated ``dnd_enabled`` preference so Standard/Creative never change
        whether notifications are held.
        """
        if not self.preferences.notifications_enabled:
            return True
        return bool(self.preferences.dnd_enabled)

    def should_suppress_notification(self, priority: int = 2) -> bool:
        """
        Whether a notification with this priority level should be suppressed.
        Priority: 1=LOW, 2=NORMAL, 3=HIGH, 4=CRITICAL
        Returns True if notification should be held/suppressed.
        """
        # CRITICAL always goes through
        if priority >= 4:
            return False
        # DND blocks everything except CRITICAL
        if self.is_do_not_disturb():
            return True
        # Quiet hours block LOW and NORMAL
        if self.is_quiet_hours() and priority <= 2:
            return True
        return False

    def _flush_last_seen(self) -> None:
        """Write only last_seen to a lightweight sidecar for restart resilience (BUG-5).

        The SECOND writer of `self.stats`, and it needs the same refusal as
        `_save_state` — harden one path into a destructive write and you must
        enumerate every path into it. After a failed load `stats.last_seen` is the
        `None` default, so this wrote `{"last_seen": null}` over the sidecar. That
        file exists precisely as the recovery mirror for a restart, so wiping it
        removes the fallback at the moment it is most likely to be needed.
        """
        if getattr(self, "_load_failed", False):
            return
        sidecar = self.state_dir / "last_seen.json"
        try:
            _tmp_path: Path | None = None
            try:
                _fd, _tmp = tempfile.mkstemp(dir=sidecar.parent, suffix=".tmp")
                _tmp_path = Path(_tmp)
                with os.fdopen(_fd, "w", encoding="utf-8") as _fh:
                    _fh.write(json.dumps({"last_seen": self.stats.last_seen}))
                os.replace(_tmp_path, sidecar)
                _tmp_path = None
            finally:
                if _tmp_path is not None:
                    _tmp_path.unlink(missing_ok=True)
        except Exception as e:
            logger.debug("Failed to flush last_seen sidecar: %s", e)

    def _load_state(self):
        """Load persisted state from disk.

        A failed READ must never become a destructive WRITE. `stats` and
        `preferences` are already defaults from ``__init__``, so any failure here
        left this tracker holding a factory-fresh copy — and all four `_save_state()`
        callers then wrote that over the operator's real file. What is lost is not
        just history: `preferences` carries `autonomy_level`, `quiet_hours_*` and
        `notifications_enabled`, so one transient lock silently CHANGED HOW THE AGENT
        BEHAVES — back to acting at "balanced" autonomy and messaging outside the
        quiet hours the operator had set.

        `load_json_for_update` rides out transient locks and distinguishes "absent or
        genuinely empty" (safe to overwrite) from "has content but could not be read"
        (never overwrite). Note it deliberately QUARANTINES invalid JSON to
        ``*.corrupt`` and returns the default rather than raising: those bytes are
        already preserved on disk, and refusing forever would wedge the store.
        """
        from navig.core.json_io import JsonReadError, load_json_for_update

        state_file = self.state_dir / "user_state.json"
        sidecar = self.state_dir / "last_seen.json"
        resave = False
        if state_file.exists():
            try:
                data = load_json_for_update(state_file, default={})
                stats = data.get("stats", {})
                self.stats = UsageStats(
                    total_messages=stats.get("total_messages", 0),
                    total_commands=stats.get("total_commands", 0),
                    command_counts=stats.get("command_counts", {}),
                    first_seen=stats.get("first_seen"),
                    last_seen=stats.get("last_seen"),
                    active_days=stats.get("active_days", 0),
                    avg_session_length_min=stats.get("avg_session_length_min", 0.0),
                    peak_hours=stats.get("peak_hours", []),
                    features_used=stats.get("features_used", {}),
                    last_greeting=stats.get("last_greeting"),
                    last_checkin=stats.get("last_checkin"),
                    last_capability_promo=stats.get("last_capability_promo"),
                    last_feedback_ask=stats.get("last_feedback_ask"),
                    last_idle_nudge=stats.get("last_idle_nudge"),    # BUG-3
                    last_wrapup=stats.get("last_wrapup"),            # BUG-3
                    feedback_responses=stats.get("feedback_responses", []),
                )
                # BUG-5: check sidecar for a more recent last_seen (survives mid-session restart)
                if sidecar.exists():
                    try:
                        sc = json.loads(sidecar.read_text(encoding="utf-8"))
                        sc_ts = sc.get("last_seen")
                        if sc_ts and (
                            self.stats.last_seen is None or sc_ts > self.stats.last_seen
                        ):
                            self.stats.last_seen = sc_ts
                    except Exception:
                        pass
                # Load active hours config
                config = data.get("config", {})
                self.active_hours_start = config.get("active_hours_start", 8)
                self.active_hours_end = config.get("active_hours_end", 23)

                # Load preferences
                prefs = data.get("preferences", {})
                if prefs:
                    self.preferences = UserPreferences(
                        chat_mode=prefs.get("chat_mode", "standard"),
                        mode_migrated=bool(prefs.get("mode_migrated", False)),
                        verbosity=prefs.get("verbosity", "normal"),
                        voice_enabled=prefs.get("voice_enabled", False),
                        quiet_hours_start=prefs.get("quiet_hours_start", 23),
                        quiet_hours_end=prefs.get("quiet_hours_end", 7),
                        autonomy_level=prefs.get("autonomy_level", "balanced"),
                        notifications_enabled=prefs.get("notifications_enabled", True),
                        dnd_enabled=bool(prefs.get("dnd_enabled", False)),
                    )
                    resave = self._migrate_agent_mode(prefs)
            except JsonReadError as e:
                # Has content but unreadable — the one case that must never be
                # replaced by the in-memory defaults.
                self._load_failed = True
                logger.warning("user_state.json could not be read: %s", e)
            except Exception as e:
                # A partial load counts too: `stats` is assigned before `preferences`,
                # so a failure between them leaves half the file's values as defaults.
                self._load_failed = True
                logger.warning("Failed to load user state: %s", e)
        if resave and not getattr(self, "_load_failed", False):
            # First boot under the agent-mode schema: persist the migration once.
            # Guarded separately so a write problem here can never flip a
            # successful read into `_load_failed` (that would wedge every save).
            try:
                self._save_state()
            except Exception as e:  # pragma: no cover - defensive
                logger.debug("Could not persist agent-mode migration: %s", e)
        elif sidecar.exists():
            # No main state yet — at least restore last_seen from sidecar (BUG-5)
            try:
                sc = json.loads(sidecar.read_text(encoding="utf-8"))
                sc_ts = sc.get("last_seen")
                if sc_ts:
                    self.stats.last_seen = sc_ts
            except Exception:
                pass  # best-effort: sidecar state unreadable; use defaults

    def _migrate_agent_mode(self, raw: dict[str, Any]) -> bool:
        """Map a pre-migration (focus-mode) preferences dict onto the agent-mode
        schema. Returns True when the file needs re-saving.

        Rules (owner decision 2026-10-20):
        - All six legacy ids — including the OLD tone "creative" — land on
          ``"standard"``; a legacy value must never enable capability authoring.
        - ``deep-focus``/``sleep`` additionally arm ``dnd_enabled`` so their
          users keep notification suppression after the modes retire. The arm
          fires only while the raw value is still legacy, which the same save
          clears — so it can never re-arm a user who later turned DND off.
        - A file already marked migrated is trusted as-is; an unknown value
          there degrades to ``"standard"`` rather than failing the load.
        """
        if raw.get("mode_migrated"):
            if self.preferences.chat_mode not in UserPreferences._VALID_MODES:
                self.preferences.chat_mode = "standard"
            return False
        self.preferences.chat_mode = "standard"
        if (
            raw.get("chat_mode") in UserPreferences._LEGACY_DND_MODES
            and "dnd_enabled" not in raw
        ):
            self.preferences.dnd_enabled = True
        self.preferences.mode_migrated = True
        return True

    def _save_state(self):
        """Persist state to disk. Refuses while the last load is known to have failed.

        Recorded rather than silent: a daemon that declines to write and tells nobody
        is the trap the incident log exists for. Runs in the proactive loop, so it
        must not raise.
        """
        if getattr(self, "_load_failed", False):
            from navig.core import incidents

            incidents.record(
                incidents.STORE_WRITE_REFUSED,
                store="user_state",
                path=str(self.state_dir / "user_state.json"),
            )
            logger.warning(
                "Refusing to save user state: %s could not be read, so writing now "
                "would replace the operator's preferences with defaults.",
                self.state_dir / "user_state.json",
            )
            return

        state_file = self.state_dir / "user_state.json"
        try:
            data = {
                "stats": {
                    "total_messages": self.stats.total_messages,
                    "total_commands": self.stats.total_commands,
                    "command_counts": self.stats.command_counts,
                    "first_seen": self.stats.first_seen,
                    "last_seen": self.stats.last_seen,
                    "active_days": self.stats.active_days,
                    "avg_session_length_min": self.stats.avg_session_length_min,
                    "peak_hours": self.stats.peak_hours,
                    "features_used": self.stats.features_used,
                    "last_greeting": self.stats.last_greeting,
                    "last_checkin": self.stats.last_checkin,
                    "last_capability_promo": self.stats.last_capability_promo,
                    "last_feedback_ask": self.stats.last_feedback_ask,
                    "last_idle_nudge": self.stats.last_idle_nudge,
                    "last_wrapup": self.stats.last_wrapup,
                    "feedback_responses": self.stats.feedback_responses,
                },
                "config": {
                    "active_hours_start": self.active_hours_start,
                    "active_hours_end": self.active_hours_end,
                },
                "preferences": {
                    "chat_mode": self.preferences.chat_mode,
                    "mode_migrated": self.preferences.mode_migrated,
                    "verbosity": self.preferences.verbosity,
                    "voice_enabled": self.preferences.voice_enabled,
                    "quiet_hours_start": self.preferences.quiet_hours_start,
                    "quiet_hours_end": self.preferences.quiet_hours_end,
                    "autonomy_level": self.preferences.autonomy_level,
                    "notifications_enabled": self.preferences.notifications_enabled,
                    "dnd_enabled": self.preferences.dnd_enabled,
                },
                "updated_at": datetime.now().isoformat(),
            }
            _tmp_path: Path | None = None
            try:
                _fd, _tmp = tempfile.mkstemp(dir=state_file.parent, suffix=".tmp")
                _tmp_path = Path(_tmp)
                with os.fdopen(_fd, "w", encoding="utf-8") as _fh:
                    _fh.write(json.dumps(data, indent=2))
                os.replace(_tmp_path, state_file)
                _tmp_path = None
            finally:
                if _tmp_path is not None:
                    _tmp_path.unlink(missing_ok=True)
        except Exception as e:
            logger.warning("Failed to save user state: %s", e)


# ── Singleton accessor ────────────────────────────────────────

_tracker_instance: UserStateTracker | None = None
_tracker_lock = threading.Lock()


def get_user_state_tracker() -> UserStateTracker:
    """Get the global UserStateTracker singleton."""
    global _tracker_instance
    if _tracker_instance is None:
        with _tracker_lock:
            if _tracker_instance is None:
                _tracker_instance = UserStateTracker()
    return _tracker_instance
