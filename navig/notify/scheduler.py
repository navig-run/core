"""Notify scheduler — a single lightweight daemon loop that:

  1. keeps Twilio's inbound-SMS webhook pointed at the current public URL
     (handles quick-tunnel rotation automatically), and
  2. fires the AI briefing at the user-configured times.

Cron-style command jobs can't run an async Python dispatch cleanly, so this is
an in-process asyncio loop started at gateway boot (mirrors the TelegramNotifier
scheduler). Ticks every 45s — cheap, and only PATCHes Twilio when the URL changes.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from datetime import time as _time

logger = logging.getLogger("navig.notify")

_task: asyncio.Task | None = None
_TICK_SECONDS = 45
# Longest stall whose enclosed calendar dates are still scanned for due briefings.
_MAX_WINDOW_DAYS = 8
# Largest backwards wall-clock step the loop holds its anchor through (DST is 1h).
# A bigger step is a clock correction, not a repeated hour: holding through it would
# suppress every briefing until wall time caught up, possibly for days.
_MAX_BACKWARD_HOLD = timedelta(hours=2)


def _due_briefings(last_check: datetime, now: datetime, times: list[str]) -> list[str]:
    """Briefing ``"HH:MM"`` times whose scheduled instant falls in the half-open
    window ``(last_check, now]``.

    Window-based, NOT an exact-minute string match: a slow tick (the per-tick SMS
    PATCH + network email scan can overrun the 45s interval) then cannot skip the
    briefing's minute — it fires on the next tick instead of being lost for the
    day. Contiguous half-open windows (each tick sets ``last_check = now``) mean a
    given instant lands in exactly one window, so it fires exactly once; seeding
    ``last_check = now`` at startup keeps a restart from replaying times already
    past. Malformed / out-of-range entries are skipped.

    The instant is resolved against **every date the window spans**, not just
    ``now``'s. This used to build it from ``now``'s date alone, which broke the
    guarantee above in exactly the case the design exists for: when a stalled tick
    carried the window across midnight, a 23:55 briefing was looked up on *today's*
    date, landed in the future, and was dropped for good. (The loop
    dispatches at most one briefing per tick regardless.)
    Every calendar date from ``last_check``'s through ``now``'s is scanned, so a
    stall across two midnights cannot skip the enclosed day; the scan is capped at
    the last ``_MAX_WINDOW_DAYS`` dates.
    """
    due: list[str] = []
    first = max(last_check.date(), now.date() - timedelta(days=_MAX_WINDOW_DAYS - 1))
    dates = [first + timedelta(days=i) for i in range((now.date() - first).days + 1)]
    for t in times:
        try:
            hh, mm = (int(x) for x in str(t).split(":", 1))
            instants = [datetime.combine(d, _time(hh, mm)) for d in dates]
        except (ValueError, TypeError):
            continue
        if any(last_check < inst <= now for inst in instants):
            due.append(t)
    return due


def _local_now() -> tuple[datetime, str]:
    """Naive wall-clock time where the operator is, and the zone it was read in.

    Briefing times are what the operator typed, so they are read on their clock and not
    on the server's (:mod:`navig.notify.clock`)."""
    from navig.notify import clock

    z = clock.zone()
    if z.source == "system":
        return datetime.now(), z.name
    return clock.local_now().replace(tzinfo=None), z.name


async def _loop(gateway) -> None:
    # Anchor for the briefing window; seeded to now so a restart doesn't replay
    # briefing times that already passed today. Advanced every tick below.
    last_check, zone_name = _local_now()
    while True:
        # 1) Keep the inbound SMS webhook in sync with the public URL.
        try:
            from navig.notify.sms_webhook_config import auto_configure

            await auto_configure(gateway)
        except Exception:
            logger.debug("notify: sms webhook auto-config tick failed", exc_info=True)

        # 2) Fire scheduled briefings — window-based so a slow tick can't skip a
        #    minute (see _due_briefings). One dispatch per tick even if several
        #    times fall in the same window (e.g. after a long stall).
        now, current_zone = _local_now()
        if current_zone != zone_name:
            # The operator moved the clock, time did not pass: start the window afresh
            # instead of firing every briefing the jump appears to cover.
            zone_name, last_check = current_zone, now
        if now < last_check and last_check - now > _MAX_BACKWARD_HOLD:
            # A large backwards correction (NTP / manual fix of a wrong clock): holding
            # the anchor would suppress every briefing until wall time caught up. Re-seed
            # it instead — like a restart, nothing already past is replayed.
            logger.info(
                "notify: wall clock moved backwards by more than %s (%s → %s) — "
                "re-seeding the briefing window",
                _MAX_BACKWARD_HOLD,
                last_check,
                now,
            )
            last_check = now
        elif now < last_check:
            # The WALL clock moved backwards: DST fall-back, or an NTP correction.
            # `last_check = now` used to run unconditionally, so the anchor regressed
            # and the window re-covered an interval already handled — every briefing
            # time inside the repeated hour fired a second time. Hold the anchor and
            # let real time catch up; the window resumes by itself. (A monotonic clock
            # can't be used here: briefing times are wall-clock "HH:MM" by definition.)
            logger.info(
                "notify: wall clock moved backwards (%s → %s) — holding the briefing "
                "window so the repeated interval can't re-fire today's briefings",
                last_check,
                now,
            )
        else:
            try:
                from navig.notify import prefs

                s = prefs.get_settings()
                if s["briefing_enabled"] and _due_briefings(
                    last_check, now, s.get("briefing_times") or []
                ):
                    from navig.notify.briefings import build_and_dispatch_briefing

                    await build_and_dispatch_briefing()
            except Exception:
                logger.debug("notify: briefing tick failed", exc_info=True)
            last_check = now  # advance the window every tick, even on error

        # 2b) Host incidents waiting for quiet hours, a retry or the end of a snooze, and
        #     the daily digest of sources set to "digest".
        try:
            from navig.notify import digest, incidents

            await incidents.tick()
            await asyncio.to_thread(digest.flush)
        except Exception:
            logger.warning("notify: incident/digest tick failed", exc_info=True)

        # 3) Email-ops: filter→notify on new mail + scheduled email briefings.
        # Lives in the optional navig-email plugin; the import is soft (skipped
        # when the plugin isn't installed) and only ticks when the "email" module
        # is enabled.
        try:
            from navig.modules.registry import get_registry

            if get_registry().is_enabled("email"):
                from navig_email.service import get_email_service

                await get_email_service().tick(gateway)
        except Exception:
            logger.debug("notify: email tick skipped", exc_info=True)

        # 4) Document expiry reminders (passports, ID cards, insurance) from the optional
        # navig-cabinet plugin. Same soft-import contract as email: skipped when the
        # plugin isn't installed or the "cabinet" module is off. Cheap when nothing is
        # due — it reads a small index once a day and never opens the cabinet itself.
        try:
            from navig.modules.registry import get_registry

            if get_registry().is_enabled("cabinet"):
                from navig_cabinet.reminders import tick as cabinet_tick

                await cabinet_tick(gateway)
        except Exception:
            logger.debug("notify: cabinet tick skipped", exc_info=True)

        await asyncio.sleep(_TICK_SECONDS)


def start(gateway) -> "asyncio.Task | None":
    """Start the scheduler loop (idempotent). Requires a running event loop."""
    global _task
    if _task is not None and not _task.done():
        return _task
    try:
        _task = asyncio.ensure_future(_loop(gateway))
        logger.info("Notify scheduler started")
    except Exception as exc:  # noqa: BLE001
        logger.debug("notify scheduler start skipped: %s", exc)
        _task = None
    return _task
