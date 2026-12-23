"""Backup freshness: is the newest backup in a folder young enough?

A nightly backup fails silently in the usual ways — a share that did not
re-mount after a reboot, a timer that stopped, a box that is off. Each of them
looks the same from the outside: no new file. So this checks the one thing
they all break: the age of the newest matching file in the backup folder.

``check()`` is pure (folder → verdict). ``latch()`` turns verdicts into edges
using a small JSON state file, so a stale backup alerts ONCE and its recovery
announces ONCE — an hourly or daily run never repeats the same alarm.
"""

from __future__ import annotations

import fnmatch
import logging
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# A newest backup dated further than this into the future is a clock or copy fault,
# not a fresh backup: clamping its age to 0 would hide a stopped job until that date.
FUTURE_SKEW_TOLERANCE_HOURS = 1.0


@dataclass(frozen=True)
class Verdict:
    name: str
    path: str
    ok: bool
    reason: str
    newest: str | None = None
    age_hours: float | None = None
    max_age_hours: float = 0.0
    pattern: str = "*"

    @property
    def key(self) -> str:
        """The latch-state key: folder + pattern. ``name`` is only the display
        label, and two folders can share one (``/mnt/a/backups`` and
        ``/mnt/b/backups`` both default to ``backups``)."""
        return f"{self.path}|{self.pattern}"


def check(folder: Path, *, name: str, max_age_hours: float, pattern: str = "*",
          now: float | None = None) -> Verdict:
    now = time.time() if now is None else now
    if not folder.is_dir():
        return Verdict(name, str(folder), False, "folder unreachable (share not mounted, or the path moved)",
                       max_age_hours=max_age_hours, pattern=pattern)
    newest: tuple[float, Path] | None = None
    try:
        for entry in folder.iterdir():
            if not entry.is_file() or not fnmatch.fnmatch(entry.name, pattern):
                continue
            mtime = entry.stat().st_mtime
            if newest is None or mtime > newest[0]:
                newest = (mtime, entry)
    except OSError as exc:
        return Verdict(name, str(folder), False, f"folder unreadable ({exc})", max_age_hours=max_age_hours,
                       pattern=pattern)
    if newest is None:
        return Verdict(name, str(folder), False, f"no file matching {pattern!r}", max_age_hours=max_age_hours,
                       pattern=pattern)
    if (newest[0] - now) / 3600.0 > FUTURE_SKEW_TOLERANCE_HOURS:
        return Verdict(name, str(folder), False,
                       "newest backup has a future timestamp (clock skew?) — freshness unknown",
                       newest[1].name, None, max_age_hours, pattern)
    age = max(0.0, (now - newest[0]) / 3600.0)
    ok = age <= max_age_hours
    reason = "fresh" if ok else f"newest backup is {age:.0f} h old (limit {max_age_hours:.0f} h)"
    return Verdict(name, str(folder), ok, reason, newest[1].name, round(age, 1), max_age_hours,
                   pattern)


@contextmanager
def _locked(state_file: Path) -> Iterator[None]:
    """Serialise the latch's load-modify-save across overlapping watch runs.

    An atomic replace stops torn files, not a lost update: two runs that read the
    same snapshot each write back only their own key. Degrades to unlocked on a
    directory where the lock file cannot be taken — the pre-existing race, never
    a failed check.
    """
    handle = None
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        handle = open(state_file.with_suffix(state_file.suffix + ".lock"), "a+b")  # noqa: SIM115
        if sys.platform == "win32":
            import msvcrt  # noqa: PLC0415

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)  # ~10 s, then OSError
        else:
            import fcntl  # noqa: PLC0415

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except OSError as exc:
        logger.debug("backup watch lock unavailable, latching unlocked: %s", exc)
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


def latch(verdict: Verdict, state_file: Path) -> str | None:
    """``"stale"`` / ``"recovered"`` on an edge, ``None`` when nothing changed.

    The first ever run reports ``"stale"`` if stale (a silent failure that
    predates the watcher is exactly what it is for) and nothing if fresh.
    """
    from navig.core.json_io import atomic_write_json, load_json_for_update

    with _locked(state_file):
        state = load_json_for_update(state_file, default={})
        # Legacy state was keyed by the display name; read it once as a fallback.
        previous = state.get(verdict.key)
        if not isinstance(previous, dict):
            previous = state.get(verdict.name, {})
        was_ok = previous.get("ok", True) if isinstance(previous, dict) else True
        state[verdict.key] = {"ok": verdict.ok, "checked": int(time.time()), **asdict(verdict)}
        state_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(state, state_file, indent=1)
    if was_ok and not verdict.ok:
        return "stale"
    if not was_ok and verdict.ok:
        return "recovered"
    return None


def unlatch(verdict: Verdict, state_file: Path) -> None:
    """Undo the edge ``latch()`` just recorded, so the next run reports it again.

    Used when the edge's alert reached no channel: consuming the edge anyway would
    leave a stale backup silent until it recovers.
    """
    from navig.core.json_io import atomic_write_json, load_json_for_update

    with _locked(state_file):
        state = load_json_for_update(state_file, default={})
        entry = state.get(verdict.key)
        if not isinstance(entry, dict):
            return
        entry["ok"] = not verdict.ok
        atomic_write_json(state, state_file, indent=1)
