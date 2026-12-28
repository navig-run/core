"""``navig_web_fetch`` with ``web.read.adaptive`` on: the reader's evidence reaches MCP clients.

NAVIG OS keeps this result in its session log and shows it as a saved source, so what matters is
that a page which was not fully read never looks like one that was, and that an MCP caller can
never make the reader start a browser.
"""

from __future__ import annotations

import asyncio
import functools
import json

import pytest

from navig.mcp.tools import system as sysmod
from navig.net.ssrf import SsrfPolicy
from navig.tools import adaptive_read as ar
from navig.tools import web
from tests.web.read_site.server import ReadSite


class _Server:
    _config = None


@pytest.fixture
def site():
    with ReadSite() as server:
        yield server


@pytest.fixture(autouse=True)
def reader(monkeypatch):
    """Adaptive on, no light engine configured, loopback allowed, and a browser that must not run."""

    async def no_browser(*_a, **_k):
        raise AssertionError("an MCP read started a browser")

    monkeypatch.setattr(web, "_fetch_cache", {})
    monkeypatch.setattr(web, "get_web_config", lambda *_a, **_k: {"fetch": {"enabled": True}})
    monkeypatch.setattr(ar, "_settings", lambda: {"adaptive": "true"})
    monkeypatch.setattr(ar, "_run_browser", no_browser)
    monkeypatch.setattr(
        ar, "ReadRequest",
        functools.partial(ar.ReadRequest, policy=SsrfPolicy(allow_private_network=True)),
    )


def fetch(url, **args):
    return sysmod._tool_web_fetch(_Server(), {"url": url, **args})


def test_complete_read_carries_evidence_and_the_selected_passage(site):
    out = fetch(site.url("/s/short"), question="What is the latest stable version?")
    assert out["success"] is True and out["read_status"] == "complete"
    assert "error" not in out
    assert out["requested_url"] == out["final_url"] == site.url("/s/short")
    assert "4.2.1" in out["text"] and "4.2.1" in out["evidence"]["passage"]
    assert {"final_url", "title", "retrieved_at", "sha256"} <= set(out["evidence"])
    assert json.loads(json.dumps(out)) == out
    assert "question" not in " ".join(site.log)


def test_final_url_is_the_page_that_answered(site):
    out = fetch(site.url("/s/redirect"))
    assert out["requested_url"] == site.url("/s/redirect")
    assert out["final_url"] == out["evidence"]["final_url"] == site.url("/s/article")


@pytest.mark.parametrize("path", ["/t/404", "/t/403", "/t/login", "/t/captcha", "/j/root"])
def test_an_unread_page_is_never_a_success(site, path):
    out = fetch(site.url(path))
    assert out["success"] is False and out["error"]
    assert out["read_status"] in ("partial", "blocked", "failed") and out["read_reason"]


def test_works_from_inside_a_running_event_loop(site):
    async def handler():
        return fetch(site.url("/s/short"))

    assert asyncio.run(handler())["success"] is True


def test_the_kill_switch_still_wins(site, monkeypatch):
    monkeypatch.setattr(web, "get_web_config", lambda *_a, **_k: {"fetch": {"enabled": "false"}})
    assert fetch(site.url("/s/short")) == {"error": "Web fetch is disabled in configuration"}
    assert site.log == []


def test_adaptive_off_keeps_the_old_result(site, monkeypatch):
    monkeypatch.setattr(ar, "_settings", lambda: {"adaptive": "false"})
    seen = []

    class Result:
        success, error, text, title = True, None, "hi", "ok"
        final_url = "http://example.com"
        status_code, truncated, cached = 200, False, False

    monkeypatch.setattr(web, "web_fetch", lambda **kw: seen.append(kw) or Result())
    out = fetch("http://example.com", question="ignored by the plain fetch")
    assert not {"read_status", "read_reason", "evidence"} & set(out)
    assert seen and "question" not in seen[0]


def test_a_default_read_stays_under_the_size_a_client_summarises(site, monkeypatch):
    seen = []
    real = ar.read_page

    async def spy(request):
        seen.append(request)
        return await real(request)

    monkeypatch.setattr(ar, "read_page", spy)
    fetch(site.url("/s/short"))
    fetch(site.url("/s/article"), max_chars=1234)
    assert [r.max_chars for r in seen] == [sysmod._EVIDENCE_MAX_CHARS, 1234]
    assert not any(r.allow_browser for r in seen)
