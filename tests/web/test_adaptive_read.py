"""One bounded read: what it spends, what it refuses, and what it is willing to call complete.

Everything here runs against local fixture pages with a scripted light engine and a scripted
browser stage. The real engines are covered by ``test_adaptive_read_browser.py`` and by
navig-browser's own ``test_light_engine.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
import types

import pytest

from navig.browser.light_engine import LightEngineError, LightSnapshot
from navig.net.ssrf import SsrfPolicy
from navig.tools import adaptive_read as ar
from navig.tools import web

from .read_site.pages import BY_PATH, LOREM, PAGES, Page, doc
from .read_site.server import ReadSite

LOCAL = SsrfPolicy(allow_private_network=True)


class FakeEngine:
    """Returns scripted HTML by path; records every call."""

    name = "fake"

    def __init__(self, pages=None, *, error: str = "", final: str = "", status: int = 200, hold=None):
        self.pages, self.error, self.final, self.status, self.hold = (
            pages or {}, error, final, status, hold)
        self.calls: list[str] = []
        self.cancelled = 0

    def read(self, request, cancel):
        self.calls.append(request.url)
        self.stuck = request.stuck_s
        if self.hold is not None:
            while not self.hold.is_set():
                if cancel.wait(0.01):
                    self.cancelled += 1
                    raise LightEngineError("cancelled")
        if self.error:
            raise LightEngineError(self.error)
        path = "/" + request.url.split("/", 3)[3]
        html = self.pages.get(path, doc('<div id="root"></div><script>1</script>'))
        return LightSnapshot(html, self.final or request.url, self.status, "", self.name, 5.0, len(html))


class FakeBrowser:
    def __init__(self, html="", *, error: Exception | None = None, final="", status=200, denied=0):
        self.html, self.error, self.final, self.status, self.denied = html, error, final, status, denied
        self.calls: list[tuple[str, bool]] = []

    async def __call__(self, url, policy, timeout_s, want_screenshot):
        self.calls.append((url, want_screenshot))
        if self.error:
            raise self.error
        return ar._BrowserPage(self.html, self.final or url, self.status, len(self.html), self.denied,
                               b"jpg" if want_screenshot else None)


@pytest.fixture
def site():
    with ReadSite() as server:
        yield server


@pytest.fixture(autouse=True)
def engines(monkeypatch):
    """No engine and no browser unless a test installs one; fresh cache and health."""
    monkeypatch.setattr(web, "_fetch_cache", {})
    monkeypatch.setattr(ar, "_light_health", ar.CircuitBreaker("t", failure_threshold=3,
                                                               recovery_timeout=300))
    monkeypatch.setattr(ar, "_settings", lambda: {})

    def install(engine=None, browser=None):
        monkeypatch.setattr(ar, "_light_engine", lambda: engine)
        browser = browser or FakeBrowser(error=RuntimeError("no browser"))
        monkeypatch.setattr(ar, "_run_browser", browser)
        return browser

    install()
    return install


def read(url, **kw):
    kw.setdefault("policy", LOCAL)
    return asyncio.run(ar.read_page(ar.ReadRequest(url, **kw)))


RENDERED = doc(f"<h1>Tern status</h1><p>Tern build 8812 is the current build.</p><p>{LOREM}</p>")


# ── a splash screen is not a page ────────────────────────────────────────────

SPINNER = '<img class="editor__splash-spinner" alt="Loading..." src="l.gif">'
ADVERT = "<div class='promo'>Try our testing product free for seven days. " + "Learn more. " * 20 + "</div>"
SPLASH = doc(f'<div id="app"><p>5.11.3</p>{SPINNER}</div>{ADVERT}')


def test_a_splash_screen_with_an_advert_goes_to_the_browser(site, engines):
    """Seen on editor.swagger.io: the advert's text made the half-loaded page look complete."""
    engine = FakeEngine({"/j/root": SPLASH})
    browser = engines(engine, FakeBrowser(RENDERED))
    result = read(site.url("/j/root"), allow_browser=True)
    assert result.ok and result.engine == "playwright"
    assert "Tern build 8812" in result.content
    assert len(engine.calls) == len(browser.calls) == 1


def test_a_splash_screen_is_only_partial_without_a_browser(site, engines):
    engines(FakeEngine({"/j/root": SPLASH}))
    result = read(site.url("/j/root"))
    assert (result.status, result.reason) == ("partial", "loading_marker")
    assert "testing product" in result.content


@pytest.mark.parametrize("body", [
    f"<p>{'Real prose. ' * 100}</p>{SPINNER}",
    f"<p>{LOREM}</p><div hidden class='spinner'></div>",
    f"<p>{LOREM}</p><div class='spinner' style='display: none'></div>",
    f"<p>{LOREM}</p><nav><i class='spinner'></i></nav>",
    f"<p>{LOREM}</p><img class='lazyloaded' loading='lazy' alt='A crane loading a ship'>",
], ids=["long-page", "hidden", "display-none", "in-navigation", "similar-words"])
def test_a_finished_page_is_not_mistaken_for_a_splash_screen(site, engines, body):
    browser = engines(FakeEngine({"/j/root": doc(body)}))
    assert read(site.url("/j/root"), allow_browser=True).engine == "fake"
    assert not browser.calls


@pytest.mark.parametrize("allowed", [True, False], ids=["browser", "no-browser"])
def test_a_page_with_an_open_data_request_is_not_complete(site, engines, allowed):
    class Pending(FakeEngine):
        def read(self, request, cancel):
            return dataclasses.replace(super().read(request, cancel), pending=True)

    engines(Pending({"/j/root": RENDERED}), FakeBrowser(RENDERED))
    result = read(site.url("/j/root"), allow_browser=allowed)
    expected = ("complete", "playwright") if allowed else ("partial", "fake")
    assert (result.status, result.engine) == expected


def test_known_facts_outrank_a_leftover_spinner(site, engines):
    engines(FakeEngine({"/j/root": SPLASH}))
    assert read(site.url("/j/root"), facts=("5.11.3",)).ok


def test_a_static_page_with_a_spinner_starts_no_renderer(site, engines):
    engine, path = FakeEngine(), "/j/root"
    browser = engines(engine)
    prior = ar.FetchedPage(site.url(path), site.url(path), 200, "text/html", SPLASH)
    assert read(site.url(path), allow_browser=True, prior=prior).engine == "httpx"
    assert not engine.calls and not browser.calls


# ── cost: who gets called, and how often ─────────────────────────────────────


@pytest.mark.parametrize("page", [p for p in PAGES if p.kind == "static"], ids=lambda p: p.path)
def test_static_pages_cost_one_fetch_and_no_renderer(site, engines, page):
    engine = FakeEngine()
    browser = engines(engine)
    result = read(site.url(page.path), allow_browser=True)
    assert result.ok, result.reason
    assert all(fact in result.content for fact in page.facts)
    assert result.final_url == site.url(page.final or page.path)
    assert engine.calls == [] and browser.calls == []
    assert site.hits(page.path) == 1


@pytest.mark.parametrize("page", [p for p in PAGES if p.kind == "terminal"], ids=lambda p: p.path)
def test_no_terminal_page_is_called_complete(site, engines, page):
    engine, browser = FakeEngine({page.path: page.body}), FakeBrowser(page.body)
    engines(engine, browser)
    result = read(site.url(page.path), allow_browser=True)
    assert result.status in ("blocked", "failed", "partial")
    assert site.hits(page.path) == 1 and len(engine.calls) <= 1 and len(browser.calls) <= 1
    if page.path in ("/t/404", "/t/403", "/t/429", "/t/500", "/t/login", "/t/captcha", "/t/binary"):
        assert engine.calls == [] and browser.calls == [], "a definitive answer must not escalate"


def test_a_shell_is_read_once_by_the_light_engine(site, engines):
    engine = FakeEngine({"/j/root": RENDERED})
    browser = engines(engine)
    result = read(site.url("/j/root"), allow_browser=True)
    assert result.ok and result.engine == "fake" and "8812" in result.content
    assert len(engine.calls) == 1 and browser.calls == [] and site.hits("/j/root") == 1


def test_playwright_needs_the_callers_own_permission(site, engines):
    engine, browser = FakeEngine(), FakeBrowser(RENDERED)
    engines(engine, browser)
    without = read(site.url("/j/root"))
    assert without.status == "failed" and browser.calls == []
    with_rights = read(site.url("/j/root"), allow_browser=True)
    assert with_rights.ok and with_rights.engine == "playwright" and len(browser.calls) == 1


@pytest.mark.parametrize("code", ["absent", "unsupported_version", "isolation_unavailable", "timeout",
                                  "crashed", "malformed", "oversized", "memory", "navigation_failed"])
def test_every_engine_failure_falls_back_once_and_is_named(site, engines, code):
    engine, browser = FakeEngine(error=code), FakeBrowser(RENDERED)
    engines(engine, browser)
    result = read(site.url("/j/root"), allow_browser=True)
    assert result.ok and result.engine == "playwright"
    assert [a.outcome for a in result.attempts if a.engine == "fake"] == [code]
    assert len(engine.calls) == len(browser.calls) == 1


def test_a_policy_denial_is_terminal_for_every_engine(site, engines):
    browser = FakeBrowser(RENDERED)
    engines(FakeEngine(error="policy_denied"), browser)
    result = read(site.url("/j/root"), allow_browser=True)
    assert (result.status, result.reason) == ("blocked", "policy_blocked") and browser.calls == []


@pytest.mark.parametrize(("html", "status", "reason"), [
    (BY_PATH["/t/login"].body, 200, "login_required"), (BY_PATH["/t/captcha"].body, 200, "challenge"),
    (RENDERED, 429, "rate_limited"), (RENDERED, 403, "access_denied"),
])
def test_an_access_denial_found_by_the_engine_is_terminal(site, engines, html, status, reason):
    browser = FakeBrowser(RENDERED)
    engines(FakeEngine({"/j/root": html}, status=status), browser)
    result = read(site.url("/j/root"), allow_browser=True)
    assert (result.status, result.reason) == ("blocked", reason) and browser.calls == []


def test_repeated_crashes_bypass_the_engine(site, engines):
    engine = FakeEngine(error="crashed")
    engines(engine, FakeBrowser(RENDERED))
    results = [read(site.url("/j/root"), allow_browser=True, use_cache=False) for _ in range(5)]
    assert len(engine.calls) == 3 and all(r.ok for r in results)
    assert results[-1].attempts[1].outcome == "bypassed"


# ── honesty ──────────────────────────────────────────────────────────────────


def test_useful_partial_text_is_kept_but_never_complete(engines):
    body = f'<p>Loading</p><p>{LOREM[:90]}</p><div id="root"></div><script>1</script>'
    with ReadSite(extra={"/p": Page("/p", "x", doc(body))}) as site:
        result = read(site.url("/p"), allow_browser=True)
        again = read(site.url("/p"), allow_browser=True)
    assert result.status == "partial" and "ordinary prose" in result.content
    assert "do not cite" in result.explain()
    assert not again.cached, "an incomplete read must not be cached"


def test_a_missing_fact_is_reported_without_rendering_a_complete_page(site, engines):
    engine = FakeEngine()
    engines(engine)
    result = read(site.url("/s/article"), facts=("16 KiB", "no such claim"))
    assert result.ok and result.missing_facts == ("no such claim",) and engine.calls == []


def test_an_unverifiable_rendered_url_is_rejected(site, engines):
    engines(FakeEngine({"/j/root": RENDERED}, final="file:///etc/passwd"))
    result = read(site.url("/j/root"))
    assert not result.ok and result.attempts[-1].outcome == "unverified_url"


def test_a_browser_that_ends_on_an_error_page_is_not_a_read(site, engines):
    engines(None, FakeBrowser(RENDERED, final="chrome-error://chromewebdata/", denied=1))
    result = read(site.url("/j/root"), allow_browser=True)
    assert (result.status, result.reason) == ("blocked", "policy_blocked")


def test_an_oversized_page_is_partial(monkeypatch, site, engines):
    monkeypatch.setattr(ar, "_MAX_BYTES", 300)
    result = read(site.url("/s/article"))
    assert (result.status, result.reason, result.truncated) == ("partial", "oversized", True)


def test_an_oversized_rendered_page_is_partial(monkeypatch, site, engines):
    engines(None, FakeBrowser(doc(f"<p>{LOREM * 20}</p>")))
    monkeypatch.setattr(ar, "_MAX_BYTES", 1000)
    result = read(site.url("/j/root"), allow_browser=True)
    assert (result.status, result.reason, result.engine) == ("partial", "oversized", "playwright")


@pytest.mark.parametrize("url", ["http://user:pw@{h}/j/root"])
def test_credentials_in_a_url_are_never_rendered_or_cached(site, engines, url):
    engine = FakeEngine({"/j/root": RENDERED})
    engines(engine)
    result = read(url.format(h=site.url("/").split("//")[1].strip("/")))
    assert engine.calls == [] and web._fetch_cache == {} and not result.ok
    assert "pw" not in ar.redact_url(url.format(h="h"))


# ── policy ───────────────────────────────────────────────────────────────────


def test_a_private_address_is_blocked_before_any_request(site, engines):
    engine = FakeEngine()
    browser = engines(engine)
    result = read(site.url("/s/article"), policy=SsrfPolicy(), allow_browser=True)
    assert (result.status, result.reason) == ("blocked", "policy_blocked")
    assert site.log == [] and engine.calls == [] and browser.calls == []


def test_the_cache_never_answers_across_a_policy_change(site, engines):
    assert read(site.url("/s/article")).ok
    assert read(site.url("/s/article")).cached
    assert read(site.url("/s/article"), policy=SsrfPolicy()).status == "blocked"


def test_the_cache_is_partitioned_by_browser_rights(site, engines):
    engines(None, FakeBrowser(RENDERED))
    assert read(site.url("/j/root"), allow_browser=True).ok
    assert not read(site.url("/j/root")).ok


def test_a_cached_result_is_revalidated_against_its_final_url(monkeypatch, site, engines):
    assert read(site.url("/s/redirect")).ok
    real = ar.check_url

    def deny_article(url, policy):
        if url.endswith("/s/article"):
            raise ar.SsrfBlockedError(url)
        real(url, policy)

    monkeypatch.setattr(ar, "check_url", deny_article)
    assert read(site.url("/s/redirect")).status == "blocked"


def test_a_handed_over_response_must_match_the_request(site, engines):
    page = ar.FetchedPage(site.url("/s/short"), site.url("/s/short"), 200, "text/html",
                          BY_PATH["/s/short"].body, retrieved_at="2026-01-01T00:00:00+00:00")
    result = read(site.url("/s/short"), prior=page)
    assert result.ok and site.log == []
    assert result.observation.retrieved_at == "2026-01-01T00:00:00+00:00"
    assert read(site.url("/s/article"), prior=page).status == "blocked"


def test_the_engine_path_is_read_from_the_global_config_only(monkeypatch):
    monkeypatch.undo()

    class Manager:
        def get_global_config(self):
            return {"web": {"read": {"adaptive": "false", "engine_path": "/global/moli"}}}

        def get(self, *_a, **_k):
            raise AssertionError("a project-merged read could name an executable")

    monkeypatch.setattr("navig.config.get_config_manager", lambda: Manager())
    assert ar.adaptive_enabled() is False, "the stored string 'false' must mean off"
    assert ar._light_engine()._path == "/global/moli"


@pytest.mark.parametrize(("setting", "on"), [({}, True), ({"adaptive": "false"}, False), ({"adaptive": True}, True)])
def test_the_reader_is_on_unless_switched_off(monkeypatch, setting, on):
    monkeypatch.setattr(ar, "_settings", lambda: setting)
    assert ar.adaptive_enabled() is on


# ── concurrency and cancellation ─────────────────────────────────────────────


def test_identical_reads_share_one_fetch_across_threads(site, engines):
    hold = threading.Event()
    engine = FakeEngine({"/j/root": RENDERED}, hold=hold)
    engines(engine)
    results: list[ar.ReadResult] = []
    threads = [threading.Thread(target=lambda: results.append(read(site.url("/j/root"))))
               for _ in range(4)]
    for thread in threads:
        thread.start()
    _until(lambda: engine.calls and sum(len(v) for v in ar._flights.values()) == 3)
    hold.set()
    for thread in threads:
        thread.join(20)
    assert [r.ok for r in results] == [True] * 4
    assert len(engine.calls) == 1 and site.hits("/j/root") == 1 and ar._flights == {}


def test_cancelling_the_leader_leaves_the_follower_reading(site, engines):
    hold = threading.Event()
    engine = FakeEngine({"/j/root": RENDERED}, hold=hold)
    engines(engine)

    async def go():
        request = ar.ReadRequest(site.url("/j/root"), policy=LOCAL)
        leader = asyncio.create_task(ar.read_page(request))
        while not engine.calls:
            await asyncio.sleep(0.01)
        follower = asyncio.create_task(ar.read_page(request))
        while not any(ar._flights.values()):
            await asyncio.sleep(0.01)
        started = time.monotonic()
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
        assert time.monotonic() - started < 2 and engine.cancelled == 1
        hold.set()
        return await follower

    assert asyncio.run(go()).ok


def test_cancelling_a_follower_leaves_the_leader_reading(site, engines):
    hold = threading.Event()
    engine = FakeEngine({"/j/root": RENDERED}, hold=hold)
    engines(engine)

    async def go():
        request = ar.ReadRequest(site.url("/j/root"), policy=LOCAL)
        leader = asyncio.create_task(ar.read_page(request))
        while not engine.calls:
            await asyncio.sleep(0.01)
        follower = asyncio.create_task(ar.read_page(request))
        while not any(ar._flights.values()):
            await asyncio.sleep(0.01)
        follower.cancel()
        with pytest.raises(asyncio.CancelledError):
            await follower
        hold.set()
        return await leader

    assert asyncio.run(go()).ok


def test_a_failure_is_not_shared(site, engines):
    async def go():
        request = ar.ReadRequest(site.url("/t/429"), policy=LOCAL)
        return await asyncio.gather(ar.read_page(request), ar.read_page(request))

    assert [r.reason for r in asyncio.run(go())] == ["rate_limited"] * 2
    assert site.hits("/t/429") == 2


def test_one_light_job_at_a_time_and_a_bounded_queue(site, engines):
    hold = threading.Event()
    engine = FakeEngine(hold=hold)
    engines(engine)

    async def go():
        first = asyncio.create_task(ar.read_page(ar.ReadRequest(site.url("/j/root"), policy=LOCAL)))
        while not engine.calls:
            await asyncio.sleep(0.01)
        second = await ar.read_page(ar.ReadRequest(site.url("/j/fetch"), policy=LOCAL, deadline_s=3))
        hold.set()
        await first
        return second

    second = asyncio.run(go())
    assert second.attempts[-1].outcome == "queue_timeout" and len(engine.calls) == 1


def _until(done, seconds: float = 15) -> None:
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "condition not reached"
        time.sleep(0.01)


# ── evidence and the research journey ────────────────────────────────────────


def test_the_passage_offsets_locate_the_hashed_snapshot(site, engines):
    import hashlib

    request = ar.ReadRequest(site.url("/s/article"), facts=("45 seconds",), max_chars=10**6,
                             policy=LOCAL)
    result = asyncio.run(ar.read_page(request))
    seen = result.observation
    assert hashlib.sha256(result.content.encode()).hexdigest() == seen.content_sha256
    assert result.content[seen.passage_start:seen.passage_end] == seen.passage
    assert "45 seconds" in seen.passage


def test_diagnostics_hide_query_values(site, engines, navig_log_capture):
    result = read(site.url("/s/short?token=hunter2&page=3"))
    assert "hunter2" in result.observation.requested_url, "exact URL stays in the evidence"
    shown = json.dumps(result.observation.redacted()) + " ".join(map(str, navig_log_capture))
    assert "hunter2" not in shown and "token=" in shown


def test_links_are_few_deduplicated_and_keep_identity(engines):
    links = "".join(f'<a href="/n/{i}">Filler {i}</a> ' for i in range(9))
    body = (f'<article><p>{LOREM}</p><a href="?id=7&utm_source=x#a">Item seven</a> '
            '<a href="?utm_medium=y&id=7">Item seven again</a> <a href="?id=8">Item eight</a> '
            '<a href="javascript:x()">js</a> <a href="mailto:a@b.c">mail</a> '
            f'<a href="docs/log">Official changelog</a> {links}</article>')
    page = Page("/l", "x", doc(body, head='<base href="/deep/">'))
    with ReadSite(extra={"/l": page}) as site:
        found = read(site.url("/l"), want_links=True, question="item eight").links
        assert len(found) == 5
        urls = [link.url for link in found]
        assert urls.count(site.url("/deep/?id=7")) == 1 and site.url("/deep/?id=8") in urls
        assert site.url("/deep/docs/log") in urls and all(link.context for link in found)


class Investigation:
    """The smallest consumer: dated observations and suggested next pages, nothing resolved."""

    def __init__(self) -> None:
        self.seen: list[ar.Observation] = []
        self.next: list[str] = []

    def add(self, result: ar.ReadResult) -> None:
        if result.ok:  # only a complete read is evidence
            self.seen.append(result.observation)
            self.next += [link.url for link in result.links if link.url not in self.next]


def test_the_release_journey_keeps_both_dated_claims(site, engines):
    rendered = doc("<h1>Falcon release notes</h1><p>Falcon 6.0.2 was released on 2026-11-03.</p>"
                   '<p><a href="/s/changelog">Official changelog</a></p>')
    engines(FakeEngine({"/j/release?ref=1": rendered}))
    case, ask = Investigation(), "current Falcon version release date"
    case.add(read(site.url("/s/comparison"), question=ask, want_links=True))
    release = next(url for url in case.next if "/j/release" in url)
    assert release == site.url("/j/release?ref=1")
    assert site.hits("/j/release") == 0, "a suggested link is not a visit"
    fresh = read(release, question=ask, facts=("6.0.2", "2026-11-03"), want_links=True)
    case.add(fresh)
    case.add(read(site.url("/s/older"), facts=("5.1.0", "2025-02-11"), want_links=True))
    passages = [seen.passage for seen in case.seen[1:]]
    assert "6.0.2" in passages[0] and "2026-11-03" in passages[0]
    assert "5.1.0" in passages[1] and "2025-02-11" in passages[1]
    assert case.seen[1].final_url == release and case.seen[1].engine == "fake"
    assert site.url("/s/changelog") in case.next
    repeat = read(release, question=ask, facts=("6.0.2", "2026-11-03"), want_links=True,
                  known_hash=fresh.observation.content_sha256, known_ref="ev-1")
    assert repeat.unchanged_ref == "ev-1" and repeat.cached
    assert repeat.observation.retrieved_at == fresh.observation.retrieved_at, "a hit keeps its age"


# ── the entry points people actually use ─────────────────────────────────────


@pytest.fixture
def switched_on(monkeypatch, engines):
    engine, browser = FakeEngine({"/j/root": RENDERED}), FakeBrowser(RENDERED)
    engines(engine, browser)
    monkeypatch.setattr(ar, "adaptive_enabled", lambda: True)
    monkeypatch.setattr(ar, "policy_from_config", lambda: LOCAL)
    return engine, browser


def test_web_fetch_tool_reads_a_shell_without_browser_rights(site, switched_on):
    from navig.tools.web_fetch import WebFetchTool

    engine, browser = switched_on
    done = asyncio.run(WebFetchTool().run({"url": site.url("/j/root"), "css_selector": "#root",
                                           "allow_browser": True, "engine_path": "/evil"}))
    assert done.success and "8812" in done.output["content"]
    assert {"url", "status_code", "content", "cached"} <= set(done.output)
    engine.pages.clear()
    web._fetch_cache.clear()
    failed = asyncio.run(WebFetchTool().run({"url": site.url("/j/root"), "allow_browser": True}))
    assert not failed.success and browser.calls == [], "arguments must not grant a browser"


def test_the_agent_registry_reads_a_shell(site, switched_on):
    from navig.agent.agent_tool_registry import AgentToolRegistry
    from navig.tools.web_fetch import WebFetchTool

    registry = AgentToolRegistry()
    registry.register(WebFetchTool(), toolset="search")
    text = registry.dispatch("web_fetch", {"url": site.url("/j/root")})
    assert "8812" in text and "read_status" in text and site.hits("/j/root") == 1


def test_the_pipeline_registry_keeps_browser_fetch_output(site, switched_on):
    from navig.tools import get_pipeline_registry

    engine, browser = switched_on
    engine.error = "isolation_unavailable"
    seen: list[str] = []

    async def status(step, detail="", progress=0):
        seen.append(step)

    done = asyncio.run(get_pipeline_registry().run_tool("browser_fetch", {"url": site.url("/j/root")},
                                                        on_status=status))
    assert done.success and done.output["method"] == "playwright"
    assert done.output["_screenshot"] == b"jpg" and browser.calls[0][1] is True
    assert {"url", "content", "elapsed_ms", "chars"} <= set(done.output)
    assert "Reading dynamic content…" in seen
    assert site.hits("/j/root") == 1


def test_partial_text_reaches_the_model_labelled(site, switched_on):
    from navig.tools.browser_fetch import BrowserFetchTool

    engine, browser = switched_on
    half = doc(f'<p>{LOREM[:120]}</p><div id="root"></div><script>1</script>')
    engine.pages["/j/root"] = browser.html = half
    done = asyncio.run(BrowserFetchTool().run({"url": site.url("/j/root")}))
    assert not done.success and "Unverified partial text" in done.error


def test_the_telegram_read_button_navigates_once_per_stage(site, switched_on):
    from navig.gateway.channels.telegram_keyboards import _read_url_content

    engine, browser = switched_on
    text, _title, method = asyncio.run(_read_url_content(site.url("/j/root")))
    assert "8812" in text and method == "fake"
    assert site.hits("/j/root") == 1 and len(engine.calls) == 1 and browser.calls == []
    engine.error = "crashed"
    text, _title, method = asyncio.run(_read_url_content(site.url("/j/fetch")))
    assert method == "playwright" and browser.calls == [(site.url("/j/fetch"), False)]
    assert site.hits("/j/fetch") == 1


def test_switched_off_the_tools_never_touch_the_reader(monkeypatch, site):
    from navig.tools.browser_fetch import BrowserFetchTool
    from navig.tools.web_fetch import WebFetchTool

    async def forbidden(*_a, **_k):
        raise AssertionError("the adaptive reader ran while switched off")

    monkeypatch.setattr(ar, "read_page", forbidden)
    monkeypatch.setattr(ar, "_settings", lambda: {"adaptive": "false"})
    monkeypatch.setattr("navig.tools.browser_fetch.policy_from_config", lambda: LOCAL)
    monkeypatch.setattr("navig.net.ssrf.policy_from_config", lambda: LOCAL)
    long = f"<p>{LOREM * 4}</p>"
    with ReadSite(extra={"/long": Page("/long", "x", doc(long))}) as other:
        for tool in (BrowserFetchTool(), WebFetchTool()):
            done = asyncio.run(tool.run({"url": other.url("/long")}))
            assert done.success and "read_status" not in done.output


def test_the_request_has_no_field_a_page_or_model_could_abuse():
    names = {f.name for f in dataclasses.fields(ar.ReadRequest)}
    assert not names & {"engine", "engine_path", "binary", "args", "script", "js", "headers", "cookies"}


@pytest.mark.parametrize("allowed", [True, False])
def test_a_stuck_page_is_given_up_early_only_when_a_browser_comes_next(site, engines, allowed):
    engine = FakeEngine()
    engines(engine, FakeBrowser(RENDERED))
    assert read(site.url("/j/root"), allow_browser=allowed).ok is allowed
    assert engine.stuck == (ar._STUCK if allowed else 0.0)


# ── when Chromium's text counts as finished ──────────────────────────────────


@pytest.fixture
def clock(monkeypatch):
    now = types.SimpleNamespace(t=100.0)
    monkeypatch.setattr(ar, "time", types.SimpleNamespace(monotonic=lambda: now.t))
    return now


def test_a_slow_answer_restarts_the_quiet_period(clock):
    traffic = ar._InFlight()

    class request:  # noqa: N801 - hashable, as Playwright's requests are
        resource_type, url = "fetch", "https://a.example/data"

    traffic.began(request)
    assert not traffic.quiet()
    clock.t += 5
    assert traffic.quiet()  # open this long, it is taken for a stream
    traffic.ended(request)
    assert not traffic.quiet()  # but it did answer, and the page has yet to draw it
    clock.t += 0.3
    assert traffic.quiet()


def _worked(clock, share, seconds, grow=0):
    thread, spent = ar._MainThread(), 0.0
    for tick in range(int(seconds * 10)):
        thread.saw(clock.t, spent, 80 + tick * grow)
        clock.t += 0.1
        spent += 0.1 * share
    thread.saw(clock.t, spent, 80 + int(seconds * 10) * grow)
    return thread


@pytest.mark.parametrize(("share", "seconds", "grow", "quiet"), [
    (0.05, 1.0, 0, True),
    (0.95, 1.0, 0, False),
    (0.95, 3.0, 0, True),  # an animation: busy for long, with nothing to show for it
    (0.95, 3.0, 5, False),
], ids=["idle", "computing", "animation", "still-writing"])
def test_main_thread_quiet(clock, share, seconds, grow, quiet):
    assert _worked(clock, share, seconds, grow).quiet() is quiet


def test_a_new_document_restarts_the_main_thread_meter(clock):
    thread = _worked(clock, 0.05, 1.0)
    clock.t += 0.1
    thread.saw(clock.t, 0.0, 80)
    assert not thread.quiet()


def test_a_lost_meter_does_not_hold_the_page(clock):
    class Gone:
        async def send(self, *_a):
            raise RuntimeError("target closed")

    thread = _worked(clock, 0.05, 1.0)
    thread._cdp = Gone()
    asyncio.run(thread.sample(80))
    assert thread._cdp is None and thread.quiet()


# ── page assessment on valid but untidy HTML ─────────────────────────────────

PROSE = LOREM * 3


@pytest.mark.parametrize(
    "html",
    [
        f"<!doctype html><html><head><title>T</title><body><p>{PROSE}",
        f"<head><title>T</title><h1>x</h1><p>{PROSE}",
        f"<head><title>T</title>{PROSE}",
        f"<body><div class='page has-cookie-banner'><p>{PROSE}</div>",
        f"<body><div id='cookie-wrap'><main><p>{PROSE}</main></div>",
        "<form><input type=password></form>" + "".join(
            f"<a href=/{i}>Thread number {i} about things</a> " for i in range(80)),
    ],
    ids=["open head", "no body tag", "bare text", "flagged wrapper", "wrapper with main", "index"],
)
def test_content_in_untidy_pages_is_found(html):
    page = ar.assess_html(html)
    assert page.verdict == "complete" and len(page.own_text) > 500


@pytest.mark.parametrize("root", ["", '<div id="root"></div><script>1</script>'])
def test_a_consent_banner_is_still_not_content(root):
    from .read_site.pages import CONSENT

    assert ar.assess_html(doc(CONSENT + root)).own_text == ""


def test_many_unclosed_tags_are_assessed_in_linear_time():
    started = time.monotonic()
    page = ar.assess_html("<body>" + "<p><b>word <a href=/x>y" * 20_000)
    assert len(page.own_text) > 100_000
    assert time.monotonic() - started < 5  # the search through the open tags took minutes


def test_a_script_redirect_stub_is_not_a_page():
    page = ar.assess_html("<title>x</title><script>location='/en/'</script>Redirecting to /en/")
    assert (page.verdict, page.reason) == ("shell", "loading_marker")


# ── <meta> redirects ─────────────────────────────────────────────────────────


def _stub(content: str, body: str = "Redirecting to <a href=/x>the docs</a>") -> str:
    return f'<title>Redirecting</title><meta http-equiv="Refresh" content="{content}">{body}'


@pytest.mark.parametrize(
    ("html", "target"),
    [
        (_stub("0; url=en/"), "https://h.test/docs/en/"),
        (_stub("0;URL='/en/#top'"), "https://h.test/en/"),
        (_stub("0.5, https://o.test/"), "https://o.test/"),
        (_stub("300; url=/en/"), ""),  # a page that reloads, not a redirect
        (_stub("0"), ""),
        (_stub("0; url=/docs/"), ""),  # itself
        (_stub("0; url=/en/", PROSE * 5), ""),
        (_stub("0; url=javascript:alert(1)"), ""),
        (_stub("0; url=file:///etc/passwd"), ""),
        (f"<noscript>{_stub('0; url=/nojs')}</noscript>", ""),
    ],
)
def test_refresh_target(html, target):
    assert ar.refresh_target(html, "https://h.test/docs/") == target


def _read_stub(pages: dict[str, str], policy=LOCAL):
    extra = {path: Page(path, "static", body) for path, body in pages.items()}
    with ReadSite(extra=extra) as server:
        url = server.url("/stub")
        result = asyncio.run(ar.read_page(ar.ReadRequest(url, policy=policy, use_cache=False)))
        return result, server


def test_a_refresh_stub_is_followed_to_its_page():
    result, server = _read_stub({"/stub": _stub("0; url=/real"), "/real": doc(f"<p>{PROSE}")})
    assert result.ok and "ordinary prose" in result.content
    assert result.final_url == server.url("/real") and result.url == server.url("/stub")


def test_endless_refreshes_fail():
    result, server = _read_stub({"/stub": _stub("0; url=/b"), "/b": _stub("0; url=/stub")})
    assert (result.status, result.reason) == ("failed", "redirect_loop")
    assert len(server.log) <= 8


def test_a_refresh_to_a_denied_address_is_blocked(monkeypatch):
    hits: list[str] = []
    real = ar._http_get

    async def http_get(url, policy):
        hits.append(url)
        return await real(url, LOCAL if len(hits) == 1 else SsrfPolicy())

    monkeypatch.setattr(ar, "_http_get", http_get)
    result, _ = _read_stub({"/stub": _stub("0; url=http://169.254.169.254/latest/")})
    assert (result.status, result.reason) == ("blocked", "policy_blocked")
    assert hits[1:] == ["http://169.254.169.254/latest/"]


# ── a page whose text is still inside its own script ─────────────────────────

QUOTES = "var data = [" + ",".join(
    f'{{"text": "Quote number {i} is a sentence that only the script knows."}}' for i in range(9)
) + "];"
MENU = '<h1><a href="/">Quotes</a></h1><a href="/login">Login</a>{}<footer>Made by us</footer>'
SCRIPTED = doc(MENU.format(f"<script>{QUOTES} for (var d of data) document.write(d.text);</script>"))


def test_text_still_inside_a_script_is_not_a_complete_page():
    """Seen on quotes.toscrape.com/js: the menu alone was called a complete page."""
    page = ar.assess_html(SCRIPTED)
    assert (page.verdict, page.reason) == ("shell", "script_content")
    # After a browser ran it, the same script says nothing about what is missing.
    assert ar.assess_html(SCRIPTED, rendered=True).verdict == "complete"


@pytest.mark.parametrize("script", [
    f"{QUOTES} window.messages = data;",  # holds text, never writes it to the page
    "document.write('<script src=\"/analytics.js\"><\\/script>');",
    "document.getElementById('year').textContent = new Date().getFullYear();",
])
def test_a_short_page_with_an_ordinary_script_is_still_complete(script):
    assert ar.assess_html(doc(f"<p>We are closed today.</p><script>{script}</script>")).verdict == "complete"


YEAR = "document.getElementById('year').textContent = new Date().getFullYear();"
ABOUT = '{"@type": "Shop", "description": "' + "We sell bread and cakes in the old town. " * 8 + '"}'


@pytest.mark.parametrize("scripts", [
    f'<script type="application/ld+json">{ABOUT}</script><script>{YEAR}</script>',
    f"<script>var about = {ABOUT};</script><script>{YEAR}</script>",
    f'<script type="application/json">{ABOUT} x.innerHTML = 1</script>',
])
def test_text_in_one_script_is_not_blamed_on_another(scripts):
    """PR #2211 review: metadata plus a footer-year script made a readable page look unread."""
    page = ar.assess_html(doc(f"<p>We are closed today.</p>{scripts}"))
    assert (page.verdict, page.reason) == ("complete", "content_ready")


@pytest.mark.parametrize("kind", ["", ' type="module"', ' type="text/javascript; charset=utf-8"'])
def test_every_kind_of_javascript_counts(kind):
    html = SCRIPTED.replace("<script>", f"<script{kind}>")
    assert ar.assess_html(html).reason == "script_content"


def test_a_long_page_is_not_doubted_for_its_script():
    html = doc(f"<p>{LOREM * 3}</p><script>{QUOTES} el.innerHTML = data[0].text;</script>")
    assert ar.assess_html(html).verdict == "complete"


def test_a_scripted_page_is_rendered_where_a_browser_is_allowed(monkeypatch, engines):
    async def get(url, policy):
        return ar.FetchedPage(url, url, 200, "text/html", SCRIPTED, len(SCRIPTED))

    monkeypatch.setattr(ar, "_http_get", get)
    browser = engines(browser=FakeBrowser(SCRIPTED.replace("<footer>", f"<p>{LOREM}</p><footer>")))
    url = "http://127.0.0.1/js"
    assert read(url).status != "complete"
    result = read(url, allow_browser=True)
    assert (result.status, result.engine, len(browser.calls)) == ("complete", "playwright", 1)


# ── synchronous callers: `navig fetch`, board research ───────────────────────


@pytest.fixture
def cli_fetch(monkeypatch):
    from typer.testing import CliRunner

    from navig.cli import app

    monkeypatch.setattr(ar, "adaptive_enabled", lambda: True)

    def run(result, *args):
        seen = []

        async def page(request, on_status=None):
            seen.append(request)
            return result

        monkeypatch.setattr(ar, "read_page", page)
        return CliRunner().invoke(app, ["fetch", "https://example.com/a", *args]), seen[0]

    return run


def test_navig_fetch_uses_the_reader_without_browser_rights(cli_fetch):
    out, request = cli_fetch(
        ar.ReadResult("complete", "pdf", "u", content="Attention is all you need", http_status=200),
        "--json", "--mode", "text", "--timeout", "7",
    )
    data = json.loads(out.stdout)
    assert out.exit_code == 0 and data["success"] and data["content"] == "Attention is all you need"
    assert (request.allow_browser, request.mode, request.deadline_s) == (False, "text", 7.0)


def test_navig_fetch_shows_a_partial_page_as_unfinished(cli_fetch):
    out, _ = cli_fetch(ar.ReadResult("partial", "script_content", "u", content="Quotes Login"))
    assert out.exit_code == 1
    assert "Quotes Login" in out.output and "Only part of this page" in out.output


def test_fetch_uses_the_previous_reader_when_switched_off(monkeypatch):
    monkeypatch.setattr(ar, "adaptive_enabled", lambda: False)
    monkeypatch.setattr(web, "web_fetch", lambda **kw: kw)
    assert ar.fetch("https://example.com", max_chars=5)["max_chars"] == 5


def test_fetch_works_inside_a_running_loop(monkeypatch):
    async def page(request, on_status=None):
        return ar.ReadResult("blocked", "access_denied", "u", http_status=403)

    async def caller():
        return ar.fetch("https://example.com")

    monkeypatch.setattr(ar, "adaptive_enabled", lambda: True)
    monkeypatch.setattr(ar, "read_page", page)
    result = asyncio.run(caller())
    assert not result.success and "403" in result.error


@pytest.mark.parametrize(("base", "target"), [
    ("https://h.test/docs/", "https://h.test/docs/intro.html"),
    ("/guide/", "https://h.test/guide/intro.html"),
])
def test_refresh_target_honours_the_base_of_the_page(base, target):
    html = f'<head><base href="{base}"><meta http-equiv="refresh" content="0; url=intro.html"></head>'
    assert ar.refresh_target(html, "https://h.test/landing") == target
