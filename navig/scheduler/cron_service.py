"""
Cron Service - Persistent job scheduling

Features:
- Cron expression support
- Persistent job storage
- Natural language scheduling
- Job history and retry
"""

import asyncio
import json
import os
import re
import signal
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from navig.core.aio_subprocess import kill_process_tree
from navig.core.json_io import JsonReadError, atomic_write_json, load_json_for_update
from navig.debug_logger import get_debug_logger
from navig.platform.navig_cli import navig_launcher

if TYPE_CHECKING:
    from navig.gateway.server import NavigGateway

logger = get_debug_logger()


class JobStatus(Enum):
    """Job execution status."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    DISABLED = "disabled"


@dataclass
class CronConfig:
    """Cron service configuration."""

    enabled: bool = True
    max_concurrent_jobs: int = 5
    default_timeout_seconds: int = 300
    retry_failed: bool = True
    max_retries: int = 3

    @classmethod
    def from_dict(cls, data: dict) -> "CronConfig":
        return cls(
            enabled=data.get("enabled", True),
            max_concurrent_jobs=data.get("max_concurrent", 5),
            default_timeout_seconds=data.get("timeout", 300),
            retry_failed=data.get("retry_failed", True),
            max_retries=data.get("max_retries", 3),
        )


#: A job whose command starts with this runs a local program directly (no shell,
#: no AI turn) — `navig cron add --exec`. The rest of the string is the command
#: line, split like the platform's own shell would split it.
EXEC_PREFIX = "NAVIG_EXEC:"


def split_exec_command(line: str) -> list[str]:
    """Split a NAVIG_EXEC command line into argv. Windows keeps its backslashes
    (a ``C:/tools/x.exe`` path written either way) and strips the quotes around
    an argument; POSIX splits the usual way."""
    import shlex

    line = line.strip()
    if not line:
        return []
    if os.name == "nt":
        return [
            a[1:-1] if len(a) >= 2 and a[0] == a[-1] == '"' else a
            for a in shlex.split(line, posix=False)
        ]
    return shlex.split(line)


#: How much of the child's own output a FAILED run keeps in the run history. A
#: success gets 500 characters — nobody reads it later. A failure's output is the
#: post-mortem, so a crash traceback is not cut off at its first frame.
FAILED_RUN_OUTPUT_CHARS = 2000


def _signal_name(returncode: int) -> str | None:
    """The signal that killed a child, from its negative returncode (POSIX)."""
    if returncode >= 0:
        return None
    try:
        return signal.Signals(-returncode).name
    except ValueError:  # a signal number this platform does not name
        return None


def _child_env() -> dict[str, str]:
    """The environment a job's program runs in.

    ``PYTHONFAULTHANDLER`` makes a crashing CPython print its Python stack to
    stderr *before* it dies. Without it a SIGSEGV child writes nothing at all, so
    the record can only say "-11" and the crashing frame is gone (2026-10-25:
    ``navig tasks tick`` died with SIGSEGV six times in one day, unexplained). An
    explicit value from the operator still wins.
    """
    env = dict(os.environ)
    env.setdefault("PYTHONFAULTHANDLER", "1")
    return env


class JobCommandError(RuntimeError):
    """A job's program exited non-zero, or was killed by a signal.

    ``str(exc)`` is the one-line summary every consumer shows (alert payload, log
    line, run-now response): the program, *how* it died — including the signal
    name, because "-11" names nothing — and the most useful line the child
    printed. ``output`` keeps everything the child wrote, which is the only
    evidence a crashed interpreter leaves behind; the scheduler records it
    instead of discarding it at the raise.
    """

    def __init__(self, argv: list[str], returncode: int, output: str) -> None:
        self.argv = list(argv)
        self.returncode = returncode
        self.output = output
        super().__init__(self._summarize())

    @property
    def program(self) -> str:
        return Path(self.argv[0]).name if self.argv else "program"

    @property
    def signal_name(self) -> str | None:
        return _signal_name(self.returncode)

    def _summarize(self) -> str:
        if self.returncode < 0:
            named = self.signal_name or f"signal {-self.returncode}"
            how = f"was killed by {named} (exit code {self.returncode})"
        else:
            # Keeps the historical "exit code N" wording: log greps, the run-now
            # response and the existing tests all match on it.
            how = f"failed with exit code {self.returncode}"
        detail = self._diagnostic_line()
        return f"{self.program} {how}" + (f": {detail}" if detail else "")

    def _diagnostic_line(self) -> str:
        """The one line worth putting in a summary."""
        lines = [line.strip() for line in self.output.splitlines() if line.strip()]
        if not lines:
            return ""
        for line in lines:
            # faulthandler's first line names the crash and beats any tail.
            if line.startswith("Fatal Python error"):
                return line[:300]
        return lines[-1][:300]

    def record_output(self, limit: int = FAILED_RUN_OUTPUT_CHARS) -> str:
        """Summary first, then the child's output — what a post-mortem reads."""
        summary = self._summarize()
        body = self._without_repeated_diagnostic_line()
        if not body:
            return summary
        return f"{summary}\n{body[:limit]}"

    def _without_repeated_diagnostic_line(self) -> str:
        """The child's output, minus one copy of the line the summary already shows."""
        body = self.output.strip()
        detail = self._diagnostic_line()
        if not body or not detail:
            return body
        lines = body.splitlines()
        # A single long line keeps all of its text — only a whole line is dropped.
        if len(lines) == 1:
            return "" if lines[0].strip() == detail else body
        if lines[0].strip() == detail:
            lines = lines[1:]
        if lines and lines[-1].strip() == detail:
            lines = lines[:-1]
        return "\n".join(lines).strip()


#: Default lateness window for one occurrence (see ``CronJob.misfire_grace_seconds``).
DEFAULT_MISFIRE_GRACE_SECONDS = 3600


@dataclass
class CronJob:
    """A scheduled cron job."""

    id: str
    name: str
    schedule: str  # Cron expression or natural language
    command: str  # NAVIG command or AI prompt
    enabled: bool = True
    timeout_seconds: int = 300
    retry_count: int = 0
    max_retries: int = 3
    last_run: datetime | None = None
    next_run: datetime | None = None
    last_status: JobStatus | None = None
    last_output: str | None = None
    created_at: datetime = field(default_factory=datetime.now)
    #: Optional Space/project id this job belongs to. Purely an association for
    #: project rollups — the scheduler does not care; old job files simply lack it.
    space: str | None = None
    #: How late an occurrence may still run, in seconds. An occurrence missed by more
    #: than this (the Brain was down, or ticks were skipped while ownership was
    #: unknown) is skipped and the job moves to its next occurrence, so a restart does
    #: not fire hours-old reminders in one burst. ``None`` = always catch up once.
    misfire_grace_seconds: int | None = DEFAULT_MISFIRE_GRACE_SECONDS

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "schedule": self.schedule,
            "command": self.command,
            "enabled": self.enabled,
            "timeout_seconds": self.timeout_seconds,
            "retry_count": self.retry_count,
            "max_retries": self.max_retries,
            "last_run": self.last_run.isoformat() if self.last_run else None,
            "next_run": self.next_run.isoformat() if self.next_run else None,
            "last_status": self.last_status.value if self.last_status else None,
            "last_output": self.last_output,
            "created_at": self.created_at.isoformat(),
            "space": self.space,
            "misfire_grace_seconds": self.misfire_grace_seconds,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "CronJob":
        return cls(
            id=data["id"],
            name=data["name"],
            schedule=data["schedule"],
            command=data["command"],
            enabled=data.get("enabled", True),
            timeout_seconds=data.get("timeout_seconds", 300),
            retry_count=data.get("retry_count", 0),
            max_retries=data.get("max_retries", 3),
            last_run=(datetime.fromisoformat(data["last_run"]) if data.get("last_run") else None),
            next_run=(datetime.fromisoformat(data["next_run"]) if data.get("next_run") else None),
            last_status=(JobStatus(data["last_status"]) if data.get("last_status") else None),
            last_output=data.get("last_output"),
            created_at=(
                datetime.fromisoformat(data["created_at"])
                if data.get("created_at")
                else datetime.now()
            ),
            space=data.get("space"),
            misfire_grace_seconds=data.get(
                "misfire_grace_seconds", DEFAULT_MISFIRE_GRACE_SECONDS
            ),
        )


class CronParser:
    """
    Parses cron expressions and natural language schedules.

    Supports:
    - Standard cron: "*/5 * * * *" (every 5 minutes)
    - Natural language: "every 30 minutes", "daily at 9am"
    """

    # Natural language patterns
    PATTERNS = [
        (r"every (\d+) ?min(ute)?s?", lambda m: timedelta(minutes=int(m.group(1)))),
        (r"every (\d+) ?hours?", lambda m: timedelta(hours=int(m.group(1)))),
        (r"every (\d+) ?days?", lambda m: timedelta(days=int(m.group(1)))),
        (r"hourly", lambda m: timedelta(hours=1)),
        (r"daily", lambda m: timedelta(days=1)),
        (r"weekly", lambda m: timedelta(weeks=1)),
    ]

    # Weekday name → cron day-of-week (Sunday = 0). Common short forms included.
    _WEEKDAYS = {
        "sunday": 0, "sun": 0,
        "monday": 1, "mon": 1,
        "tuesday": 2, "tue": 2, "tues": 2,
        "wednesday": 3, "wed": 3,
        "thursday": 4, "thu": 4, "thur": 4, "thurs": 4,
        "friday": 5, "fri": 5,
        "saturday": 6, "sat": 6,
    }

    @classmethod
    def _parse_time_of_day(cls, text: str) -> tuple[int, int] | None:
        """Extract an ``at <time>`` clause → ``(minute, hour)`` in 24h, else None.

        Accepts ``at 9am`` · ``at 9:30pm`` · ``at 21:00`` · ``at 9`` · ``at noon`` ·
        ``at midnight``. ``\\bat`` won't match the ``at`` inside ``saturday``.
        """
        m = re.search(r"\bat\s+(noon|midnight|\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", text)
        if not m:
            return None
        base, minute_s, ampm = m.group(1), m.group(2), m.group(3)
        minute = int(minute_s) if minute_s else 0
        if base == "noon":
            hour = 12
        elif base == "midnight":
            hour = 0
        else:
            hour = int(base)
            if ampm and not 1 <= hour <= 12:
                return None  # "13pm" / "0pm" is malformed, not 13:00 or 12:00
            if ampm == "pm" and hour != 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None  # e.g. "at 25:00" — let it fall back rather than emit a dead cron
        return minute, hour

    @classmethod
    def _to_cron(cls, schedule: str) -> str | None:
        """Convert a *time-pinned* natural-language schedule to a 5-field cron, else None.

        Fixes the trap where ``"daily at 9am"`` matched the loose ``daily`` interval pattern
        and fired at *creation-time-of-day* instead of 9am. Handles the unambiguous cases —
        ``daily`` / a single weekday / ``weekdays``, each with ``at <time>`` — and returns
        None for everything else (bare intervals, cron expressions, and the ambiguous bare
        ``weekly at <time>`` with no weekday).
        """
        s = schedule.lower().strip()
        tod = cls._parse_time_of_day(s)
        if tod is None:
            return None
        minute, hour = tod
        # The day specifier is whatever REMAINS once the `at <time>` clause and the filler
        # words "every"/"on" are removed — so both "daily at 9am" (day-first) and
        # "at midnight on thursdays" (time-first) resolve the same day token.
        day_part = re.sub(
            r"\bat\s+(?:noon|midnight|\d{1,2})(?::\d{2})?\s*(?:am|pm)?\b", " ", s
        )
        day_part = re.sub(r"\b(?:every|on)\b", " ", day_part)
        day_part = re.sub(r"\s+", " ", day_part).strip()
        if day_part in ("", "day", "daily"):
            return f"{minute} {hour} * * *"
        if day_part in ("weekday", "weekdays"):
            return f"{minute} {hour} * * 1-5"
        key = day_part if day_part in cls._WEEKDAYS else day_part.rstrip("s")  # "mondays" → "monday"
        if key in cls._WEEKDAYS:
            return f"{minute} {hour} * * {cls._WEEKDAYS[key]}"
        return None

    @classmethod
    def parse(cls, schedule: str) -> timedelta | None:
        """
        Parse schedule string to interval.

        For simple interval-based scheduling, returns timedelta.
        For complex cron expressions, returns None (use calculate_next instead).
        """
        schedule_lower = schedule.lower().strip()

        # A time-pinned natural-language schedule ("daily at 9am") is NOT a bare interval —
        # calculate_next turns it into a cron so it fires at the requested time. Return None
        # here so it doesn't match the loose `daily`/`weekly` prefix patterns below.
        if cls._to_cron(schedule) is not None:
            return None

        # Try natural language patterns
        for pattern, handler in cls.PATTERNS:
            match = re.match(pattern, schedule_lower)
            if match:
                return handler(match)

        # Check for standard cron expression
        if cls._is_cron_expression(schedule):
            return None  # Use calculate_next for cron

        return None

    @classmethod
    def _is_cron_expression(cls, schedule: str) -> bool:
        """Check if schedule is a cron expression."""
        parts = schedule.strip().split()
        return len(parts) >= 5 and all(cls._is_cron_field(p) for p in parts[:5])

    # Field bounds for a 5-field cron expression, in order. Day-of-week allows 7
    # (== Sunday == 0), so its max is 7, not 6.
    _CRON_FIELDS = (
        (0, 59, "minute"),
        (0, 23, "hour"),
        (1, 31, "day-of-month"),
        (1, 12, "month"),
        (0, 7, "day-of-week"),
    )

    @classmethod
    def is_valid(cls, schedule: str) -> bool:
        """True when *schedule* is something the scheduler will genuinely honour.

        Thin bool wrapper over :meth:`validate` — call ``validate`` directly when
        you want the human reason for a rejection.
        """
        return cls.validate(schedule)[0]

    @classmethod
    def yearly_pin(cls, schedule: str) -> tuple[int, int] | None:
        """``(day, month)`` when *schedule* is pinned to ONE calendar date, else None.

        ``0 11 9 10 *`` reads like "9 October at 11:00" but cron has no year field, so
        it fires on that date EVERY year. That is how one-off reminders written as cron
        jobs came back a year later (``oliviers:relance-rappel`` → next run 2027-10-09).
        Only a literal day AND a literal month count: ``1 1,4,7,10 *`` (quarterly) and
        ``0 9 * 10 *`` (every day in October) are genuinely recurring.
        """
        cron = cls._to_cron(schedule) or (schedule or "").strip()
        parts = cron.split()
        if len(parts) < 5:
            return None
        day, month = parts[2], parts[3]
        if not (day.isdigit() and month.isdigit()):
            return None
        # A restricted day-of-week ORs with the day-of-month (see _date_matches):
        # '0 9 7 10 1' also fires every Monday in October, so it is not one date.
        if not parts[4].startswith("*"):
            return None
        return int(day), int(month)

    @classmethod
    def yearly_pin_error(cls, schedule: str) -> str | None:
        """The refusal shown when a date-pinned schedule arrives without ``yearly``."""
        pin = cls.yearly_pin(schedule)
        if pin is None:
            return None
        day, month = pin
        return (
            f"schedule {schedule!r} fires every year on {day:02d}/{month:02d} — a cron job "
            "is not a one-off reminder. For a one-off reminder use: "
            'navig todo add "<text>" --at "YYYY-MM-DD HH:MM". '
            "If it really should repeat every year, pass --yearly."
        )

    @classmethod
    def validate(cls, schedule: str) -> tuple[bool, str | None]:
        """Whether *schedule* will actually fire when the user means — with a reason.

        Returns ``(ok, reason)``. A natural-language interval (``every 5 minutes``
        / ``daily``) or a 5-field cron with EVERY field in range → ``(True, None)``.
        Anything ``calculate_next`` would silently default to +1h — gibberish, too
        few fields, or a syntactically-plausible-but-dead field like ``61 * * * *``
        or ``*/0`` that parses yet never matches — → ``(False, <reason>)`` so the
        add/update surfaces can reject it instead of storing a job that silently
        never runs. ``is_valid`` only checked the character set, so out-of-range
        values slipped through and produced exactly such dead jobs.
        """
        if not schedule or not schedule.strip():
            return False, "schedule is empty"
        # An `at <time>` clause that does not resolve ("daily at 13pm", "at 25:00")
        # must not fall back to the loose `daily` interval and fire at whatever
        # time-of-day the job happened to be created.
        if re.search(r"\bat\s+(?:noon|midnight|\d)", schedule.lower()) and (
            cls._parse_time_of_day(schedule.lower().strip()) is None
        ):
            return False, (
                f"unrecognized time in schedule {schedule!r} — use e.g. 'daily at 9am', "
                "'daily at 21:00' (12-hour times run 1–12 with am/pm)"
            )
        if cls.parse(schedule) is not None:
            return True, None  # natural-language interval
        if cls._to_cron(schedule) is not None:
            return True, None  # time-pinned natural language ("daily at 9am") → cron
        parts = schedule.strip().split()
        if len(parts) < 5 or not all(cls._is_cron_field(p) for p in parts[:5]):
            return False, (
                f"unrecognized schedule {schedule!r} — use a 5-field cron expression "
                "(e.g. '0 9 * * 1-5') or an interval like 'every 30 minutes' / 'daily'"
            )
        for value, (lo, hi, label) in zip(parts[:5], cls._CRON_FIELDS):
            err = cls._field_error(value, lo, hi, label)
            if err:
                return False, err
        # Every field is individually valid, but the COMBINATION can still never occur
        # (e.g. '0 0 30 2 *' — Feb 30; '0 0 31 4 *' — April has no 31st). Reject it at
        # add-time instead of storing a job _next_cron_time will silently park decades
        # out and never fire. (Feb 29 IS satisfiable — it resolves on the next leap year.)
        if cls._scan_next_cron(schedule, datetime.now()) is None:
            return False, (
                f"schedule {schedule!r} never occurs — check the day/month combination "
                "(e.g. day 30 in February)"
            )
        return True, None

    @classmethod
    def _field_error(cls, field: str, min_val: int, max_val: int, label: str) -> str | None:
        """A human reason *field* is invalid for ``[min_val, max_val]``, else None.

        Validates the same grammar :meth:`_matches_field` parses (``*`` · ``*/s`` ·
        ``a-b`` · ``a-b/s`` · ``n/s`` · ``n`` and comma-lists): numeric bounds plus
        ``step > 0``. Catches at add-time the fields that would otherwise parse but
        silently never match (``61``, ``*/0``, ``1-99``).
        """
        if field == "*":
            return None
        for part in field.split(","):
            part = part.strip()
            if not part:
                return f"{label} field {field!r} has an empty item"
            base, sep, step_s = part.partition("/")
            if sep == "/":
                try:
                    if int(step_s) <= 0:
                        return f"{label} field {field!r}: step must be a positive number"
                except ValueError:
                    return f"{label} field {field!r}: step {step_s!r} is not a number"
            if base == "*":
                continue
            endpoints = base.split("-")
            if len(endpoints) > 2:
                return f"{label} field {field!r} has a malformed range"
            for n in endpoints:
                try:
                    v = int(n.strip())
                except ValueError:
                    return f"{label} field {field!r}: {n.strip()!r} is not a number"
                if not (min_val <= v <= max_val):
                    return f"{label} value {v} is out of range {min_val}–{max_val}"
        return None

    @classmethod
    def _is_cron_field(cls, field: str) -> bool:
        """Check if string is a valid cron field."""
        # Allow *, numbers, ranges, lists, steps
        return bool(re.match(r"^[\d\*\-,/]+$", field))

    @classmethod
    def calculate_next(cls, schedule: str, from_time: datetime = None) -> datetime:
        """
        Calculate the next run time for a schedule.

        For interval-based schedules, adds interval to from_time.
        For cron expressions, calculates next matching time.
        """
        from_time = from_time or datetime.now()

        # A time-pinned natural-language schedule ("daily at 9am", "monday at 6pm") fires AT
        # that time-of-day — convert to a cron and compute the next matching minute, instead
        # of the old `from_time + 1 day` which fired at whatever time the job was created.
        cron = cls._to_cron(schedule)
        if cron is not None:
            return cls._next_cron_time(cron, from_time)

        # Try simple interval
        interval = cls.parse(schedule)
        if interval:
            return from_time + interval

        # Try cron expression
        if cls._is_cron_expression(schedule):
            return cls._next_cron_time(schedule, from_time)

        # Default to 1 hour
        logger.warning("Could not parse schedule: %s, defaulting to 1 hour", schedule)
        return from_time + timedelta(hours=1)

    @classmethod
    def _next_cron_time(cls, cron_expr: str, from_time: datetime) -> datetime:
        """Next time *cron_expr* fires at or after ``from_time`` (minute resolution).

        Thin wrapper over :meth:`_scan_next_cron`: a malformed (<5 field) expression
        keeps the documented ``from_time + 1h`` fallback, a satisfiable one returns
        its next occurrence, and a genuinely unsatisfiable one (``0 0 30 2 *`` — Feb
        30) is parked far in the future and logged rather than rescheduled hourly.
        The old code walked minute-by-minute across a fixed ~1-year window (up to
        527 040 iterations = a synchronous event-loop stall) and fell back to +1h on
        no match — silently turning BOTH a *valid* leap-only schedule (Feb 29, up to
        ~8 years out with the century rule) and an *impossible* one into an
        hourly-firing job.
        """
        if len(cron_expr.strip().split()) < 5:
            return from_time + timedelta(hours=1)
        return cls._scan_next_cron(cron_expr, from_time) or cls._park_unsatisfiable(
            cron_expr, from_time
        )

    @classmethod
    def _scan_next_cron(cls, cron_expr: str, from_time: datetime) -> datetime | None:
        """The next time *cron_expr* fires at/after ``from_time`` (minute resolution),
        or ``None`` if it never occurs within the horizon. The single source of truth
        for both next-run calculation (:meth:`_next_cron_time`) and add-time
        satisfiability (:meth:`validate`).

        **Skips a whole day at once** whenever the calendar date can't match, so a
        sparse or impossible schedule costs ~days of iterations, not ~minutes. The
        horizon spans the maximal Feb-29 gap — **8 years**, because a century that is
        not a leap year (2100, 2200, …) stretches ``2096→2104`` — so a valid
        leap-only schedule resolves instead of being mistaken for unsatisfiable.
        """
        parts = cron_expr.strip().split()
        if len(parts) < 5:
            return None

        minute, hour, day, month, weekday = parts[:5]

        # A minute/hour field that matches no value in its range can never fire (e.g.
        # an out-of-range literal that slipped past validation). Detect it up front —
        # cheap (24 + 60 checks) — so we don't walk millions of doomed minutes below.
        if not (
            any(cls._matches_field(h, hour, 0, 23) for h in range(24))
            and any(cls._matches_field(m, minute, 0, 59) for m in range(60))
        ):
            return None

        candidate = from_time.replace(second=0, microsecond=0) + timedelta(minutes=1)
        # +2 days of margin covers the from_time offset and the Feb-29 boundary. Past
        # this horizon the schedule is treated as impossible.
        horizon = candidate + timedelta(days=366 * 8 + 2)

        while candidate <= horizon:
            if not cls._date_matches(candidate, day, month, weekday):
                # The date itself can't match — jump straight to the next midnight
                # instead of walking all 1440 minutes of a doomed day.
                candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if cls._matches_field(candidate.minute, minute, 0, 59) and cls._matches_field(
                candidate.hour, hour, 0, 23
            ):
                return candidate
            candidate += timedelta(minutes=1)

        return None

    @classmethod
    def _park_unsatisfiable(cls, cron_expr: str, from_time: datetime) -> datetime:
        """A schedule that never occurs is parked ~10 years out (and logged), NEVER
        rescheduled +1h — an impossible schedule must not become an hourly-firing job."""
        logger.warning(
            "cron schedule %r never occurs (unsatisfiable, e.g. 'Feb 30'); parking it "
            "far in the future so it does not fire hourly",
            cron_expr,
        )
        return from_time + timedelta(days=366 * 10)

    @classmethod
    def _date_matches(cls, dt: datetime, day: str, month: str, weekday: str) -> bool:
        """Whether *dt*'s calendar date satisfies the month/day-of-month/day-of-week
        fields, per the standard (Vixie) rule: when BOTH day-of-month and day-of-week
        are restricted (neither ``*``) the date matches if EITHER matches (an OR);
        otherwise both must match (AND)."""
        if not cls._matches_field(dt.month, month, 1, 12):
            return False
        day_ok = cls._matches_field(dt.day, day, 1, 31)
        dow_ok = cls._matches_weekday(dt.weekday(), weekday)
        # Vixie cron: a field that starts with '*' ('*', '*/1', '*/2') counts as
        # unrestricted for this rule, so '0 9 */1 * 1' is Mondays only.
        if not day.startswith("*") and not weekday.startswith("*"):
            return day_ok or dow_ok
        return day_ok and dow_ok

    @classmethod
    def _matches_cron(
        cls, dt: datetime, minute: str, hour: str, day: str, month: str, weekday: str
    ) -> bool:
        """Check if a datetime matches all five cron fields (minute/hour + date)."""
        return (
            cls._matches_field(dt.minute, minute, 0, 59)
            and cls._matches_field(dt.hour, hour, 0, 23)
            and cls._date_matches(dt, day, month, weekday)
        )

    @classmethod
    def _matches_field(cls, value: int, field: str, min_val: int, max_val: int) -> bool:
        """Whether *value* satisfies a single cron field (minute/hour/day/month).

        Handles every composable form and any comma-separated list of them:
        ``*`` · ``*/step`` · ``a-b`` · ``a-b/step`` · ``n/step`` · ``n`` — e.g.
        ``9-17/2`` (9,11,13,15,17) or ``1,10-15`` (the 1st plus the 10th–15th).
        Steps count from the sub-range's start (``min_val`` for ``*``), per Vixie
        cron. A malformed sub-part is skipped, never raised: ``9-17/2`` used to
        reach ``int("17/2")`` and crash next-run calculation for a valid schedule.
        """
        if field == "*":
            return True
        for part in field.split(","):
            part = part.strip()
            if part and cls._matches_field_part(value, part, min_val, max_val):
                return True
        return False

    @classmethod
    def _matches_field_part(cls, value: int, part: str, min_val: int, max_val: int) -> bool:
        """Match one non-list cron sub-part: ``*`` · ``*/s`` · ``a-b`` · ``a-b/s`` · ``n/s`` · ``n``."""
        try:
            base, sep, step_s = part.partition("/")
            has_step = sep == "/"
            step = int(step_s) if has_step else 1
            if step <= 0:
                return False

            if base == "*":
                lo, hi = min_val, max_val
            elif "-" in base:
                lo_s, hi_s = base.split("-", 1)
                lo, hi = int(lo_s), int(hi_s)
            elif has_step:
                lo, hi = int(base), max_val  # "n/step": from n up to the field max
            else:
                return value == int(base)  # bare exact value, no step

            return lo <= value <= hi and (value - lo) % step == 0
        except ValueError:
            return False

    @classmethod
    def _matches_weekday(cls, py_weekday: int, field: str) -> bool:
        """Match a cron day-of-week FIELD against Python's ``datetime.weekday()``.

        Cron DOW is **Sun=0 … Sat=6** (and ``7`` also means Sunday); Python's
        ``weekday()`` is **Mon=0 … Sun=6**. Without converting, every day-of-week
        schedule fires a day late (``* * * * 1`` matched Tuesday, ``… 0`` matched
        Monday). This converts to cron numbering and honours ``7`` as Sunday.
        """
        if field == "*":
            return True
        cron_dow = (py_weekday + 1) % 7  # Mon0->1 … Sat5->6 … Sun6->0
        for part in field.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                if part.startswith("*/"):
                    step = int(part[2:])
                    if step > 0 and cron_dow % step == 0:
                        return True
                elif "-" in part:
                    range_s, sep, step_s = part.partition("/")
                    step = int(step_s) if sep == "/" else 1
                    if step <= 0:
                        continue
                    a_s, b_s = range_s.split("-", 1)
                    a, b = int(a_s), int(b_s)
                    if b == 7:
                        # An upper bound of 7 is Sunday at the END of the week: "0-7" is
                        # every day and "5-7" is Fri-Sun. Folding it to 0 collapsed both.
                        days = (cron_dow, 7) if cron_dow == 0 else (cron_dow,)
                        if any(a <= d <= 7 and (d - a) % step == 0 for d in days):
                            return True
                        continue
                    a = 0 if a == 7 else a  # 7 == Sunday == 0
                    if a <= b:
                        if a <= cron_dow <= b and (cron_dow - a) % step == 0:
                            return True  # e.g. 1-5/2 = Mon,Wed,Fri
                    elif (cron_dow >= a or cron_dow <= b) and ((cron_dow - a) % 7) % step == 0:
                        return True  # wrap-around range (Fri-Mon); step counts across the wrap
                elif cron_dow == int(part) % 7:  # 7 -> 0 (Sunday)
                    return True
            except ValueError:
                continue
        return False


# The gateway-attached ("live") scheduler instance for this process, if any.
# In-process consumers must mutate THIS instance — direct file writes would be
# clobbered by its next save. Registered by CronService.__init__.
_LIVE_SERVICE: "CronService | None" = None


def _register_live_service(svc: "CronService") -> None:
    global _LIVE_SERVICE
    _LIVE_SERVICE = svc


def get_live_service() -> "CronService | None":
    """The running gateway's CronService in this process, or None."""
    return _LIVE_SERVICE


class CronService:
    """
    Persistent cron-like job scheduler.

    Features:
    - Add/remove/update jobs
    - Persistent storage
    - Automatic next-run calculation
    - Job execution via AI agent
    """

    def __init__(
        self,
        gateway: "NavigGateway",
        storage_path: Path,
        config: CronConfig | None = None,
    ):
        self.gateway = gateway
        self.storage_path = storage_path
        self.config = config or CronConfig()

        # Jobs indexed by ID
        self.jobs: dict[str, CronJob] = {}

        # mtime of cron_jobs.json as of our last read/write. Lets the running
        # daemon notice EXTERNAL edits — the `navig … schedule` CLI writes the file
        # directly (separate process, can't reach this in-memory service) — and
        # resync instead of ignoring them until restart or clobbering them on the
        # next save.
        self._jobs_file_mtime: float | None = None

        # Running state
        self._running = False
        self._task: asyncio.Task | None = None

        # The Brain lease epoch this scheduler acquired in start(). Every write of the
        # schedule store presents it (a stale scheduler that lost ownership to a
        # takeover must not persist its in-memory view over the new Brain's jobs), and
        # the tick re-checks ownership so a fenced scheduler stops FIRING as well.
        self._lease_epoch: int | None = None
        self._lease_refusal: str = ""
        self._fence_unknown_ticks: int = 0

        # Semaphore for concurrent job limit
        self._semaphore = asyncio.Semaphore(self.config.max_concurrent_jobs)

        # Per-job in-flight guard: ids of jobs currently executing, so a scheduler tick and
        # a manual run_job_now() (or two manual runs) can't double-execute the same job.
        self._running_jobs: set[str] = set()

        # The disk version of a job an external writer edited WHILE it ran. The live object
        # is kept so the in-flight run stays attached; its configuration is merged from
        # here when the run finishes, so the completion save does not undo the edit.
        self._pending_reload: dict[str, CronJob] = {}

        # Background job tasks the loop has fired but not awaited. The loop dispatches
        # due jobs fire-and-forget (so one slow job can't stall the whole tick), so we
        # must hold a strong reference — else the event loop may GC a pending task
        # mid-run — and reap them on stop().
        self._inflight_tasks: set[asyncio.Task] = set()

        # Job counter for ID generation
        self._job_counter = 0

        if gateway is not None:
            # The gateway-attached instance is THE live scheduler: adopt any jobs
            # stranded in the legacy daemon/ store (see habit_store) before
            # loading, and register so in-process consumers (Telegram commands,
            # deck routes) mutate this instance instead of racing the file.
            try:
                from navig.scheduler import habit_store  # noqa: PLC0415 — lazy: avoids import cycle

                habit_store.migrate_legacy_store()
            except Exception as exc:  # pragma: no cover — migration is best-effort
                logger.error("Legacy cron store migration failed at startup: %s", exc)
            _register_live_service(self)

        # In-memory job set + read-state. `_jobs_readable` is False after a load that
        # couldn't READ the store (a transient lock); while False, `_save_jobs` refuses to
        # overwrite the file — so a momentary lock never wipes every schedule. Initialised
        # before the first load so a failing load can keep (an empty) `self.jobs`.
        self.jobs: dict[str, CronJob] = {}
        self._jobs_file_mtime: float | None = None
        self._jobs_readable = True

        # Load jobs
        self._load_jobs()

    # Run-history bounds: append-only JSONL, compacted back to _RUNS_KEEP
    # entries whenever it grows past _RUNS_CAP (so the file stays small).
    _RUNS_KEEP = 1000
    _RUNS_CAP = 2000

    def _get_jobs_path(self) -> Path:
        return self.storage_path / "cron_jobs.json"

    def _get_runs_path(self) -> Path:
        return self.storage_path / "cron_runs.jsonl"

    def _load_jobs(self) -> None:
        """(Re)load jobs from disk, replacing the in-memory set so external removals
        are honoured. Records the file mtime we just read.

        A transient read failure (an OS lock / half-written file that survives the
        retries) leaves the current in-memory jobs UNTOUCHED and marks the store
        unreadable, so the next `_save_jobs` refuses to overwrite it. This store holds
        every system-wide schedule, and daemon boot (`start()`) saves right after load —
        so collapsing an unreadable read into "zero jobs" here used to persist an empty
        set over every schedule permanently. A genuinely corrupt file is quarantined as
        `*.corrupt` and treated as empty (bytes already lost); one malformed job entry is
        skipped, not fatal to the rest.
        """
        jobs_path = self._get_jobs_path()
        self._jobs_readable = True
        try:
            data = load_json_for_update(jobs_path, default={})
        except JsonReadError as exc:
            logger.error(
                "cron: schedule store unreadable (%s); keeping %s in-memory job(s) and "
                "refusing to overwrite it",
                exc,
                len(self.jobs),
            )
            self._jobs_readable = False
            return

        jobs_data = data.get("jobs", [])
        if not isinstance(jobs_data, list):
            # Valid JSON, wrong schema (`"jobs": null`, an object): iterating it either
            # raised outside the per-entry guard (the service could not even construct)
            # or silently yielded nothing, and the boot save then wrote an empty list over
            # the store. Same rule as a corrupt file: keep the bytes, start empty.
            logger.error(
                "cron: schedule store has a %s where the job list belongs; quarantined as "
                "%s.corrupt and starting empty",
                type(jobs_data).__name__,
                jobs_path.name,
            )
            try:
                (jobs_path.parent / (jobs_path.name + ".corrupt")).write_text(
                    json.dumps(data, ensure_ascii=False), encoding="utf-8"
                )
            except OSError:
                pass
            jobs_data = []

        new_jobs: dict[str, CronJob] = {}
        for job_data in jobs_data:
            try:
                job = CronJob.from_dict(job_data)
                new_jobs[job.id] = job
            except Exception as e:  # one malformed entry must not drop every job
                logger.error("cron: skipping a malformed job entry: %s", e)

        # Preserve any job currently EXECUTING (fire-and-track, #611): a reload can now
        # land mid-run, and swapping its object for the disk snapshot would DETACH the
        # in-flight task — its completion (status + next_run advance) would write to a
        # dropped object while the snapshot's already-past next_run re-fires the job on the
        # next tick. Keep the live instance so completion still lands in self.jobs. Only
        # preserve a job the reload STILL contains — a job an external edit removed is not
        # resurrected (its completion save then simply won't include it). An external edit
        # to a *running* job's configuration is kept in _pending_reload and merged into the
        # live object when that run finishes (_apply_pending_reload). A pending edit for a job
        # no longer running (its run was cancelled before merging) is superseded by this
        # fresh load and must not be merged into a later run.
        self._pending_reload = {
            k: v for k, v in self._pending_reload.items() if k in self._running_jobs
        }
        for job_id in self._running_jobs:
            if job_id in new_jobs:
                live = self.jobs.get(job_id)
                if live is not None:
                    self._pending_reload[job_id] = new_jobs[job_id]
                    new_jobs[job_id] = live
            else:
                self._pending_reload.pop(job_id, None)
        self.jobs = new_jobs
        self._job_counter = data.get("counter", 0)
        try:
            self._jobs_file_mtime = jobs_path.stat().st_mtime
        except OSError:
            pass
        logger.info("Loaded %s cron jobs", len(self.jobs))

    def _reload_if_changed(self) -> None:
        """Resync from disk when cron_jobs.json was edited by another writer (the
        `navig … schedule` CLI). No-op for our own saves — we compare against the mtime
        we last wrote. Called at the top of each scheduler tick; since the loop fires
        jobs fire-and-track (#611) a job may be mid-run here, so `_load_jobs` preserves
        any currently-executing job's live object rather than replacing it with the disk
        snapshot (which would detach the in-flight task and re-fire the job)."""
        try:
            mtime = self._get_jobs_path().stat().st_mtime
        except OSError:
            return  # no file yet
        if self._jobs_file_mtime is not None and mtime <= self._jobs_file_mtime:
            return  # our own write, or unchanged
        self._load_jobs()  # replaces self.jobs + records the new mtime
        for job in self.jobs.values():
            if job.enabled and not job.next_run:
                job.next_run = CronParser.calculate_next(job.schedule)
        logger.info("cron: reloaded %s jobs after an external edit to cron_jobs.json", len(self.jobs))

    def _save_jobs(self) -> bool:
        """Save jobs to disk atomically. True only when the store was actually written.

        Refuses when the last load could not READ the store (a transient lock): the
        in-memory view may be incomplete, and writing it would overwrite schedules we
        never managed to read — the exact wipe this guards against. The refusal is
        temporary and self-healing: the next clean load clears the flag.
        """
        if not self._jobs_readable:
            logger.warning(
                "cron: not saving — the schedule store was unreadable at the last load; "
                "refusing to overwrite it (will retry once it reads cleanly)"
            )
            return False

        if not self._write_allowed():
            return False

        data = {
            "counter": self._job_counter,
            "jobs": [j.to_dict() for j in self.jobs.values()],
        }
        jobs_path = self._get_jobs_path()
        try:
            atomic_write_json(data, jobs_path)  # temp-file + fsync + atomic replace, with retry
        except OSError as exc:
            logger.error("cron: failed to save schedule store: %s", exc)
            return False
        try:  # remember our own write so _reload_if_changed skips it
            self._jobs_file_mtime = jobs_path.stat().st_mtime
        except OSError:
            pass
        return True

    def _log_run(self, job: CronJob, trigger: str, started_at: datetime, duration_s: float) -> None:
        """Append one execution record to the run-history JSONL (best-effort)."""
        # A failure keeps more of its output: that text is the post-mortem (a crash
        # traceback finishes well past 500 characters). Successes stay at 500.
        keep = FAILED_RUN_OUTPUT_CHARS if job.last_status is JobStatus.FAILED else 500
        entry = {
            "job_id": job.id,
            "name": job.name,
            "trigger": trigger,  # "schedule" | "manual"
            "started_at": started_at.isoformat(),
            "duration_s": round(duration_s, 3),
            "status": job.last_status.value if job.last_status else None,
            "output": (job.last_output or "")[:keep],
        }
        try:
            runs_path = self._get_runs_path()
            self.storage_path.mkdir(parents=True, exist_ok=True)
            with open(runs_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self._compact_runs(runs_path)
        except Exception as e:
            logger.debug("Cron run-history append failed: %s", e)

    def _compact_runs(self, runs_path: Path) -> None:
        """Keep the history file bounded: past _RUNS_CAP lines, keep the last _RUNS_KEEP."""
        try:
            with open(runs_path, encoding="utf-8") as fh:
                lines = fh.readlines()
            if len(lines) <= self._RUNS_CAP:
                return
            _tmp_path: Path | None = None
            try:
                _fd, _tmp = tempfile.mkstemp(dir=runs_path.parent, suffix=".tmp")
                _tmp_path = Path(_tmp)
                with os.fdopen(_fd, "w", encoding="utf-8") as fh:
                    fh.writelines(lines[-self._RUNS_KEEP:])
                os.replace(_tmp_path, runs_path)
                _tmp_path = None
            finally:
                if _tmp_path is not None:
                    _tmp_path.unlink(missing_ok=True)
        except Exception as e:
            logger.debug("Cron run-history compaction failed: %s", e)

    def get_runs(self, job_id: str | None = None, limit: int = 50) -> list[dict]:
        """Recent execution records, newest first (optionally for one job)."""
        runs_path = self._get_runs_path()
        if not runs_path.exists():
            return []
        entries: list[dict] = []
        try:
            with open(runs_path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if job_id and entry.get("job_id") != job_id:
                        continue
                    entries.append(entry)
        except Exception as e:
            logger.debug("Cron run-history read failed: %s", e)
            return []
        return list(reversed(entries[-max(1, limit):]))

    def _generate_id(self) -> str:
        """Generate unique job ID."""
        self._job_counter += 1
        return f"job_{self._job_counter}"

    def _record_refusal(self, message: str) -> None:
        """Make an ownership refusal VISIBLE, not just absent.

        A scheduler that quietly does not start looks exactly like a scheduler with no
        jobs. Recording the refusal puts it in `navig doctor` → Config Health and, in a
        daemon, out through the notify path.
        """
        self._lease_refusal = message
        try:
            from navig.core import incidents  # noqa: PLC0415

            incidents.record(
                incidents.BRAIN_OWNERSHIP_REFUSED, service="scheduler", reason=message
            )
        except Exception:  # noqa: BLE001 — an observation must never break the observed
            pass

    def _fence_at_tick(self) -> str:
        """``ok`` / ``stale`` / ``unknown`` for this tick (fencing at the tick).

        ``unknown`` (the ownership authority did not answer) is NOT a takeover: the tick
        is skipped and the next one asks again. Only a confirmed stale epoch stops cron.
        """
        if self._lease_epoch is None:
            return "ok"  # unfenced caller (CLI, tests)
        from navig.brain import guard as _brain_guard  # noqa: PLC0415

        return _brain_guard.fence_state(who="scheduler")

    def _alert_stopped(self) -> None:
        """Tell the operator cron stopped — a silent stop looks like a quiet day."""
        try:
            from navig.core.background import spawn  # noqa: PLC0415
            from navig.notify import dispatch  # noqa: PLC0415

            spawn(
                dispatch(
                    "system_alert",
                    "Scheduler stopped on this machine",
                    f"{self._lease_refusal}. Reminders and jobs will not fire here until "
                    "the gateway restarts. Check: navig brain status",
                    data={"source": "scheduler", "reason": self._lease_refusal},
                ),
                name="cron-stop-alert",
            )
        except Exception as exc:  # noqa: BLE001 — the alert must never mask the stop
            logger.warning("cron: could not send the stop alert: %s", exc)

    def _write_allowed(self) -> bool:
        """Would a jobs-store write survive the fence? (no raise — cron must degrade)"""
        if self._lease_epoch is None:
            return True
        from navig.brain import guard as _brain_guard  # noqa: PLC0415

        if _brain_guard.write_allowed(who="scheduler"):
            return True
        logger.warning(
            "cron: not saving — this scheduler lost Brain ownership (its epoch is stale), "
            "so its in-memory view may be behind the live Brain's"
        )
        return False

    async def start(self) -> None:
        """Start the cron service."""
        if self._running:
            return

        if not self.config.enabled:
            logger.info("Cron service disabled in config")
            return

        # ONE SCHEDULER PER DEPLOYMENT. A second Brain's gateway used to start a second
        # cron loop over the same schedules: jobs fired twice, or fired on a machine that
        # was supposed to be stopped. Claim/renew the lease before the loop exists and
        # carry its epoch, so every later write presents the fence.
        from navig.brain import guard as _brain_guard

        try:
            _lease = _brain_guard.require_ownership(service="scheduler")
        except _brain_guard.OwnershipRefused as exc:
            # Do not take the whole gateway down: cron is one subsystem of a process
            # that already claimed the lease, so a refusal here means a takeover landed
            # mid-boot. Simply never start the tick — and make that visible, because a
            # silent second scheduler is the failure this guards against.
            logger.error("cron: scheduler NOT started — %s", exc)
            self._record_refusal(str(exc))
            return
        # None = ownership could not be recorded at all (no resolvable config dir). Run
        # unfenced, exactly as before, and say so rather than inventing a lease.
        self._lease_epoch = _lease.epoch if _lease is not None else None

        self._running = True

        # A job persisted as RUNNING was interrupted by a restart — nothing is executing yet
        # at boot, so RUNNING on disk can only mean the previous process died mid-run. Its
        # next_run was already advanced before that run started (the claim in _run_job_locked),
        # so it will NOT re-fire; clear the stale RUNNING here so last_status stays honest
        # instead of showing a job "running" for hours after a crash.
        for job in self.jobs.values():
            if job.last_status == JobStatus.RUNNING:
                job.last_status = JobStatus.FAILED
                job.last_output = "interrupted by restart"
                logger.warning(
                    "cron: job %s was interrupted by a restart; that occurrence was skipped",
                    job.name,
                )

        # Calculate next run times for all jobs
        for job in self.jobs.values():
            if job.enabled and not job.next_run:
                job.next_run = CronParser.calculate_next(job.schedule)

        self._save_jobs()

        # Start scheduler loop
        self._task = asyncio.create_task(self._scheduler_loop())

        logger.info("Cron service started with %s jobs", len(self.jobs))

    async def stop(self) -> None:
        """Stop the cron service."""
        self._running = False

        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass  # task cancelled; expected during shutdown

        # The loop fires jobs fire-and-forget, so shutdown must reap them explicitly
        # (the old await-gather cancelled its children when the loop task was cancelled;
        # this restores that). Snapshot first — the done-callback mutates the set.
        inflight = list(self._inflight_tasks)
        for task in inflight:
            task.cancel()
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)
        # The done-callbacks that discard from the set fire via call_soon (after this
        # gather resumes), so clear it here to leave stop() deterministically empty.
        self._inflight_tasks.clear()

        self._save_jobs()
        logger.info("Cron service stopped")

    def add_job(
        self,
        name: str,
        schedule: str,
        command: str,
        enabled: bool = True,
        timeout_seconds: int | None = None,
        space: str | None = None,
    ) -> CronJob:
        """
        Add a new cron job.

        Args:
            name: Human-readable job name
            schedule: Cron expression or natural language
            command: NAVIG command or AI prompt
            enabled: Whether job is active
            timeout_seconds: Max execution time

        Returns:
            Created job
        """
        job = CronJob(
            id=self._generate_id(),
            name=name,
            schedule=schedule,
            command=command,
            enabled=enabled,
            timeout_seconds=timeout_seconds or self.config.default_timeout_seconds,
            next_run=CronParser.calculate_next(schedule) if enabled else None,
            space=space,
        )

        self.jobs[job.id] = job
        self._save_jobs()

        logger.info("Added cron job: %s (%s)", name, schedule)

        return job

    def update_job(self, job_id: str, **kwargs) -> CronJob | None:
        """Update a job's properties."""
        if job_id not in self.jobs:
            return None

        job = self.jobs[job_id]

        for key, value in kwargs.items():
            if hasattr(job, key):
                setattr(job, key, value)

        # Recalculate next run if schedule changed
        if "schedule" in kwargs:
            job.next_run = CronParser.calculate_next(job.schedule)

        self._save_jobs()
        return job

    def remove_job(self, job_id: str) -> bool:
        """Remove a job."""
        if job_id not in self.jobs:
            return False

        del self.jobs[job_id]
        self._save_jobs()

        logger.info("Removed cron job: %s", job_id)
        return True

    def enable_job(self, job_id: str) -> bool:
        """Enable a job."""
        if job_id not in self.jobs:
            return False

        job = self.jobs[job_id]
        job.enabled = True
        job.next_run = CronParser.calculate_next(job.schedule)

        self._save_jobs()
        return True

    def disable_job(self, job_id: str) -> bool:
        """Disable a job."""
        if job_id not in self.jobs:
            return False

        job = self.jobs[job_id]
        job.enabled = False
        job.next_run = None

        self._save_jobs()
        return True

    def list_jobs(self) -> list[CronJob]:
        """List all jobs."""
        return list(self.jobs.values())

    def get_job(self, job_id: str) -> CronJob | None:
        """Get a specific job."""
        return self.jobs.get(job_id)

    async def _scheduler_loop(self) -> None:
        """Main scheduler loop.

        Each tick reloads external edits, fires every due job as a tracked background
        task, then sleeps — it does **not** await the jobs. Awaiting them (the old
        ``asyncio.gather``) made the whole 10s cadence hostage to the slowest job: a
        single job running up to its ``timeout_seconds`` (default 300s) stalled the
        tick, so newly-due reminders and external-edit reloads waited minutes behind
        one unrelated job. Concurrency is still bounded by the per-job in-flight guard
        and the semaphore (:meth:`_dispatch_due_jobs`).
        """
        while self._running:
            try:
                # The fence, re-checked at every tick: after a takeover this process is
                # no longer the Brain, so it must stop FIRING as well as writing —
                # otherwise the old machine keeps running campaigns and reminders that
                # belong to the new one.
                fence = self._fence_at_tick()
                if fence == "unknown":
                    # The authority did not answer: ownership is unconfirmed, so fire
                    # nothing this tick — but this is not a takeover, so keep ticking.
                    self._fence_unknown_ticks += 1
                    if self._fence_unknown_ticks in (1, 30, 360):
                        logger.warning(
                            "cron: skipping tick — the ownership authority is unreachable "
                            "(%d tick(s) in a row); retrying",
                            self._fence_unknown_ticks,
                        )
                    await asyncio.sleep(10)
                    continue
                if self._fence_unknown_ticks:
                    logger.info(
                        "cron: ownership authority reachable again after %d skipped tick(s)",
                        self._fence_unknown_ticks,
                    )
                    self._fence_unknown_ticks = 0
                if fence == "stale":
                    self._record_refusal(
                        "the Brain lease moved past this scheduler's epoch (a takeover "
                        "happened) — the tick is stopping so two schedulers can never "
                        "fire the same job"
                    )
                    self._running = False
                    logger.error("cron: scheduler stopped — %s", self._lease_refusal)
                    self._alert_stopped()
                    break
                # Pick up external edits (the schedule CLI) before evaluating jobs.
                self._reload_if_changed()
                self._dispatch_due_jobs(datetime.now())
                # Sleep until next check
                await asyncio.sleep(10)  # Check every 10 seconds

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Scheduler loop error: %s", e)
                await asyncio.sleep(30)

    def _dispatch_due_jobs(self, now: datetime) -> list[asyncio.Task]:
        """Fire every job due at *now* as a tracked background task and return at once.

        Skips a job already executing (its ``next_run`` hasn't advanced yet, so it
        would otherwise be re-selected every tick) — the in-flight guard in
        :meth:`_run_job` is the atomicity backstop for the manual-trigger race, but the
        loop shouldn't even spawn a throwaway task for it. At most one task exists per
        job; the semaphore bounds how many actually run at once. Returns the spawned
        tasks (for callers/tests); the loop ignores the return.
        """
        due = [
            job
            for job in self.jobs.values()
            if job.enabled
            and job.next_run
            and job.next_run <= now
            and job.id not in self._running_jobs
        ]
        due = self._drop_misfired(due, now)
        spawned: list[asyncio.Task] = []
        for job in due:
            task = asyncio.create_task(self._run_job(job))
            self._inflight_tasks.add(task)
            task.add_done_callback(self._on_job_task_done)
            spawned.append(task)
        return spawned

    def _drop_misfired(self, due: list[CronJob], now: datetime) -> list[CronJob]:
        """Skip occurrences that are older than their job's misfire grace window.

        A skipped job is moved to its next occurrence after *now* and keeps its last
        status; the skip is logged and saved. Returns the jobs that should still run.
        """
        keep: list[CronJob] = []
        skipped = False
        for job in due:
            grace = job.misfire_grace_seconds
            late = (now - job.next_run).total_seconds()
            if grace is None or late <= grace:
                keep.append(job)
                continue
            missed = job.next_run
            job.next_run = CronParser.calculate_next(job.schedule, now)
            skipped = True
            logger.warning(
                "cron: skipped job %s — its %s occurrence is %.0f min late (grace %d min); next run %s",
                job.name,
                missed.isoformat(timespec="minutes"),
                late / 60,
                grace // 60,
                job.next_run.isoformat(timespec="minutes") if job.next_run else None,
            )
        if skipped:
            self._save_jobs()
        return keep

    def _on_job_task_done(self, task: asyncio.Task) -> None:
        """Release a finished background job and surface any unexpected crash.

        A fire-and-forget task's exception is otherwise swallowed until GC ('Task
        exception was never retrieved'); retrieving it here both silences that and logs
        a real failure. (Cancellations — from :meth:`stop` — are expected, not logged.)
        """
        self._inflight_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.error("Cron job task crashed unexpectedly: %s", exc)

    async def _run_job(self, job: CronJob, trigger: str = "schedule") -> None:
        """Execute a cron job — guarded so a scheduler tick and a manual run_job_now() (or two
        manual runs) can't double-execute the same job: two subprocesses / AI turns plus racy
        writes to last_run/last_status/next_run. The in-flight check+add is synchronous (no
        await between them) so it's atomic under asyncio's single thread."""
        if job.id in self._running_jobs:
            logger.info(
                "Cron job already running, skipping duplicate %s trigger: %s", trigger, job.name
            )
            return
        self._running_jobs.add(job.id)
        try:
            await self._run_job_locked(job, trigger)
        finally:
            self._running_jobs.discard(job.id)

    async def _run_job_locked(self, job: CronJob, trigger: str = "schedule") -> None:
        async with self._semaphore:
            logger.info("Running cron job: %s", job.name)

            start_time = datetime.now()
            prior = (job.last_run, job.last_status, job.next_run)
            job.last_run = start_time
            job.last_status = JobStatus.RUNNING

            # Claim the next slot and persist it BEFORE running the command, so a daemon
            # killed mid-run does NOT re-fire this job on restart — at-most-once for a
            # non-idempotent job (a duplicate backup / deploy / reminder is worse than a
            # single skipped occurrence). The authoritative next_run is recomputed from the
            # completion time below (preserving interval-job cadence); this is only the
            # crash-safety claim, durably fsync'd by _save_jobs before any command runs. A
            # crash BEFORE this save leaves next_run in the past → the job re-fires, which is
            # correct because its command never started. The persisted RUNNING status is how
            # start() detects an interrupted run on the next boot.
            job.next_run = CronParser.calculate_next(job.schedule, start_time)
            if not self._save_jobs():
                # The claim is the whole at-most-once guarantee: unpersisted, a restart
                # after the command starts reloads the past next_run and runs it again.
                # Do not execute. The occurrence stays due, so the next tick retries the
                # claim once the store is writable again.
                job.last_run, _, job.next_run = prior
                job.last_status = JobStatus.PENDING
                job.last_output = "Not run: the run claim could not be persisted"
                logger.error("cron: not running %s — its run claim was not persisted", job.name)
                return

            try:
                failure = ""
                # Run the command
                output = await asyncio.wait_for(
                    self._execute_job_command(job), timeout=job.timeout_seconds
                )

                job.last_status = JobStatus.SUCCESS
                job.last_output = output[:5000]  # Limit output size
                job.retry_count = 0

                logger.info("Cron job completed: %s", job.name)

                # Emit success event (detached instances have no gateway)
                if self.gateway is not None and self.gateway.event_queue:
                    from navig.gateway.system_events import EventTypes

                    await self.gateway.event_queue.emit(
                        EventTypes.CRON_JOB_COMPLETE,
                        {
                            "job_id": job.id,
                            "job_name": job.name,
                            "duration": (datetime.now() - start_time).total_seconds(),
                        },
                    )

            except asyncio.TimeoutError:
                job.last_status = JobStatus.FAILED
                job.last_output = "Job timed out"
                failure = f"Timed out after {job.timeout_seconds} s"
                job.retry_count += 1

                logger.error("Cron job timed out: %s", job.name)

            except Exception as e:
                job.last_status = JobStatus.FAILED
                # A failed program's own output is the only evidence it leaves
                # behind (see JobCommandError). Keep it on the record — the run
                # history and run-now response read this — while the log line and
                # the alert payload stay on the one-line summary.
                job.last_output = e.record_output() if isinstance(e, JobCommandError) else str(e)
                job.retry_count += 1

                failure = str(e) or type(e).__name__
                logger.error("Cron job failed: %s - %s", job.name, e)

            # An external edit that landed mid-run (disable, reschedule, new command)
            # applies now — before next_run is computed from the schedule and saved.
            self._apply_pending_reload(job)

            # Calculate next run
            job.next_run = CronParser.calculate_next(job.schedule)

            # Handle retries
            retrying = False
            if (
                job.last_status == JobStatus.FAILED
                and self.config.retry_failed
                and job.retry_count < job.max_retries
                # A standing-goal cycle records its own failure (and counts it toward
                # the goal's cap). Retrying one runs a cycle nobody scheduled.
                and not job.command.strip().startswith("NAVIG_GOAL:")
            ):
                # Schedule retry sooner
                job.next_run = datetime.now() + timedelta(minutes=5)
                retrying = True
                logger.info("Job %s will retry in 5 minutes", job.name)
            elif job.last_status == JobStatus.FAILED:
                # This failure episode is over — the retry budget is spent (or retries
                # are disabled). Reset the counter so the NEXT scheduled run begins a
                # FRESH episode. Without this, retry_count stays at max_retries forever
                # after one exhausted episode, leaving `retry_count < max_retries`
                # permanently False — so every later transient failure is silently
                # never retried until a run happens to succeed. next_run keeps the
                # normal schedule set above, so there is no rapid-retry loop.
                job.retry_count = 0

            # Emitted once the next attempt is known, for a timeout as for any other
            # failure (a job that hung used to fail without a word). Detached instances
            # have no gateway.
            if failure and self.gateway is not None and self.gateway.event_queue:
                from navig.gateway.system_events import EventTypes

                await self.gateway.event_queue.emit(
                    EventTypes.CRON_JOB_FAILED,
                    {
                        "job_id": job.id,
                        "job_name": job.name,
                        "error": failure,
                        "next_run": job.next_run.isoformat() if job.next_run and job.enabled else None,
                        "retrying": retrying,
                    },
                )

            self._log_run(job, trigger, start_time, (datetime.now() - start_time).total_seconds())
            self._save_jobs()

    # The fields an external writer owns; run state (last_*, next_run, retry_count) stays
    # with the live object that just executed.
    _CONFIG_FIELDS = ("name", "schedule", "command", "enabled", "timeout_seconds",
                      "max_retries", "space")

    def _apply_pending_reload(self, job: CronJob) -> None:
        """Merge the configuration an external edit wrote while *job* was running."""
        disk = self._pending_reload.pop(job.id, None)
        if disk is None:
            return
        for name in self._CONFIG_FIELDS:
            setattr(job, name, getattr(disk, name))
        logger.info("cron: applied an external edit to %s made while it ran", job.name)

    def _habit_variant_covering_today(self, job: CronJob) -> str | None:
        """The enabled ``<habit>_weekend`` job that reminds today in place of *job*.

        ``out`` and ``ship`` run seven days a week and their weekend variants move the same
        reminder to another hour, so with both added a Saturday sent it twice. Decided when
        the reminder fires, not when the habit is added: someone with only the base habit
        keeps every day, and pausing or removing the variant brings the base one back.
        """
        now = datetime.now()
        if now.weekday() < 5:
            return None
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        for other in (getattr(self, "jobs", None) or {}).values():
            if other.name != f"{job.name}_weekend" or not other.enabled:
                continue
            try:
                first = CronParser.calculate_next(other.schedule, midnight - timedelta(minutes=1))
            except Exception:  # noqa: BLE001 — an unreadable variant must not cost the reminder
                logger.debug("habit variant %s: unreadable schedule", other.name, exc_info=True)
                continue
            if first.date() == now.date():
                return other.name
        return None

    async def _execute_job_command(self, job: CronJob) -> str:
        """Execute the job's command."""
        command = job.command.strip()

        # Habit reminder delivery: write a due-now entry to RuntimeStore so that
        # _poll_due_reminders() (telegram.py:615) picks it up within 15 seconds.
        # Format: NAVIG_HABIT_REMINDER:<chat_id>:<base64_message>
        if command.startswith("NAVIG_HABIT_REMINDER:"):
            # Habits switched off → do not queue anything. Guarding HERE rather
            # than in the poller is deliberate: nothing is written, so there is no
            # orphan row to reap later and no ambiguity with the operator's own
            # /remindme reminders (habit reminders are stored with user_id=0 and
            # no other discriminator, so a poller-side guard would either
            # under-block or eat personal reminders).
            #
            # The schedule itself is NEVER rewritten. `navig habit pause` is the
            # operator's per-habit switch and this must not fight it: rewriting
            # cron rows here would need a "which did I pause?" snapshot, and
            # re-enabling would resurrect habits they had deliberately paused.
            # Cost: the job still fires and exits here, which is why the return
            # string says so — the run log becomes the standing proof that the
            # schedule is healthy and the feature is off, two facts a paused job
            # cannot tell apart.
            from navig.gateway.channels.telegram_extensions import is_enabled

            if not is_enabled("habits"):
                return "skipped: the Habits extension is off (/extensions to turn it on)"
            variant = CronService._habit_variant_covering_today(self, job)
            if variant is not None:
                return f"skipped: {variant} covers today"
            try:
                import base64 as _b64

                _prefix, chat_id_str, b64_msg = command.split(":", 2)
                chat_id = int(chat_id_str)
                message = _b64.b64decode(b64_msg).decode("utf-8")

                # The text was frozen into this command when the habit was added,
                # so `user.language` could never reach it afterwards. Resolve it
                # HERE, from the job's own name — and only when it is still the
                # built-in default, so a message the operator wrote themselves is
                # never overwritten by a translation.
                # A translation problem must never cost the reminder: on any
                # localizer failure the baked text goes out unchanged.
                try:
                    from navig.spaces.health import localized_reminder

                    message = localized_reminder(job.name, message)
                except Exception:  # noqa: BLE001
                    logger.debug("habit reminder: localization failed for %s",
                                 job.name, exc_info=True)

                from navig.store.runtime import get_runtime_store

                store = get_runtime_store()
                store.create_reminder(
                    user_id=0,
                    chat_id=chat_id,
                    message=message,
                    remind_at=datetime.now(),
                )
                return f"Habit reminder queued for chat {chat_id}: {message[:60]}"
            except Exception as exc:
                raise RuntimeError(f"Failed to queue habit reminder: {exc}") from exc

        # Check-ins (weigh-in, pills, water): run IN PROCESS, like the habit
        # reminder above — no CLI cold start, which is what overran the weigh-in's
        # old 60 s timeout. The engine applies the extension gate (Health for the
        # weigh-in, Check-ins for the rest) and marks "asked" BEFORE it sends, so
        # the 5-minute retry after a timeout cannot ask twice. A raise here means
        # Telegram did not take the message, which IS worth that retry.
        if command.startswith("NAVIG_CHECKIN:"):
            from navig.checkins.engine import run_command as _run_checkin

            return await _run_checkin(command, gateway=self.gateway)

        # Standing goal: one cycle through the MissionExecutor (see missions.standing_goals).
        # It records its own outcome on the goal and never raises for a failed cycle; a
        # goal job is also exempt from the 5-minute retry (see _run_job_locked), so a
        # timeout cannot run a cycle the operator never scheduled.
        if command.startswith("NAVIG_GOAL:"):
            if self.gateway is None:
                raise RuntimeError("standing goals run only in the gateway's scheduler")
            from navig.missions.standing_goals import GOAL_COMMAND_PREFIX, run_goal_cycle

            return await run_goal_cycle(self.gateway, command[len(GOAL_COMMAND_PREFIX):].strip())

        # A local program, run directly — no shell, no AI. Opted into explicitly
        # (`navig cron add --exec`), so a plain sentence is never mistaken for a
        # program and a program is never read as a prompt.
        if command.startswith(EXEC_PREFIX):
            argv = split_exec_command(command[len(EXEC_PREFIX) :])
            if not argv:
                raise RuntimeError("NAVIG_EXEC job has no program to run")
            return await self._run_argv(argv)

        # Check if it's a direct NAVIG command. The verb is re-entered through
        # the install's own launcher: a bare `navig` is resolved against this
        # process's PATH, which a hand-started gateway does not control.
        if command.startswith("navig "):
            import shlex

            return await self._run_argv([*navig_launcher(), *shlex.split(command)[1:]])

        # Otherwise, treat as AI prompt
        response = await self.gateway.run_agent_turn(
            agent_id="cron",
            session_key=f"cron:{job.id}",
            message=command,
        )

        # run_agent_turn is annotated -> str but returns whatever _call_ai produced,
        # which can be None (an empty/no-op turn). This method is -> str and the caller
        # slices the result (`job.last_output = output[:5000]`), so a bare None here
        # raised TypeError and the job was recorded as a spurious FAILURE instead of a
        # success with empty output. Normalise to a string.
        return response or ""

    async def _run_argv(self, argv: list[str]) -> str:
        """Run one program to completion; its output, or an error on a non-zero exit."""
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_child_env(),
            )
        except FileNotFoundError as exc:
            # A bare WinError 2 is the only thing the operator's failure alert
            # used to say, and it names neither the job's program nor a cause.
            # This `str(e)` IS `job.last_output`, so it has to identify the
            # programme that could not start.
            raise RuntimeError(
                f"Cannot launch {argv[0]!r}: the programme was not found — the "
                f"scheduler process cannot see it on its PATH"
            ) from exc

        try:
            stdout_bytes, stderr_bytes = await process.communicate()
        finally:
            # If we leave before the child exited — the timeout wrapper in
            # _run_job_locked cancels us right here at communicate(), or an error
            # propagates — kill it. Cancelling communicate() stops draining the
            # pipes but does NOT signal the child, and GC of the Process object
            # won't either. And a bare kill of the direct child is not enough: a
            # `navig …` infra command spawns grandchildren (backup → pg_dump, db
            # dump → mysqldump, host → ssh) that would keep running orphaned past
            # the timeout — and the 5-min retry could launch a second concurrent
            # copy against live infra. Kill the whole tree.
            if process.returncode is None:
                await kill_process_tree(process)

        # errors="replace": a crash dump or a non-UTF-8 tool is exactly the case
        # this output exists for, and a UnicodeDecodeError here would replace the
        # real failure with a decoding one.
        output = stdout_bytes.decode(errors="replace")
        if stderr_bytes:
            output += f"\n{stderr_bytes.decode(errors='replace')}"

        if process.returncode != 0:
            # The child's own output travels WITH the error: the scheduler used to
            # raise a bare "exit code -11" and drop the captured stderr, which is
            # why a segfaulting tick was undiagnosable. See JobCommandError.
            raise JobCommandError(argv=argv, returncode=process.returncode, output=output)

        return output

    async def run_job_now(self, job_id: str) -> dict[str, Any] | None:
        """Manually trigger a job.

        Returns ``{"success", "output", "error", "job"}`` — the contract the
        gateway ``/cron/jobs/{id}/run`` route (and the deck run-now route)
        consume — or ``None`` when the job does not exist. (Previously returned
        the bare ``last_output`` string, which broke both HTTP consumers.)
        """
        job = self.jobs.get(job_id)
        if not job:
            return None

        if job.id in self._running_jobs:
            # _run_job() would return at once and last_status still reads RUNNING, which
            # used to come back as "job failed" while the real run was still going.
            return {
                "success": False,
                "already_running": True,
                "output": "",
                "error": "job is already running",
                "job": job.to_dict(),
            }

        logger.info("Manual trigger: %s", job.name)
        await self._run_job(job, trigger="manual")

        success = job.last_status == JobStatus.SUCCESS
        return {
            "success": success,
            "output": job.last_output or "",
            "error": None if success else (job.last_output or "job failed"),
            "job": job.to_dict(),
        }

    def get_status(self) -> dict[str, Any]:
        """Get cron service status."""
        now = datetime.now()

        next_job = None
        next_run_in = None

        for job in self.jobs.values():
            if job.enabled and job.next_run:
                if next_job is None or job.next_run < next_job.next_run:
                    next_job = job

        if next_job:
            delta = next_job.next_run - now
            minutes = int(delta.total_seconds() / 60)
            next_run_in = f"{minutes}m" if minutes > 0 else "now"

        return {
            "running": self._running,
            "enabled": self.config.enabled,
            "total_jobs": len(self.jobs),
            "enabled_jobs": sum(1 for j in self.jobs.values() if j.enabled),
            "next_job": next_job.name if next_job else None,
            "next_run_in": next_run_in,
        }


if __name__ == "__main__":
    # There is NO standalone scheduler process. The live scheduler is
    # gateway-attached: NavigGateway._start_cron() constructs THE CronService
    # singleton and starts its loop (in-process consumers — Telegram commands,
    # deck routes — resolve it via get_live_service()). This module used to
    # have no runner at all, so `python -m navig.scheduler.cron_service`
    # imported and exited 0: the supervisor's former `scheduler` child respawned
    # that silent no-op forever. Fail loudly instead of pretending to serve.
    raise SystemExit(
        "navig.scheduler.cron_service has no standalone runner — cron runs "
        "inside the gateway (NavigGateway._start_cron). "
        "Start it with: navig gateway start"
    )
