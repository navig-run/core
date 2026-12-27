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
