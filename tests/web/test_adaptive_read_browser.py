"""The Playwright stage and the legacy browser fetch, with a real Chromium.

Skipped (visibly) when Playwright or its Chromium is not installed; nothing here downloads one.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from dataclasses import replace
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
    monkeypatch.setattr(ar, "_BROWSER_TIMEOUT", 60.0)  # what is reached is tested here, not speed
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
    return asyncio.run(ar.read_page(
        ar.ReadRequest(url, allow_browser=True, use_cache=False, deadline_s=90.0, **kw)))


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


def _agent_session(monkeypatch, policy, *urls, attach=None):
    """Drive the agent's own long-lived browser; return the first page's html and the proxy url."""
    from navig.agent.tools import browser_session as bs

    monkeypatch.setattr(ssrf, "policy_from_config", lambda: policy)
    if attach:
        monkeypatch.setitem(bs._DESKTOP_ENDPOINTS, "egress-test", attach)

    async def go():
        session = await bs.get_or_open("egress-test")
        page = session.controller.page
        await page.goto(urls[0], wait_until="load")
        await asyncio.sleep(1)  # let the page's own requests go out
        html = await page.content()
        for url in urls[1:]:
            with contextlib.suppress(Exception):  # a refused hop may fail the navigation
                await page.goto(url, wait_until="load")
        return html, session.egress and session.egress.url

    try:
        return bs.run_on_browser_loop(go())
    finally:
        bs.close_session("egress-test")


def test_the_agent_browser_does_not_reach_a_denied_address(pair, monkeypatch):
    site, canary = pair
    html, proxy = _agent_session(
        monkeypatch, SsrfPolicy(), site.url("/shell"), site.url("/hop/nav"))
    assert "512" in html and canary.log == []
    port = int(proxy.rsplit(":", 1)[1])
    deadline = time.monotonic() + 60  # a slow browser may outlast close_session's own wait
    with pytest.raises(OSError):  # the proxy closed with the session
        while time.monotonic() < deadline:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            time.sleep(0.2)


def test_the_agent_browser_uses_no_proxy_when_private_addresses_are_allowed(pair, monkeypatch):
    site, canary = pair
    html, proxy = _agent_session(monkeypatch, SsrfPolicy(True), site.url("/shell"))
    assert "512" in html and proxy is None
    assert {"/img", "/frame", "/fetch", "/direct"} <= set(canary.log)


@pytest.fixture
def running_browser():
    """A browser the agent did not launch, as the NAVIG OS pane is in a dev build."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(
            args=[f"--remote-debugging-port={port}", "--site-per-process", "--disable-popup-blocking"])
        yield f"http://127.0.0.1:{port}"
        assert browser.is_connected(), "closing the agent's session must not close the browser"
        browser.close()


@pytest.mark.parametrize("private", [False, True])
def test_an_attached_browser_checks_every_redirect_hop(pair, monkeypatch, running_browser, private):
    site, canary = pair
    port = site.url("").rsplit(":", 1)[1]
    far = f"http://localhost:{port}/far"  # another site, so another process
    site.extra["/far"] = Page("/far", "x", doc('<img src="/hop/nav">'))
    site.extra["/opener"] = Page("/opener", "x", doc(
        f'<iframe src="{far}"></iframe><script>window.open("{far}")</script>'))
    html, proxy = _agent_session(
        monkeypatch, SsrfPolicy(private), site.url("/shell"), site.url("/opener"),
        site.url("/hop/nav"), attach=running_browser)
    assert "512" in html and proxy is None
    if private:  # the control: the same pages do reach the canary when nothing is refused
        assert {"/img", "/frame", "/fetch", "/nav"} <= set(canary.log)
    else:
        assert canary.log == []


def test_a_popup_still_loading_when_the_session_closes_reaches_nothing_denied(
    pair, monkeypatch, running_browser
):
    """The guard ends with the connection, and the browser does not."""
    site, canary = pair
    site.extra["/hop/nav"] = replace(site.extra["/hop/nav"], delay=3.0)  # answers after the close
    site.extra["/popup"] = Page("/popup", "x", doc('<img src="/hop/nav">'))
    site.extra["/opener"] = Page("/opener", "x", doc('<script>window.open("/popup")</script>'))
    _agent_session(monkeypatch, SsrfPolicy(), site.url("/opener"), attach=running_browser)
    assert "/hop/nav" in site.log  # the popup did ask, so there was a redirect to follow
    time.sleep(4)
    assert canary.log == []


def test_closing_the_session_leaves_the_operators_own_tab_loading(
    pair, monkeypatch, running_browser
):
    site, _ = pair
    site.extra["/slow"] = Page("/slow", "x", "slow", delay=8.0)  # answers after the close
    site.extra["/next"] = Page("/next", "x", "next")
    site.extra["/mine"] = Page("/mine", "x", doc(
        '<script>fetch("/slow").then(() => fetch("/next"))</script>'))

    from navig.agent.tools.browser_session import run_on_browser_loop

    async def open_tabs():
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(running_browser)
            context = browser.contexts[0]
            # Chromium lists tabs in no fixed order: the agent takes either, the other must finish.
            for _ in range(2):
                await (await context.new_page()).goto(site.url("/mine"), wait_until="commit")

    run_on_browser_loop(open_tabs())
    _agent_session(monkeypatch, SsrfPolicy(), site.url("/shell"), attach=running_browser)
    deadline = time.monotonic() + 30
    while "/next" not in site.log and time.monotonic() < deadline:
        time.sleep(0.2)
    assert "/next" in site.log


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


# ── text that pauses is not text that has finished ───────────────────────────

_BANNER = "<p>Welcome to the Ruff console, the place to manage every Ruff project you own.</p>"


def _console(script: str) -> str:
    draw = "document.getElementById('root').innerHTML="
    return doc(f"<div id='root'></div><script>{draw}\"{_BANNER}\";{script}</script>")


def test_chromium_waits_for_data_that_is_still_loading():
    """The banner holds still for far longer than the settle check before the data arrives."""
    script = ("fetch('/slow').then(r=>r.text()).then(t=>{"
              "document.getElementById('root').innerHTML+='<p>'+t+'</p>'});")
    extra = {
        "/console": Page("/console", "x", _console(script)),
        "/slow": Page("/slow", "x", "Ruff quota is 81 GiB.", ctype="text/plain", delay=1.2),
    }
    with ReadSite(extra=extra) as site:
        result = _read(site.url("/console"), policy=SsrfPolicy(True))
    assert result.ok and "81 GiB" in result.content


@pytest.mark.parametrize(("limit", "expected"), [(40.0, "complete"), (1.0, "partial")])
def test_a_page_still_receiving_data_at_the_limit_is_partial(monkeypatch, limit, expected):
    """Six requests in a row, 0.7 s each: past the usual limit, and unfinished at a short one."""
    monkeypatch.setattr(ar, "_SETTLE", 0.5)
    monkeypatch.setattr(ar, "_SETTLE_BUSY", limit)
    monkeypatch.setattr(ar, "_BROWSER_TIMEOUT", 60.0)  # a busy machine is not a page past its limit
    script = ("(async()=>{for(let i=1;i<7;i++){const t=await(await fetch('/part/'+i)).text();"
              "document.getElementById('root').innerHTML+='<p>'+t+'</p>'}})();")
    extra = {f"/part/{i}": Page(f"/part/{i}", "x", f"Ruff part {i}.", delay=0.7) for i in range(1, 7)}
    extra["/console"] = Page("/console", "x", _console(script))
    with ReadSite(extra=extra) as site:
        result = _read(site.url("/console"), policy=SsrfPolicy(True))
    assert result.status == expected and "Ruff console" in result.content
    assert ("Ruff part 6" in result.content) is (expected == "complete")


@pytest.mark.parametrize("script", [
    "fetch('/hang');",
    "setInterval(function(){fetch('/beacon?'+Date.now())},100);",
], ids=["long-poll", "beacon"])
def test_an_endless_request_does_not_hold_the_page_to_the_settle_limit(monkeypatch, script):
    """The settle limit is out of reach here, so only ignoring the request ends the wait in time."""
    monkeypatch.setattr(ar, "_SETTLE", 50.0)
    monkeypatch.setattr(ar, "_SETTLE_BUSY", 50.0)
    extra = {
        "/console": Page("/console", "x", _console(script)),
        "/hang": Page("/hang", "x", "late", delay=60.0),
        "/beacon": Page("/beacon", "x", "ok"),
    }
    with ReadSite(extra=extra) as site:
        started = time.monotonic()
        page = asyncio.run(ar._run_browser(site.url("/console"), SsrfPolicy(True), 55.0, False))
    assert "Ruff console" in page.html
    assert time.monotonic() - started < 40


def test_a_slow_answer_is_drawn_before_the_page_is_read():
    """The page is frozen while its data arrives, and draws the data a moment after that."""
    script = ("fetch('/late').then(r=>r.text()).then(t=>setTimeout(()=>{"
              "document.getElementById('root').innerHTML+='<p>'+t+'</p>'},150));"
              "setTimeout(()=>{const z=Date.now();while(Date.now()-z<2300);},50);")
    extra = {
        "/console": Page("/console", "x", _console(script)),
        "/late": Page("/late", "x", "Ruff quota is 83 GiB.", ctype="text/plain", delay=0.3),
    }
    with ReadSite(extra=extra) as site:
        result = _read(site.url("/console"), policy=SsrfPolicy(True))
    assert result.ok and "83 GiB" in result.content


# Work in 60 ms pieces: the page still answers questions, but its main thread is never idle.
_WORK = ("const z=performance.now();(function work(){const s=performance.now();"
         "while(performance.now()-s<60);if(performance.now()-z<%s)setTimeout(work,0);"
         "else document.getElementById('root').innerHTML+='<p>Ruff quota is 84 GiB.</p>'})();")


def test_chromium_waits_for_text_the_page_is_still_computing():
    """No request is open: only the busy main thread shows that the page is not finished."""
    extra = {"/console": Page("/console", "x", _console(_WORK % 1400))}
    with ReadSite(extra=extra) as site:
        result = _read(site.url("/console"), policy=SsrfPolicy(True))
    assert result.ok and "84 GiB" in result.content


def test_a_page_that_is_always_busy_is_still_read(monkeypatch):
    """An endless animation does not hold the page to the limit, nor make its text partial."""
    monkeypatch.setattr(ar, "_SETTLE", 50.0)
    monkeypatch.setattr(ar, "_SETTLE_BUSY", 50.0)
    extra = {"/console": Page("/console", "x", _console(_WORK % "Infinity"))}
    with ReadSite(extra=extra) as site:
        started = time.monotonic()
        page = asyncio.run(ar._run_browser(site.url("/console"), SsrfPolicy(True), 55.0, False))
    assert "Ruff console" in page.html and not page.pending
    assert time.monotonic() - started < 40
