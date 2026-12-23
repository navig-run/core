"""A health check that fails after the request started reports the time it took."""
from __future__ import annotations

import asyncio
import importlib
import itertools
import time

import pytest


@pytest.mark.parametrize(
    ("module", "cls"),
    [
        ("slack", "SlackConnector"),
        ("notion", "NotionConnector"),
        ("github", "GitHubConnector"),
        ("google_drive", "GoogleDriveConnector"),
        ("linear", "LinearConnector"),
    ],
)
def test_a_failed_request_keeps_its_elapsed_time(monkeypatch, module, cls):
    mod = importlib.import_module(f"navig.connectors.{module}.connector")
    connector = getattr(mod, cls)()
    clock = itertools.count(100.0, 2.0)
    monkeypatch.setattr(mod, "HTTPX_AVAILABLE", True, raising=False)
    # The check fails building the request, after the timer started.
    monkeypatch.setattr(connector, "_headers", _boom, raising=False)
    monkeypatch.setattr(connector, "_gql", _boom, raising=False)

    async def _run():
        monkeypatch.setattr(time, "monotonic", lambda: next(clock))
        try:
            return await connector.health_check()
        finally:
            monkeypatch.undo()

    status = asyncio.run(_run())

    assert not status.ok
    assert status.latency_ms >= 2000


def _boom(*args, **kwargs):
    raise TimeoutError("request timed out")
