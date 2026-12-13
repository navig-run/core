"""A pytest-timeout ceiling that fails the TEST, not the xdist worker.

The gate runs pytest with ``--timeout=N --timeout-method=thread`` (there is no SIGALRM on
Windows). pytest-timeout's thread method answers a slow test with ``os._exit(1)`` — the
whole worker process dies. Under ``-n N --dist loadgroup`` xdist then replaces the worker
and, measured on main-integration (2026-12-01, twice), the controller and the new worker
deadlock: the run sits at ~99% until the step's 60-minute cap kills it, and because
``-q`` never prints node ids the log does not even name the test that was slow.

This module overrides the timer (``pytest_timeout_set_timer`` is a firstresult hook):

1. At the ceiling, it raises :class:`TestTimeout` asynchronously in the thread running
   the test (``PyThreadState_SetAsyncExc``). Python code — an AST walk, an in-process
   CLI run — stops at the next bytecode, the test FAILS with its traceback and node id,
   and the worker carries on with the next test.
2. A test stuck inside one C call (a socket read, a blocking wait) never reaches the next
   bytecode, so after ``GRACE_S`` more seconds the original pytest-timeout handler runs
   (stack dump + ``os._exit``) exactly as before. Nothing hangs longer than it used to.

When the soft timer fires it also attaches every thread's stack to the test's report
(section ``timeout: all threads``). A test that awaits ``asyncio.to_thread`` shows only
an idle event loop in its own traceback; the call that actually hung is on the worker
thread, and before this the log never showed it (main-integration, 2026-12-02).

``TestTimeout`` derives from ``BaseException`` so a test's own ``except Exception`` cannot
swallow the timeout and report a pass.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import traceback

import pytest

#: Extra seconds a test gets to reach Python bytecode before the hard (process) kill.
GRACE_S = 30.0


class TestTimeout(BaseException):  # noqa: N818 - reads as the outcome in a report
    """The test overran its pytest-timeout ceiling (raised by the soft timer)."""

    __test__ = False  # not a test class, despite the name


def _all_thread_stacks() -> str:
    """Every live thread's stack, named — the evidence for where a timed-out test hung."""
    names = {t.ident: t.name for t in threading.enumerate()}
    chunks = []
    for ident, frame in sys._current_frames().items():
        chunks.append(f"--- thread {names.get(ident, '?')} ({ident}) ---")
        chunks.append("".join(traceback.format_stack(frame)).rstrip())
    return "\n".join(chunks)


def _async_raise(thread_id: int, exc_type: type[BaseException] | None) -> int:
    """Schedule ``exc_type`` in ``thread_id`` (``None`` clears a pending one)."""
    return ctypes.pythonapi.PyThreadState_SetAsyncExc(
        ctypes.c_ulong(thread_id),
        ctypes.py_object(exc_type) if exc_type is not None else ctypes.c_void_p(0),
    )


@pytest.hookimpl(tryfirst=True)
def pytest_timeout_set_timer(item, settings):
    """Install the soft timer for the thread method; defer to pytest-timeout otherwise."""
    if settings.method != "thread":
        return None
    import pytest_timeout

    if not settings.disable_debugger_detection and pytest_timeout.is_debugging():
        return None

    test_thread = threading.get_ident()
    state = {"fired": False}
    lock = threading.Lock()

    def soft() -> None:
        with lock:
            if state.get("cancelled"):
                return
            state["fired"] = True
            try:
                item.add_report_section("call", "timeout: all threads", _all_thread_stacks())
            except Exception:  # noqa: BLE001 - evidence is best-effort; the timeout is not
                pass
            _async_raise(test_thread, TestTimeout)

    def hard() -> None:
        pytest_timeout.timeout_timer(item, settings)

    soft_timer = threading.Timer(settings.timeout, soft)
    hard_timer = threading.Timer(settings.timeout + GRACE_S, hard)
    for timer, kind in ((soft_timer, "soft"), (hard_timer, "hard")):
        timer.name = f"{__name__} {kind} {item.nodeid}"
        timer.daemon = True

    def cancel() -> None:
        with lock:
            state["cancelled"] = True
            if state["fired"]:
                # The test ended before the exception landed: clear it so it cannot
                # surface later inside pytest's own teardown or the next test.
                _async_raise(test_thread, None)
        soft_timer.cancel()
        hard_timer.cancel()

    item.cancel_timeout = cancel
    soft_timer.start()
    hard_timer.start()
    return True
