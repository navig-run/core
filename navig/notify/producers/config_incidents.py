"""Config-incident reporter — push a notification when the config/identity layer had to
RESCUE itself.

``navig.core.incidents.record()`` writes each rescue (a refused wipe, a config recovered
from cache, ``deck.api_key`` restored or RE-IDENTIFIED) to a JSONL log that ``navig
doctor`` → Config Health reads back. But a doctor row is a **pull**: the operator learns
their config was wiped, or their bot's identity moved, only when they next happen to run
doctor. That is exactly the failure mode this whole area exists to kill — a daemon that
heals itself at 3am and tells nobody, so every light stays green while the bot goes deaf.

So when an incident is recorded, also **push** it out the notify fan-out. Three safeguards,
mirroring ``self_errors``:

  * **throttle + dedupe** — an incident is usually a one-shot at boot, but a crash-loop
    could re-record it; the same event won't re-fire within the cooldown.
  * **loop-safe** — ``incidents.record()`` is sync and may be called off the event loop
    (or with no loop at all, on the CLI); the push is hopped onto the gateway's loop and
    is a silent no-op when there is no loop to hop to.
  * **best-effort** — the hook runs inside ``record()``, which must never raise.

Default ON (``monitors.config_incidents.enabled``, in ``NavigGateway.MONITORS_DEFAULT_ON``):
a MISSED config rescue is exactly the silent failure this exists to catch, and it is
noiseless on a healthy install (nothing records) and only pushes if a channel is
configured. Disable it from the deck Monitors card if you truly don't want it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from navig.notify.delivery import all_channels_failed
from navig.notify.producers import spawn
from navig.notify.producers.self_errors import _Throttle

logger = logging.getLogger("navig.notify")

# A config incident is, by definition, the config layer rescuing itself — every recorded
# type is worth a push. Reading the description registry keeps NEW incident types covered
# automatically (a type with no description still pushes, using its id).
_PRIORITY = "high"

# The notification type this producer dispatches. It MUST be registered in
# navig.notify.types.NOTIFICATION_TYPES, or the router resolves zero channels for it and
# the push is silently dropped (test_config_incident_reporter guards this).
NOTIFY_TYPE = "config_incident"

# Incidents are often recorded where no reporter runs: the daemon ENTRY process records
# an ungraceful death (`is_running()` reaping a stale pid file) before the gateway child
# exists, and the CLI records with no loop at all. Those only reach the JSONL log, so the
# reporter replays what it missed when it is installed — bounded to this window, so a
# first install never pushes a month of history.
_REPLAY_WINDOW_S = 3600.0
_REPLAY_LIMIT = 20


def _cursor_path() -> Path:
    """Where the newest incident timestamp already pushed (or replayed) is persisted."""
    from navig.core import incidents

    return incidents._log_path().with_name(f"{incidents.LOG_NAME}.notified")


def _read_cursor() -> float | None:
    try:
        return float(_cursor_path().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _write_cursor(ts: float) -> None:
    try:
        path = _cursor_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(repr(float(ts)), encoding="utf-8")
    except OSError:
        logger.debug("config-incident cursor write failed", exc_info=True)


class ConfigIncidentReporter:
    """Turns a recorded ``incidents`` event into a proactive notification."""

    def __init__(self, loop: asyncio.AbstractEventLoop, *, sink=None) -> None:
        self._loop = loop
        self._throttle = _Throttle()
        self._sink = sink or self._dispatch  # injectable for tests

    def on_incident(self, event: str, data: dict) -> None:
        """Sync entry point, called from ``incidents.record()``. Never raises."""
        try:
            from navig.core import incidents

            if incidents.is_routine(event, data):
                return  # housekeeping that worked: nothing for the operator to act on
            now = self._loop.time()
            if not self._throttle.allow(event, now):
                return
            title, body = self._render(event, data)
            suppressed = self._throttle.drain_suppressed()
            if suppressed:
                body += f"\n\n(+{suppressed} further incident(s) suppressed by the rate limit)"
            # record() may run on any thread (write-batcher, boot) — hop to the loop.
            # spawn() keeps a strong ref so the push can't be GC'd before it runs —
            # a dropped task here would silently lose the very incident alert this
            # producer exists to deliver.
            self._loop.call_soon_threadsafe(lambda: spawn(self._deliver(event, title, body, suppressed=suppressed)))
        except Exception:  # noqa: BLE001 — a push must never break record()
            pass

    def on_recorded(self, event: str, data: dict) -> None:
        """The live hook: push, and mark everything recorded so far as handled, so the
        next install's replay does not push it a second time. Never raises."""
        self.on_incident(event, data)
        _write_cursor(time.time())

    def replay_missed(self) -> int:
        """Push incidents logged since the persisted cursor (at most one window back)
        while no reporter was listening. Returns how many were handed on. Never raises."""
        try:
            from navig.core import incidents

            now = time.time()
            floor = now - _REPLAY_WINDOW_S
            cursor = _read_cursor()
            since = floor if cursor is None else max(cursor, floor)
            entries = incidents.recent(limit=_REPLAY_LIMIT, max_age_days=None)
            missed = [e for e in entries if float(e.get("ts") or 0) > since]
            for entry in reversed(missed):  # oldest first
                event = entry.get("event")
                if not isinstance(event, str) or not event:
                    continue
                data = entry.get("data")
                self.on_incident(event, data if isinstance(data, dict) else {})
            newest = max([since, *(float(e.get("ts") or 0) for e in entries)])
            _write_cursor(newest)
            return len(missed)
        except Exception:  # noqa: BLE001 — a replay must never break the gateway boot
            logger.debug("config-incident replay failed", exc_info=True)
            return 0

    async def _deliver(self, event: str, title: str, body: str, *, suppressed: int = 0) -> None:
        """Send, then reconcile the throttle reservation with what actually happened.

        ``allow()`` is consulted before the send (to avoid a storm), so a push that
        reached zero channels would otherwise burn this event's cooldown and suppress
        the next identical incident — losing a config rescue twice over, which is the
        precise silent failure this producer exists to prevent.
        """
        outcome = await self._sink(title, body)
        if all_channels_failed(outcome):
            self._throttle.rollback(event)
            self._throttle.restore_suppressed(suppressed)  # the retry still reports them

    @staticmethod
    def _render(event: str, data: dict | None = None) -> tuple[str, str]:
        from navig.core import incidents

        # The same text doctor prints, facts included — the last heartbeat and
        # the commands just before a daemon death, the backup path of a corrupt
        # config. Rendering the bare description here left the phone with
        # "check what else ran at that moment" and nothing to check.
        summary = incidents.summarize(event, data if isinstance(data, dict) else None)
        # No leading glyph: the telegram channel prepends emoji_for_type("config_incident"),
        # and the deck feed renders the type's own icon — a title emoji would double it.
        return "NAVIG config health", summary

    async def _dispatch(self, title: str, body: str) -> Any:
        """Returns the dispatch outcome so ``_deliver`` can tell delivery from silence."""
        try:
            from navig.notify import dispatch

            return await dispatch(NOTIFY_TYPE, title, body, priority=_PRIORITY,
                                  data={"source": "navig"})
        except Exception:  # noqa: BLE001
            logger.debug("config-incident notify failed", exc_info=True)
            # None, not an all-failed shape: a raising dispatch is a bug in the
            # dispatch path, and rolling the throttle back would let a
            # deterministically-failing incident storm. Keep the reservation.
            return None


_reporter: ConfigIncidentReporter | None = None


def install_config_incident_reporter() -> ConfigIncidentReporter:
    """Register the reporter as the ``incidents`` push sink. Idempotent. Call from the loop."""
    global _reporter
    if _reporter is not None:
        return _reporter
    from navig.core import incidents

    loop = asyncio.get_running_loop()
    _reporter = ConfigIncidentReporter(loop)
    incidents.set_notify_hook(_reporter.on_recorded)
    _reporter.replay_missed()
    return _reporter


def uninstall_config_incident_reporter() -> None:
    global _reporter
    if _reporter is not None:
        from navig.core import incidents

        incidents.set_notify_hook(None)
        _reporter = None
