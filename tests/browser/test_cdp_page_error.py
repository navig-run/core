"""A page that will not load is an ordinary error, not a navig crash."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

pw = pytest.importorskip("playwright.async_api")

from navig_browser import cdp_actions  # noqa: E402
from navig_browser.commands.cdp import cdp_app  # noqa: E402


def _navigate_raises(monkeypatch, exc):
    async def navigate(*_a, **_k):
        raise exc

    monkeypatch.setattr(cdp_actions, "navigate", navigate)


def test_a_page_that_times_out_is_reported_plainly(monkeypatch):
    _navigate_raises(monkeypatch, pw.TimeoutError("Page.goto: Timeout 30000ms exceeded.\nCall log:\n  - x"))
    result = CliRunner().invoke(cdp_app, ["nav", "http://localhost:1/", "-p", "9222", "--json"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), "handled, so no crash report is filed"
    assert json.loads(result.output) == {"ok": False, "error": "Timeout 30000ms exceeded."}


def test_a_fault_of_our_own_still_crashes(monkeypatch):
    _navigate_raises(monkeypatch, KeyError("bug"))
    result = CliRunner().invoke(cdp_app, ["nav", "http://localhost:1/", "-p", "9222"])
    assert isinstance(result.exception, KeyError)


def test_a_page_that_never_answers_is_reported_plainly(monkeypatch):
    """2026-12-28: `cdp eval` on a busy page ran into the two-minute limit and was filed as a
    crash, with an empty message."""
    import asyncio

    from navig_browser import cdp_runtime

    async def navigate(*_a, **_k):
        await asyncio.sleep(3)

    monkeypatch.setattr(cdp_actions, "navigate", navigate)
    monkeypatch.setattr(cdp_runtime.run, "__defaults__", (0.05,))
    result = CliRunner().invoke(cdp_app, ["nav", "http://localhost:1/", "-p", "9222", "--json"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), "handled, so no crash report is filed"
    answer = json.loads(result.output)
    assert answer["ok"] is False and "no answer from the page within 0.05 s" in answer["error"]


def test_a_timeout_raised_by_our_own_code_still_crashes(monkeypatch):
    from navig_browser.cdp_runtime import CdpTimeout

    _navigate_raises(monkeypatch, TimeoutError("ours"))
    result = CliRunner().invoke(cdp_app, ["nav", "http://localhost:1/", "-p", "9222"])
    assert isinstance(result.exception, TimeoutError)
    assert not isinstance(result.exception, CdpTimeout)
