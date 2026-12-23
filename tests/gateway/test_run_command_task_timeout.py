"""A queued ``run_command`` task must not outlive the TaskWorker's timeout.

The worker bounds a task with ``asyncio.wait_for``. The handler used to run the CLI
through ``asyncio.to_thread(subprocess.run, …)``: cancelling that await stops neither
the thread nor the child, so a timed-out command kept running (up to its own 300 s
default) after its task was marked failed and its concurrency slot released.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from navig.gateway.server import NavigGateway

_SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]


class _Worker:
    def __init__(self):
        self.handlers = {}

    def handler(self, name):
        def _register(fn):
            self.handlers[name] = fn
            return fn

        return _register


@pytest.fixture
def run_command(monkeypatch):
    """The real handler, with ``navig …`` swapped for a sleeping interpreter."""
    spawned: list = []
    real_exec = asyncio.create_subprocess_exec

    async def _exec(*argv, **kwargs):
        if argv and argv[0] == "navig":
            proc = await real_exec(*_SLEEPER, **kwargs)
            spawned.append(proc)
            return proc
        return await real_exec(*argv, **kwargs)  # taskkill from the tree kill

    monkeypatch.setattr("asyncio.create_subprocess_exec", _exec)
    gw = NavigGateway.__new__(NavigGateway)
    gw.task_worker = _Worker()
    gw._register_task_handlers()
    return gw.task_worker.handlers["run_command"], spawned


async def test_a_cancelled_task_kills_its_child(run_command):
    handler, spawned = run_command

    with pytest.raises(asyncio.TimeoutError):
        # What TaskWorker does with a task timeout shorter than params["timeout"].
        await asyncio.wait_for(handler({"command": "navig wait", "timeout": 300}), timeout=1.0)

    assert len(spawned) == 1
    assert spawned[0].returncode is not None, "the child outlived its cancelled task"


async def test_the_command_timeout_kills_the_child_and_raises_timeout_expired(run_command):
    handler, spawned = run_command

    with pytest.raises(subprocess.TimeoutExpired):
        await handler({"command": "navig wait", "timeout": 0.5})

    assert spawned[0].returncode is not None
