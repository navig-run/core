"""The Playwright stage and the legacy browser fetch, with a real Chromium.

Skipped (visibly) when Playwright or its Chromium is not installed; nothing here downloads one.
"""

from __future__ import annotations

import asyncio
from ipaddress import IPv4Network

import psutil
import pytest

from navig.net import ssrf
from navig.net.ssrf import SsrfPolicy
from navig.tools import adaptive_read as ar

from .read_site.pages import Page, doc
from .read_site.server import ReadSite

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module", autouse=True)
def chromium():
    with playwright.sync_playwright() as p:
        try:
            p.chromium.launch(headless=True).close()
        except playwright.Error as exc:
            pytest.skip(f"Playwright's Chromium does not start: {str(exc).splitlines()[0]}")


@pytest.fixture
def pair(monkeypatch):
    """A readable site on 127.0.0.1 and a canary on 127.0.0.2, the only denied address."""
    monkeypatch.setattr(ssrf, "_BLOCKED_NETS", (IPv4Network("127.0.0.2/32"),))
    monkeypatch.setattr(ar, "_light_engine", lambda: None)
    with ReadSite("127.0.0.2") as canary:
        c = canary.url("")
        hops = {f"/hop/{k}": Page(f"/hop/{k}", "x", status=302, headers={"Location": f"{c}/{k}"})
                for k in ("nav", "img", "frame", "fetch")}
        script = (
            f"new WebSocket('{c.replace('http', 'ws')}/ws');fetch('/hop/fetch',{{mode:'no-cors'}});"
            f"fetch('{c}/direct',{{mode:'no-cors'}});navigator.sendBeacon('{c}/beacon');"
            "document.getElementById('root').innerHTML='<p>visible value 512</p>'"
        )
        shell = doc('<img src="/hop/img"><iframe src="/hop/frame"></iframe><div id="root"></div>'
                    f"<script>{script}</script>")
        with ReadSite(extra={**hops, "/shell": Page("/shell", "x", shell)}) as site:
            yield site, canary


def _read(url, **kw):
    return asyncio.run(ar.read_page(ar.ReadRequest(url, allow_browser=True, use_cache=False, **kw)))


def test_no_transport_reaches_a_denied_address(pair):
    site, canary = pair
    result = _read(site.url("/shell"), policy=SsrfPolicy())
    assert result.ok and result.engine == "playwright" and "512" in result.content
    assert canary.log == []


def test_the_canary_is_reachable_when_the_policy_allows_it(pair):
    """Without this control the test above could pass because the canary is broken."""
    site, canary = pair
    assert _read(site.url("/shell"), policy=SsrfPolicy(True)).ok
    assert {"/img", "/frame", "/fetch", "/direct"} <= set(canary.log)


def test_the_legacy_browser_fetch_does_not_follow_a_denied_redirect(pair):
    from navig.tools.browser_fetch import _browser_fetch

    site, canary = pair
    html, method, _shot = asyncio.run(_browser_fetch(site.url("/shell"), None, SsrfPolicy()))
    assert method == "playwright" and "512" in html
    try:
        asyncio.run(_browser_fetch(site.url("/hop/nav"), None, SsrfPolicy()))
    except RuntimeError:
        pass  # Chromium may report the refused hop as a failed navigation
    assert canary.log == []


def test_the_effective_url_and_screenshot_are_captured(pair):
    site, _ = pair
    result = _read(site.url("/j/client-redirect"), policy=SsrfPolicy(), want_screenshot=True)
    assert result.ok and result.final_url == site.url("/j/release") and result.http_status == 200
    assert result.screenshot[:2] == b"\xff\xd8"


def test_cancelling_leaves_no_browser_process(pair):
    site, _ = pair

    def mine() -> set[int]:
        return {p.pid for p in psutil.Process().children(recursive=True)}

    before = mine()

    async def go():
        task = asyncio.create_task(ar.read_page(ar.ReadRequest(
            site.url("/t/spinner"), allow_browser=True, policy=SsrfPolicy(), use_cache=False)))
        while len(mine() - before) < 3:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    for _ in range(60):
        if not mine() - before:
            break
        asyncio.run(asyncio.sleep(0.1))
    assert not mine() - before
