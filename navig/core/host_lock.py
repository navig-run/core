"""Per-host advisory lock — stop two agent sessions mutating the same server at once.

Why this exists
---------------
On 2026-08-24 two Claude sessions operated on ``cybesis-vps`` simultaneously with no
interlock. One was fixing two down websites; the other was decommissioning the host's
legacy web stack. Inside one hour the second session ran a full ``apt upgrade``, purged
apache2 + php8.3 + HestiaCP, rewrote root's crontab and **rebooted the box** — while the
first session was in the middle of recreating containers. Nothing was lost, but only by
luck: a package purge landing between "stop old container" and "start new one" would have
left a production site down with nobody realising why.

``navig repo`` already solves exactly this for git checkouts (``.dev/agent.lock``). This
is the same idea for the other thing agents mutate: **remote hosts**. Schema and TTL
semantics are deliberately kept parallel to :mod:`navig.commands.repo` so the two feel
like one mechanism.

Session identity — read this before trusting the lock
----------------------------------------------------
A lock is only as good as its notion of "who am I". Every ``navig`` invocation is a fresh
process, usually from a fresh shell, so process identity is useless: consecutive calls
from the *same* agent would look like different sessions (self-blocking), while two
*different* agents on the same machine would look identical (no protection at all).

So identity must be supplied. In precedence order:

1. ``NAVIG_SESSION_ID`` — explicit, and the correct answer for agents.
2. ``CLAUDE_SESSION_ID`` / ``CLAUDE_CODE_SESSION_ID`` — set by some Claude Code versions.
3. A terminal-scoped id (``WT_SESSION`` under Windows Terminal, the conhost window
   under a classic console, the controlling tty on POSIX).
4. ``user@machine`` — a last resort that is **honest but weak**: two agents sharing one
   account collapse to one identity, which is precisely the case this module exists to
   catch.

:func:`identity_quality` reports which tier was used so callers can warn instead of
implying a protection that is not there. Agents should export ``NAVIG_SESSION_ID``.

Liveness — a lock whose session is gone is not a lock
-----------------------------------------------------
The TTL is a backstop, not the release. On 2026-09-15 a deploy of one app waited on a
lock held by a session of *another* app that had finished its turn ~40 minutes earlier —
the lock simply outlived the work, twice in one evening. When the holder is a Claude Code
session, its registry entry (``~/.claude/sessions/<pid>.json``, carrying ``sessionId`` and
``pid``) says whether that process still exists. A lock whose session process is dead is
classified ``stale`` at once (:func:`session_alive`), regardless of age; a session the
registry does not know (a plain shell, another tool) keeps the TTL semantics — liveness is
only ever used to *shorten* a wait, never to make a live lock look dead.

Two kinds of claim — a one-shot command is not a session's whole afternoon
--------------------------------------------------------------------------
On 2026-09-20 a production deploy waited 90 minutes and gave up: the host was "held" by a
session that had run one ``navig run "docker logs …"`` and gone on to unrelated work. The
session was alive (so liveness could not free it) and the 60-minute TTL was the only way
out — a read of a log file cost another app an hour. So a claim now carries its ``kind``:

* ``implicit`` — taken by :func:`guard` on behalf of a command (``navig run``, a remote
  file write, ``navig docker …``). Expires after :data:`IMPLICIT_TTL_MINUTES` of
  inactivity: long enough for a build step to finish, short enough that a session which
  merely ran something and moved on stops blocking. Every further command refreshes it.
* ``explicit`` — ``navig host lock acquire``: the session *said* it is operating the host
  (a deploy, a migration). Keeps the full :data:`LOCK_TTL_MINUTES`, and an implicit claim
  from the same session never downgrades it.

A running command keeps its claim alive
---------------------------------------
The TTL measures *inactivity*, but only the start of a command used to refresh it: a
25-minute build outlived its 20-minute implicit claim and a second session could take the
host mid-build. :func:`guard` therefore starts a heartbeat (:func:`_keep_alive`) that
refreshes the lock until the CLI command that asked for it ends. A killed process stops
refreshing, so its claim still idles out normally.

A lock written before ``kind`` existed reads as explicit — the old behaviour, never a
surprise shortening for a lock someone may be relying on.
"""

from __future__ import annotations

import asyncio
import getpass
import json
import logging
import os
import platform
import socket
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# Keep in sync with navig.commands.repo.LOCK_TTL_MINUTES — one mental model for both locks.
LOCK_TTL_MINUTES = 60
#: An implicit claim (one command, not a declared operation) idles out this much sooner.
IMPLICIT_TTL_MINUTES = 20
#: How often a running command refreshes its claim — well inside the shortest TTL.
HEARTBEAT_SECONDS = 5 * 60.0
#: Upper bound on one command's heartbeat, so a wedged command cannot hold a host for ever.
HEARTBEAT_MAX_SECONDS = 6 * 60 * 60.0
#: Commands that host OTHER work for as long as the operator leaves them open. Their context
#: ends when the program closes, not when the guarded operation does.
_HOSTING_COMMANDS = frozenset({"menu", "interactive", "shell", "repl"})
#: Accepted values of a lock's ``kind``; anything else (or nothing) reads as explicit.
CLAIM_KINDS = ("implicit", "explicit")

#: ``NAVIG_HOST_LOCK`` accepts these. ``block`` refuses to run while another live session
#: holds the host; ``warn`` prints and continues; ``off`` disables the check entirely.
MODES = ("block", "warn", "off")
DEFAULT_MODE = "block"


# ── identity ─────────────────────────────────────────────────────────────────


def _tty_token() -> str | None:
    """A per-terminal token, when the platform offers one."""
    wt = os.environ.get("WT_SESSION")  # Windows Terminal
    if wt:
        return f"wt:{wt}"
    if sys.platform == "win32":
        # A classic console (PowerShell 5.1, cmd, VS Code's ConPTY) sets no
        # WT_SESSION, so two PowerShell windows on one account were both
        # `user@host` — indistinguishable in the audit, which is precisely the
        # "who ran `cdp stop` at the second the daemon died" question. The
        # conhost window handle is the Windows analogue of the POSIX tty: one
        # per console, shared by every process in it, reused only after the
        # console closes (as a pts number is). It is 0 for a windowless process
        # (CREATE_NO_WINDOW, pythonw), so a daemon-spawned subprocess falls
        # through to the honest weak tier rather than posing as a terminal.
        try:
            import ctypes

            hwnd = int(ctypes.windll.kernel32.GetConsoleWindow())  # type: ignore[attr-defined]
            if hwnd:
                return f"con:{hwnd:x}"
        except (AttributeError, OSError, ValueError):
            pass
    for stream in (sys.stdin, sys.stdout):
        try:
            if stream is not None and stream.isatty():
                name = os.ttyname(stream.fileno())  # type: ignore[attr-defined]
                if name:
                    return f"tty:{name}"
        except (OSError, AttributeError, ValueError):
            continue
    return None


def session_id() -> str:
    """Best-effort identity for the calling session. See module docstring."""
    for var in ("NAVIG_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        val = os.environ.get(var)
        if val and val.strip():
            return val.strip()
    tty = _tty_token()
    if tty:
        return tty
    try:
        user = getpass.getuser()
    except Exception:  # pragma: no cover - exotic environments
        user = "unknown"
    return f"{user}@{platform.node() or socket.gethostname()}"


def identity_quality() -> str:
    """``"explicit"`` | ``"terminal"`` | ``"weak"`` — how trustworthy :func:`session_id` is."""
    for var in ("NAVIG_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        val = os.environ.get(var)
        if val and val.strip():
            return "explicit"
    return "terminal" if _tty_token() else "weak"


def mode() -> str:
    """Enforcement mode from ``NAVIG_HOST_LOCK`` (default ``block``)."""
    raw = (os.environ.get("NAVIG_HOST_LOCK") or DEFAULT_MODE).strip().lower()
    return raw if raw in MODES else DEFAULT_MODE


# ── storage ──────────────────────────────────────────────────────────────────


def lock_dir(base_dir: Path | None = None) -> Path:
    """Directory holding host locks — ``config_dir()/locks``.

    Resolved through :func:`navig.platform.paths.config_dir` rather than
    ``Path.home()/".navig"`` so a custom ``NAVIG_CONFIG_DIR`` is honoured. Hardcoding home
    would split-brain the lock: one session writing to the configured dir while another
    reads the real home means neither sees the other — the precise failure this module
    exists to prevent.
    """
    if base_dir is None:
        override = os.environ.get("NAVIG_HOST_LOCK_DIR")
        if override:
            return Path(override)
        from navig.platform.paths import config_dir

        base_dir = config_dir()
    return Path(base_dir) / "locks"


def _safe_name(host: str) -> str:
    """A filesystem-safe lock-file stem that stays UNIQUE per host name.

    A name that needs no escaping is used as-is (so existing lock paths do not move).
    Any name that does gets a short hash of the FULL original appended: replacing the
    unsupported characters alone made ``prod us`` and ``prod_us`` share one lock, so
    operations on unrelated servers blocked or released each other.
    """
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in host)
    if safe and safe == host:
        return safe
    import hashlib  # noqa: PLC0415 — only on the escaping path

    digest = hashlib.sha256(host.encode("utf-8")).hexdigest()[:12]
    return f"{safe or '_'}-{digest}"


def lock_path(host: str, base_dir: Path | None = None) -> Path:
    return lock_dir(base_dir) / f"host-{_safe_name(host)}.lock"


def read_lock(host: str, base_dir: Path | None = None) -> dict | None:
    """Parsed lock, or ``None`` when absent/corrupt (a corrupt lock must never block)."""
    try:
        return json.loads(lock_path(host, base_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ── state ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LockState:
    state: str  # "free" | "mine" | "held" | "stale"
    age_minutes: float | None = None
    session: str | None = None
    user: str | None = None
    machine: str | None = None
    command: str | None = None
    claimed_at: str | None = None
    #: why a lock is ``stale`` — ``"expired"`` (TTL) or ``"session ended"`` (dead process)
    reason: str | None = None
    #: ``implicit`` (a command claimed it) or ``explicit`` (``navig host lock acquire``)
    kind: str | None = None
    #: the idle TTL that applies to this lock, in minutes
    ttl_minutes: int | None = None

    @property
    def blocking(self) -> bool:
        """Another session holds this host and the lock has not expired."""
        return self.state == "held"


def claude_sessions_dir() -> Path:
    """Where Claude Code registers live sessions (``NAVIG_CLAUDE_SESSIONS_DIR`` overrides)."""
    override = os.environ.get("NAVIG_CLAUDE_SESSIONS_DIR")
    if override:
        return Path(override)
    return Path.home() / ".claude" / "sessions"


def session_alive(session: str | None, sessions_dir: Path | None = None) -> bool | None:
    """Is the process behind ``session`` still running?

    ``True``/``False`` when the Claude Code session registry knows the session (an entry
    whose ``sessionId`` matches, checked against its ``pid``); ``None`` when it does not —
    the caller must then fall back to the TTL. Any read/parse error is ``None`` too: a
    broken registry must never turn a live lock into a stale one.
    """
    if not session or session == "?":
        return None
    directory = sessions_dir or claude_sessions_dir()
    try:
        entries = list(directory.glob("*.json"))
    except OSError:
        return None
    # A resumed session can leave its old ``<old-pid>.json`` beside the current
    # ``<new-pid>.json``, both carrying the same sessionId: one live entry means alive, and
    # only "every match known and dead" means gone — never the first dead one found.
    dead = False
    unknown = False
    for entry in entries:
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or str(data.get("sessionId") or "") != session:
            continue
        pid = data.get("pid")
        if not isinstance(pid, int) or pid <= 0:
            unknown = True
            continue
        try:
            import psutil

            if psutil.pid_exists(pid):
                return True
        except Exception:
            unknown = True
            continue
        dead = True
    if unknown:
        return None
    return False if dead else None


def lock_state(
    lock: dict | None,
    *,
    me: str | None = None,
    now: datetime | None = None,
    alive=session_alive,
) -> LockState:
    """Classify a lock relative to the calling session.

    ``alive`` is the liveness probe (injectable for tests): a lock held by a session whose
    process is known to be gone is ``stale`` immediately, whatever its age.
    """
    if not lock:
        return LockState(state="free")
    me = me or session_id()
    now = now or datetime.now(timezone.utc)

    kind = claim_kind(lock)
    ttl = ttl_for(kind)
    meta = {
        "session": str(lock.get("session_id") or "?"),
        "user": lock.get("user"),
        "machine": lock.get("machine"),
        "command": lock.get("command"),
        "claimed_at": lock.get("claimed_at"),
        "kind": kind,
        "ttl_minutes": ttl,
    }

    try:
        updated = datetime.fromisoformat(str(lock.get("updated_at", "")))
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        age = (now - updated).total_seconds() / 60
    except ValueError:
        # Unparseable timestamp: treat as stale rather than jamming the host forever.
        return LockState(state="stale", age_minutes=None, reason="unreadable", **meta)

    if meta["session"] == me:
        return LockState(state="mine", age_minutes=round(age, 1), **meta)
    if age > ttl:
        return LockState(state="stale", age_minutes=round(age, 1), reason="expired", **meta)
    try:
        gone = alive(meta["session"]) is False
    except Exception:
        gone = False  # a probe that blows up must not decide anything
    if gone:
        return LockState(state="stale", age_minutes=round(age, 1), reason="session ended", **meta)
    return LockState(state="held", age_minutes=round(age, 1), **meta)


def claim_kind(lock: dict | None) -> str:
    """``implicit`` or ``explicit``; a lock without a ``kind`` (older navig) is explicit."""
    kind = (lock or {}).get("kind")
    return kind if kind in CLAIM_KINDS else "explicit"


def ttl_for(kind: str) -> int:
    """Idle minutes before a claim of this ``kind`` stops blocking."""
    return IMPLICIT_TTL_MINUTES if kind == "implicit" else LOCK_TTL_MINUTES


# ── mutation ─────────────────────────────────────────────────────────────────


def _atomic_write(path: Path, payload: dict) -> None:
    """Write via a temp file + replace so a crash can't leave a half-written lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".lock-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


#: How long :func:`exclusive` waits for another process's check-and-claim to finish.
_MUTEX_TIMEOUT_S = 10.0


@contextmanager
def exclusive(host: str, base_dir: Path | None = None) -> Iterator[None]:
    """Serialise one host's read-classify-claim across processes.

    :func:`claim` writes with ``os.replace``, which guarantees a whole file, not an exclusive
    acquisition: two sessions that both see a free or stale lock would both claim it, and
    the last writer wins while both proceed against the server. Holding this OS-level lock
    on a sidecar file around the check and the claim makes the acquisition one atomic step.
    The OS drops the lock when its holder dies, so a crash can never jam the host; a
    timeout (something is badly wrong) proceeds unserialised rather than blocking forever.
    """
    path = Path(f"{lock_path(host, base_dir)}.mutex")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+b")  # noqa: SIM115 - held open for the whole critical section
    except OSError as exc:
        logger.debug("host lock: no mutex for %r (%s) — continuing unserialised", host, exc)
        yield
        return
    locked = False
    try:
        deadline = time.monotonic() + _MUTEX_TIMEOUT_S
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    logger.warning("host lock: mutex for %r busy past %ss — continuing", host, _MUTEX_TIMEOUT_S)
                    break
                time.sleep(0.02)
        yield
    finally:
        if locked:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def claim(
    host: str,
    command: str | None = None,
    *,
    base_dir: Path | None = None,
    me: str | None = None,
    kind: str = "explicit",
) -> dict:
    """Claim or refresh the lock for ``host``. Returns the written payload.

    Refreshing preserves the original ``claimed_at`` so "held for 40 minutes" stays true
    across many commands in one session. ``kind`` is ``implicit`` for a claim made on a
    command's behalf and ``explicit`` for ``navig host lock acquire``; a refresh never
    downgrades an explicit hold to implicit.
    """
    if kind not in CLAIM_KINDS:
        raise ValueError(f"kind must be one of {CLAIM_KINDS}, not {kind!r}")
    me = me or session_id()
    now = datetime.now(timezone.utc).isoformat()
    existing = read_lock(host, base_dir)
    claimed_at = now
    if existing and str(existing.get("session_id")) == me:
        claimed_at = str(existing.get("claimed_at") or now)
        if claim_kind(existing) == "explicit":
            kind = "explicit"

    try:
        user = getpass.getuser()
    except Exception:  # pragma: no cover
        user = "unknown"

    payload = {
        "host": host,
        "session_id": me,
        "identity_quality": identity_quality(),
        "user": user,
        "machine": platform.node() or socket.gethostname(),
        "pid": os.getpid(),
        "command": (command or "")[:200] or None,
        "kind": kind,
        "claimed_at": claimed_at,
        "updated_at": now,
        "nonce": uuid.uuid4().hex[:8],
    }
    _atomic_write(lock_path(host, base_dir), payload)
    return payload


def refresh(host: str, *, base_dir: Path | None = None, me: str | None = None) -> bool:
    """Mark this session's existing claim as active now. ``False`` when it is not ours.

    Unlike :func:`claim` it never creates or takes over a lock: a claim that was released,
    or taken by another session, stays that way.
    """
    me = me or session_id()
    with exclusive(host, base_dir):
        lock = read_lock(host, base_dir)
        if not lock or str(lock.get("session_id")) != me:
            return False
        lock["updated_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write(lock_path(host, base_dir), lock)
    return True


def _running_command():
    """The CLI context whose end is the end of the guarded work, or ``None``.

    ``None`` outside a CLI command, inside an event loop (the daemon and the MCP server run
    many operations under one never-ending command) and for the hosting commands. Those
    callers keep the plain TTL: a heartbeat there would hold the host until the process exits.
    """
    try:
        asyncio.get_running_loop()
        return None
    except RuntimeError:
        pass
    try:
        from navig.core.click_compat import get_current_context

        ctx = get_current_context(silent=True)
        node = ctx
        while node is not None:
            if node.info_name in _HOSTING_COMMANDS:
                return None
            node = node.parent
        return ctx
    except Exception as exc:  # noqa: BLE001 — no context means no heartbeat, never no command
        logger.debug("host lock: no command context (%s)", exc)
        return None


def _keep_alive(host: str, base_dir: Path | None = None) -> threading.Event | None:
    """Refresh this session's claim until the current CLI command ends.

    Returns the event that stops the heartbeat, or ``None`` when none was started.
    """
    ctx = _running_command()
    if ctx is None:
        return None
    # Resolve identity and location NOW: both read the environment, which can change.
    me = session_id()
    if base_dir is None:
        base_dir = lock_dir().parent if not os.environ.get("NAVIG_HOST_LOCK_DIR") else None
    stop = threading.Event()
    deadline = time.monotonic() + HEARTBEAT_MAX_SECONDS

    def beat() -> None:
        while not stop.wait(HEARTBEAT_SECONDS) and time.monotonic() < deadline:
            try:
                if not refresh(host, base_dir=base_dir, me=me):
                    return
            except OSError as exc:  # a busy file: the next beat retries well inside the TTL
                logger.debug("host lock: heartbeat for %r failed (%s)", host, exc)

    ctx.call_on_close(stop.set)
    threading.Thread(target=beat, name=f"host-lock-{host}", daemon=True).start()
    return stop


def release(
    host: str,
    *,
    force: bool = False,
    base_dir: Path | None = None,
    me: str | None = None,
) -> tuple[bool, str]:
    """Release the lock. Returns ``(released, reason)``.

    Refuses to drop a *live* lock owned by someone else unless ``force`` — stealing one
    is how you clobber the work it was protecting.
    """
    path = lock_path(host, base_dir)
    lock = read_lock(host, base_dir)
    if not lock:
        return True, "no lock present"

    st = lock_state(lock, me=me)
    if st.state == "held" and not force:
        return False, (
            f"held by session {st.session} ({st.user}@{st.machine}), "
            f"active {st.age_minutes}m ago — pass --force only if that session is dead"
        )
    try:
        path.unlink()
    except FileNotFoundError:
        return True, "no lock present"
    except OSError as exc:
        return False, f"could not remove lock: {exc}"
    return True, "released" if st.state != "stale" else "released (was stale)"


def describe(st: LockState, host: str) -> str:
    """Human-readable one-liner for a conflicting lock."""
    return (
        f"host '{host}' is being operated by another session\n"
        f"  session : {st.session}\n"
        f"  who     : {st.user}@{st.machine}\n"
        f"  since   : {st.claimed_at} (active {st.age_minutes}m ago)\n"
        f"  command : {st.command or '?'}\n"
        f"  kind    : {st.kind or 'explicit'} (frees after {st.ttl_minutes or LOCK_TTL_MINUTES}m idle)"
    )


# ── enforcement ──────────────────────────────────────────────────────────────


def guard(host: str, command: str | None = None, *, base_dir: Path | None = None) -> LockState:
    """Claim ``host`` for this session, refusing to proceed if another session holds it.

    Called by mutating operations (``navig run``, remote file writes). Returns the
    pre-existing :class:`LockState` so callers can report what happened.

    Honours ``NAVIG_HOST_LOCK``: ``block`` (default) raises ``typer.Exit(2)`` on
    conflict, ``warn`` prints and continues, ``off`` skips entirely. ``off`` is also
    implied for the local host, where there is no remote to protect.
    """
    current = mode()
    if current == "off":
        return LockState(state="free")

    with exclusive(host, base_dir):
        st = lock_state(read_lock(host, base_dir))
        if not st.blocking:
            claim(host, command, base_dir=base_dir, kind="implicit")

    if st.blocking:
        from navig import console_helper as ch

        if current == "warn":
            ch.warning(
                f"Another session is operating '{host}' — continuing anyway (NAVIG_HOST_LOCK=warn).",
                describe(st, host),
            )
        else:
            ch.error(
                f"Refusing to operate '{host}' — another session holds it.",
                describe(st, host) + "\n\nOptions:\n"
                f"  • wait — the lock frees the moment that session ends, or after {st.ttl_minutes or LOCK_TTL_MINUTES}m of inactivity\n"
                f"  • navig host lock status {host}      (inspect)\n"
                f"  • navig host lock release {host} --force   (only if that session is dead)\n"
                "  • NAVIG_HOST_LOCK=warn navig ...     (proceed anyway, this once)",
            )
            import typer as _typer

            raise _typer.Exit(2)
        return st

    _keep_alive(host, base_dir)
    if identity_quality() == "weak" and st.state == "free":
        # Say it once per claim rather than implying protection that isn't there — on
        # STDERR: a notice on stdout is sitting in front of a `--json` payload (measured
        # 2026-10-30: `navig run --json` output began with this line and stopped parsing).
        print(
            "host lock: weak identity (set NAVIG_SESSION_ID to make multi-agent detection reliable)",
            file=sys.stderr,
        )
    return st


def guard_remote(config_manager, host: str | None, command: str | None = None) -> LockState | None:
    """:func:`guard`, skipped for the local host. Returns ``None`` when skipped.

    The one-liner every mutating remote command should call. Keeping the local-host
    exemption in here rather than at each call site means a new command cannot forget it
    — and cannot accidentally lock a host that is just this machine.
    """
    if not host:
        return None
    try:
        if config_manager.is_local_host(host):
            return None
    except Exception:
        # An unknown/odd host is treated as remote: locking something local by mistake is
        # a minor annoyance, failing to lock a real server is the bug we are fixing.
        pass
    return guard(host, command)


def try_guard_remote(config_manager, host: str | None, command: str | None = None) -> LockState | None:
    """:func:`guard_remote` without the console/typer exit — for non-CLI callers (deck HTTP).

    Same claim semantics, but the conflict is RETURNED instead of raised:

    * ``None`` — proceed (skipped: no host, local host, ``NAVIG_HOST_LOCK=off``, or a
      warn-mode conflict that continues by design; or the host was claimed for this session);
    * a blocking :class:`LockState` — another session holds the host in ``block`` mode;
      the caller maps that to HTTP 409 and must NOT execute.

    Never raises, never prints to the console: an HTTP request has no terminal to explain
    itself on, so the caller renders :func:`describe` in its error payload instead.
    """
    if not host:
        return None
    try:
        if config_manager.is_local_host(host):
            return None
    except Exception:
        # Same trade-off as guard_remote: an unknown host is treated as remote.
        pass
    current = mode()
    if current == "off":
        return None
    with exclusive(host):
        st = lock_state(read_lock(host))
        if not st.blocking:
            claim(host, command, kind="implicit")
    if st.blocking:
        if current == "warn":
            logger.warning(
                "host lock: another session operates %r — continuing anyway (NAVIG_HOST_LOCK=warn): %s",
                host,
                describe(st, host),
            )
            return None
        return st
    return None
