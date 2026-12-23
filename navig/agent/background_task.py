"""
navig.agent.background_task — Background task manager for the agent.

Allows the agent to spawn long-running processes (test suites, build watchers,
servers) in the background and continue the conversation.  Output is captured to
disk files under ``~/.navig/bg_tasks/``.

FB-04 implementation.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from navig.core.aio_subprocess import terminate_process_tree
from navig.platform.paths import config_dir

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────

MAX_CONCURRENT = 10
_PROC_GRACEFUL_TIMEOUT: float = 5.0  # seconds to wait for process termination before SIGKILL
# get_output() reads at most this many trailing bytes of the output file and
# returns at most this many characters, so a huge log (or one huge line) can
# neither stall the event loop nor flood the model context.
_OUTPUT_TAIL_BYTES: int = 64 * 1024
_OUTPUT_MAX_CHARS: int = 16_000


def _default_output_dir() -> Path:
    """Resolve the bg-task output dir at CALL time — never import time.

    ``config_dir()`` honours ``NAVIG_CONFIG_DIR``; a module-level constant
    would freeze the real user home before test/daemon isolation applies
    (see ``navig/vault/migrate.py:_legacy_db_path``).
    """
    return config_dir() / "bg_tasks"


# ─────────────────────────────────────────────────────────────
# BackgroundTask dataclass
# ─────────────────────────────────────────────────────────────


@dataclass
class BackgroundTask:
    """Represents a single background task."""

    task_id: int
    label: str
    command: str
    pid: int | None = None
    started_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    exit_code: int | None = None
    output_file: str = ""

    @property
    def is_running(self) -> bool:
        """True if the task has not yet completed."""
        return self.exit_code is None

    @property
    def duration(self) -> float:
        """Elapsed wall-clock seconds since start."""
        end = self.completed_at or time.time()
        return end - self.started_at


# ─────────────────────────────────────────────────────────────
# BackgroundTaskManager
# ─────────────────────────────────────────────────────────────


class BackgroundTaskManager:
    """Manages background tasks for the agent.

    Tasks are subprocess shells whose stdout/stderr are captured to disk.
    The manager tracks up to ``MAX_CONCURRENT`` running tasks and exposes
    start / status / output / kill / list / cleanup operations.
    """

    #: Brief window after spawn during which ``start()`` lets an immediately-failing
    #: command settle, so it returns an accurate ``is_running`` instead of a phantom
    #: "running" for a process that never came up (a typo → shell exit 127, an instant
    #: crash). A healthy long-running task simply uses the full window; a dying one is
    #: detected within one poll interval, so the common fast-command case barely waits.
    _START_GRACE_SECONDS: float = 0.3
    _STARTUP_POLL_INTERVAL: float = 0.02

    def __init__(self, output_dir: Path | None = None) -> None:
        self._tasks: dict[int, BackgroundTask] = {}
        self._processes: dict[int, asyncio.subprocess.Process] = {}
        self._output_handles: dict[int, object] = {}  # open file handles
        self._monitor_futures: dict[int, asyncio.Task] = {}  # monitor coroutines
        self._next_id: int = 1
        self._output_dir: Path = output_dir or _default_output_dir()

    # ── public API ──────────────────────────────────────────

    async def start(
        self,
        command: str,
        label: str = "",
        cwd: str | None = None,
    ) -> BackgroundTask:
        """Start a background task.

        Returns shortly after spawning the subprocess — after a brief liveness
        grace (``_START_GRACE_SECONDS``) so a command that dies on startup is
        already reflected in ``task.is_running`` rather than looking identical to
        a healthy background task. A genuinely long-running task returns still
        running; a fast one may already be complete.

        Raises
        ------
        RuntimeError
            If ``MAX_CONCURRENT`` running tasks would be exceeded.
        ValueError
            If *command* is empty.
        """
        if not command or not command.strip():
            raise ValueError("command must not be empty")

        running = self._running_tasks
        if len(running) >= MAX_CONCURRENT:
            raise RuntimeError(
                f"Max {MAX_CONCURRENT} concurrent background tasks reached "
                f"({len(running)} running)"
            )

        task = BackgroundTask(
            task_id=self._next_id,
            label=label or command[:40],
            command=command,
        )
        self._next_id += 1

        # Prepare output directory and file
        self._output_dir.mkdir(parents=True, exist_ok=True)
        task.output_file = str(self._output_dir / f"task_{task.task_id}.log")

        # Open output file handle.
        # buffering=1 = line-buffered (text mode): each newline flushes to disk
        # immediately, so `get_output()` sees partial output while the process
        # is still running rather than a stale empty file for the full duration.
        output_fh = open(  # noqa: SIM115
            task.output_file,
            "w",
            encoding="utf-8",
            errors="replace",
            buffering=1,
        )

        # Determine shell
        shell_cmd: str | list[str] = command
        if os.name == "nt":
            # On Windows use cmd.exe (asyncio.create_subprocess_shell default)
            pass

        # Start subprocess
        work_dir = cwd or "."
        proc = await asyncio.create_subprocess_shell(
            shell_cmd,
            stdout=output_fh,
            stderr=asyncio.subprocess.STDOUT,
            cwd=work_dir,
        )
        task.pid = proc.pid

        # Store references
        self._tasks[task.task_id] = task
        self._processes[task.task_id] = proc
        self._output_handles[task.task_id] = output_fh

        # Monitor completion in background
        fut = asyncio.ensure_future(self._monitor(task, proc, output_fh))
        self._monitor_futures[task.task_id] = fut

        # Liveness grace: let an immediately-failing command settle so the caller
        # sees `is_running == False` (and the exit code) rather than a phantom
        # "started" for a process that never came up. The monitor is the single
        # writer of exit state; we just wait briefly for it to fire.
        await self._await_startup(task)

        logger.debug(
            "Background task #%d started: %s (pid %s, running=%s)",
            task.task_id,
            task.label,
            task.pid,
            task.is_running,
        )
        return task

    def status(self, task_id: int) -> dict:
        """Get status dict for a single task.

        Returns a dict with ``error`` key if the task is not found.
        """
        task = self._tasks.get(task_id)
        if not task:
            return {"error": f"No task with id {task_id}"}

        output_lines = self._count_output_lines(task)

        return {
            "task_id": task.task_id,
            "label": task.label,
            "command": task.command,
            "status": "running" if task.is_running else "completed",
            "duration": f"{task.duration:.1f}s",
            "exit_code": task.exit_code,
            "output_lines": output_lines,
            "pid": task.pid,
        }

    def get_output(self, task_id: int, tail: int = 50) -> str:
        """Return the last *tail* lines of output for a task.

        Returns a descriptive string if the task is not found or has no output.
        """
        task = self._tasks.get(task_id)
        if not task:
            return f"No task with id {task_id}"

        output_path = Path(task.output_file)
        if not output_path.exists():
            return "(no output yet)"

        try:
            with output_path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                start = max(0, fh.tell() - _OUTPUT_TAIL_BYTES)
                fh.seek(start)
                data = fh.read()
        except OSError as exc:
            return f"(error reading output: {exc})"

        lines = data.decode("utf-8", errors="replace").splitlines()
        if start > 0 and len(lines) > 1:
            # The first line is almost certainly cut mid-way by the byte window.
            lines = lines[1:]
        if not lines:
            return "(empty output)"

        tail = max(1, tail)
        result = "\n".join(lines[-tail:])
        if len(result) > _OUTPUT_MAX_CHARS:
            result = "[…truncated]\n" + result[-_OUTPUT_MAX_CHARS:]
        return result

    async def kill(self, task_id: int) -> bool:
        """Kill a running background task.

        Returns True if the process was successfully terminated,
        False if the task was not found or already completed.
        """
        task = self._tasks.get(task_id)
        if not task:
            return False

        if not task.is_running:
            return False

        proc = self._processes.get(task_id)
        if not proc:
            return False

        try:
            # `proc` is a SHELL — start() spawns via create_subprocess_shell — so on Windows
            # this pid is cmd.exe and the command the user actually asked to run is its CHILD.
            # terminate() there is TerminateProcess: it kills the shell INSTANTLY, so the
            # graceful wait returns success, we report killed... and the real command keeps
            # running forever, orphaned, still holding the log file it inherited. Escalating
            # to a tree kill afterwards can't help either — by then the shell is reaped and the
            # tree is unwalkable. terminate_process_tree snapshots the descendants up front.
            await terminate_process_tree(proc, grace=_PROC_GRACEFUL_TIMEOUT)
        except (ProcessLookupError, OSError) as exc:
            logger.debug("Error killing task #%d: %s", task_id, exc)
            # Mark completed anyway
            task.exit_code = -1
            task.completed_at = time.time()
            return True

        return True

    def list_tasks(self) -> list[dict]:
        """Return status dicts for all tracked tasks (running + completed)."""
        return [self.status(tid) for tid in sorted(self._tasks)]

    def cleanup(self, max_age: float = 3600.0) -> int:
        """Remove completed task records older than *max_age* seconds.

        Also deletes the corresponding output log files.
        Returns the number of tasks removed.
        """
        now = time.time()
        to_remove: list[int] = []

        for tid, task in self._tasks.items():
            if (
                not task.is_running
                and task.completed_at is not None
                and (now - task.completed_at) > max_age
            ):
                to_remove.append(tid)

        for tid in to_remove:
            task = self._tasks.pop(tid)
            self._processes.pop(tid, None)
            self._output_handles.pop(tid, None)
            try:
                Path(task.output_file).unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("cleanup: failed to remove %s: %s", task.output_file, exc)

        if to_remove:
            logger.debug("Cleaned up %d background task(s)", len(to_remove))

        return len(to_remove)

    async def shutdown(self) -> None:
        """Terminate all running tasks and wait for monitors to finish.

        This ensures all file handles are closed and asyncio tasks are
        collected — important for clean teardown on Windows.
        """
        # Kill all running processes — the whole tree, not just the shell. Terminating the
        # shell alone orphans the real command (see kill()), so a plain terminate() here left
        # every backgrounded command the agent ever started running after teardown.
        # Concurrently: each call has its own grace period, and serialising them would make
        # shutdown take grace × N.
        victims = [
            proc
            for tid, task in list(self._tasks.items())
            if task.is_running and (proc := self._processes.get(tid)) is not None
        ]
        if victims:
            await asyncio.gather(
                *(terminate_process_tree(p, grace=_PROC_GRACEFUL_TIMEOUT) for p in victims),
                return_exceptions=True,  # best-effort: a gone process must not block teardown
            )
        # Wait for all monitors to finish (they close file handles)
        pending = [
            fut for fut in self._monitor_futures.values()
            if not fut.done()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._monitor_futures.clear()

    # ── internal ────────────────────────────────────────────

    # Maximum wall-clock seconds a background task may run before the monitor
    # logs a warning.  Does NOT kill the process — use kill() for that.
    _STALL_WARN_SECONDS: float = 300.0  # 5 minutes

    async def _await_startup(self, task: BackgroundTask) -> None:
        """Give a just-spawned task a brief window to fail on startup.

        A command that dies immediately (a typo → shell exit 127, an instant
        crash) is indistinguishable from a healthy background task at the moment
        ``start()`` returns — so the agent tool would report a phantom
        "started (pid …)" for a process that never came up. We poll the monitor
        (the single writer of exit state) until the task either survives the grace
        window or records an exit: a healthy long-running task waits the full
        window, a dying one returns as soon as the monitor sees it.
        """
        deadline = time.monotonic() + self._START_GRACE_SECONDS
        while task.is_running and time.monotonic() < deadline:
            await asyncio.sleep(self._STARTUP_POLL_INTERVAL)

    async def _monitor(
        self,
        task: BackgroundTask,
        proc: asyncio.subprocess.Process,
        output_fh: object,
    ) -> None:
        """Wait for a subprocess to finish and record its exit status."""
        try:
            try:
                exit_code = await asyncio.wait_for(
                    proc.wait(), timeout=self._STALL_WARN_SECONDS
                )
            except asyncio.TimeoutError:
                # Still running after stall threshold — log and keep waiting
                # without a hard limit so long-running deploys are not killed.
                # (This used to say "Use 'navig task kill <id>' to abort" — there
                # is no such command, and `navig task` is a different system
                # entirely: it manages saved tasks, not the agent's in-flight
                # subprocesses. Do not promise an escape hatch that isn't there.)
                logger.warning(
                    "Background task #%d (%s) has been running for %.0fs with no "
                    "completion — possible SSH channel stall. Still waiting; it will "
                    "be reaped when the daemon restarts.",
                    task.task_id,
                    task.label,
                    self._STALL_WARN_SECONDS,
                )
                exit_code = await proc.wait()
            task.exit_code = exit_code
            task.completed_at = time.time()
            logger.debug(
                "Background task #%d completed: exit_code=%s duration=%.1fs",
                task.task_id,
                exit_code,
                task.duration,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Monitor error for task #%d: %s", task.task_id, exc)
            task.exit_code = -1
            task.completed_at = time.time()
        finally:
            try:
                output_fh.close()  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass
            self._output_handles.pop(task.task_id, None)

    @property
    def _running_tasks(self) -> list[BackgroundTask]:
        """Return list of currently running tasks."""
        return [t for t in self._tasks.values() if t.is_running]

    def _count_output_lines(self, task: BackgroundTask) -> int:
        """Count lines in the task's output file."""
        output_path = Path(task.output_file)
        if not output_path.exists():
            return 0
        try:
            text = output_path.read_text(encoding="utf-8", errors="replace")
            return len(text.splitlines())
        except OSError:
            return 0


# ─────────────────────────────────────────────────────────────
# Module-level singleton (lazy)
# ─────────────────────────────────────────────────────────────

_manager: BackgroundTaskManager | None = None
_manager_lock = threading.Lock()


def get_manager(output_dir: Path | None = None) -> BackgroundTaskManager:
    """Return the module-level BackgroundTaskManager singleton.

    Creates the instance on first call. If *output_dir* is supplied on the
    first call it overrides the default ``_default_output_dir()``.
    """
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                _manager = BackgroundTaskManager(output_dir=output_dir)
    return _manager


def reset_manager() -> None:
    """Reset the singleton — used by tests."""
    global _manager
    with _manager_lock:
        _manager = None
