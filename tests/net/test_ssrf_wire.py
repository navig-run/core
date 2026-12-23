"""
tests/net/test_ssrf_wire.py
───────────────────────────
The SSRF guard wired into config (`policy_from_config`) and the `browser_fetch`
agent tool — the first production call sites (previously the guard protected
nothing).

No network I/O: literal IPs (169.254.x, 127.0.0.1) resolve without DNS, and
`get_config_manager` is monkeypatched.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from navig.net.ssrf import SsrfBlockedError, check_url, policy_from_config


class _FakeCM:
    def __init__(self, cfg: dict) -> None:
        self._cfg = cfg

    def get_global_config(self) -> dict:
        return self._cfg


def _patch_config(monkeypatch, cfg: dict) -> None:
    monkeypatch.setattr("navig.config.get_config_manager", lambda: _FakeCM(cfg))


# ── policy_from_config ──────────────────────────────────────────────────────


def test_policy_default_blocks_private(monkeypatch):
    _patch_config(monkeypatch, {})
    policy = policy_from_config()
    assert policy.allow_private_network is False
    with pytest.raises(SsrfBlockedError):
        check_url("http://127.0.0.1:8765/", policy)


def test_policy_string_false_stays_secure(monkeypatch):
    # The bool("false") footgun: a stored "false" must NOT enable private —
    # otherwise being explicit about staying secure would *loosen* the guard.
    _patch_config(monkeypatch, {"net": {"ssrf": {"allow_private_network": "false"}}})
    assert policy_from_config().allow_private_network is False


def test_policy_reads_nat64_prefixes(monkeypatch):
    _patch_config(monkeypatch, {"net": {"ssrf": {"nat64_prefixes": ["2001:db8:64::/96", " "]}}})
    policy = policy_from_config()
    assert policy.nat64_prefixes == ("2001:db8:64::/96",)
    with patch("navig.net.ssrf.resolve_host", return_value=["2001:db8:64::a9fe:a9fe"]):
        with pytest.raises(SsrfBlockedError):
            check_url("http://rebind.example/", policy)


def test_policy_enable_private_and_allowlist(monkeypatch):
    _patch_config(
        monkeypatch,
        {"net": {"ssrf": {
            "allow_private_network": "true",
            "allowed_domains": ["internal.example", " ", "svc.local"],
        }}},
    )
    policy = policy_from_config()
    assert policy.allow_private_network is True
    assert policy.allowed_domains == ("internal.example", "svc.local")  # blanks dropped
    check_url("http://127.0.0.1:8765/", policy)  # allow_private → no raise


def test_policy_broken_config_is_secure(monkeypatch):
    def boom():
        raise RuntimeError("config unavailable")

    monkeypatch.setattr("navig.config.get_config_manager", boom)
    assert policy_from_config().allow_private_network is False


# ── browser_fetch gate (the agent's arbitrary-URL fetcher) ──────────────────


async def test_browser_fetch_blocks_cloud_metadata(monkeypatch):
    _patch_config(monkeypatch, {})
    from navig.tools.browser_fetch import BrowserFetchTool

    result = await BrowserFetchTool().run({"url": "http://169.254.169.254/latest/meta-data/"})
    assert result.success is False
    assert "SSRF guard" in (result.error or "")


async def test_browser_fetch_blocks_localhost_daemon(monkeypatch):
    _patch_config(monkeypatch, {})
    from navig.tools.browser_fetch import BrowserFetchTool

    # bare host (no scheme) → tool prepends https:// → still resolves to loopback
    result = await BrowserFetchTool().run({"url": "127.0.0.1:8765/api/deck/exec"})
    assert result.success is False
    assert "private/internal" in (result.error or "")


async def test_browser_fetch_rejects_empty_url(monkeypatch):
    _patch_config(monkeypatch, {})
    from navig.tools.browser_fetch import BrowserFetchTool

    result = await BrowserFetchTool().run({"url": "   "})
    assert result.success is False
    assert "url arg required" in (result.error or "")


def _unresolvable(hostname):
    import socket

    raise socket.gaierror(11001, "getaddrinfo failed")


async def test_browser_fetch_dns_failure_is_a_tool_failure(monkeypatch):
    # An unresolvable host must honour BaseTool.run's contract (review F0365): a failed
    # ToolResult, not a socket.gaierror escaping to the caller.
    _patch_config(monkeypatch, {})
    monkeypatch.setattr("navig.net.ssrf.resolve_host", _unresolvable)
    from navig.tools.browser_fetch import BrowserFetchTool

    result = await BrowserFetchTool().run({"url": "https://no-such-host.invalid/"})
    assert result.success is False
    assert "cannot resolve host" in (result.error or "")


# ── stage-2 Playwright route guard ──────────────────────────────────────────
# The entry check and stage-1 safe_fetch only cover the httpx path. Stage 2
# navigates from scratch, following redirects / meta-refresh / JS location= and
# loading subresources — none of which passed that check. These cover that hop.
# Literal IPs only: they resolve without DNS, so there is still no network I/O.


class _FakeRoute:
    """Stands in for a Playwright Route (handler takes `route`, reads route.request)."""

    def __init__(self, url: str) -> None:
        self.request = type("_Req", (), {"url": url})()
        self.action: str | None = None

    async def continue_(self) -> None:
        self.action = "continue"

    async def abort(self) -> None:
        self.action = "abort"


class _FakePage:
    def __init__(self) -> None:
        self.handler = None
        self.pattern = None

    async def route(self, pattern, handler) -> None:
        self.pattern = pattern
        self.handler = handler


async def _guarded_page(policy):
    from navig.tools.browser_fetch import _install_ssrf_route_guard

    page = _FakePage()
    await _install_ssrf_route_guard(page, policy)
    assert page.handler is not None, "guard did not register a route handler"
    return page


async def _verdict(page, url: str) -> str:
    route = _FakeRoute(url)
    await page.handler(route)
    return route.action


async def test_route_guard_aborts_cloud_metadata(monkeypatch):
    """A page that redirects/fetches to the cloud metadata endpoint is cut off — this
    is the exfiltration path stage 1 could not see."""
    _patch_config(monkeypatch, {})
    page = await _guarded_page(policy_from_config())
    assert await _verdict(page, "http://169.254.169.254/latest/meta-data/") == "abort"


async def test_route_guard_aborts_loopback_daemon(monkeypatch):
    _patch_config(monkeypatch, {})
    page = await _guarded_page(policy_from_config())
    assert await _verdict(page, "http://127.0.0.1:8765/api/deck/exec") == "abort"


async def test_route_guard_allows_public_host(monkeypatch):
    """The guard must not break ordinary pages — public addresses pass through."""
    _patch_config(monkeypatch, {})
    page = await _guarded_page(policy_from_config())
    assert await _verdict(page, "http://93.184.216.34/index.html") == "continue"


async def test_route_guard_passes_through_non_http_schemes(monkeypatch):
    """data:/blob:/about: never leave the process — blocking them would break
    rendering for no security gain."""
    _patch_config(monkeypatch, {})
    page = await _guarded_page(policy_from_config())
    assert await _verdict(page, "data:image/png;base64,iVBORw0KGgo=") == "continue"
    assert await _verdict(page, "about:blank") == "continue"


async def test_route_guard_caches_verdict_per_host(monkeypatch):
    """A page hits the same host dozens of times; DNS resolution is blocking, so the
    verdict is resolved once per host, not per request."""
    _patch_config(monkeypatch, {})
    # The route-guard now lives in navig.browser.ssrf_guard (shared with the agent
    # browser tool); it looks up check_url as a module global there.
    import navig.browser.ssrf_guard as sg

    calls = {"n": 0}
    real = sg.check_url

    def _counting(url, policy=None):
        calls["n"] += 1
        return real(url, policy)

    monkeypatch.setattr(sg, "check_url", _counting)

    page = await _guarded_page(policy_from_config())
    for path in ("/a", "/b", "/c"):
        assert await _verdict(page, f"http://93.184.216.34{path}") == "continue"
    assert calls["n"] == 1  # one check per host, not per request


async def test_route_guard_blocked_host_stays_blocked_when_cached(monkeypatch):
    """The cache must not become a bypass: a blocked host stays blocked on repeats."""
    _patch_config(monkeypatch, {})
    page = await _guarded_page(policy_from_config())
    for path in ("/a", "/b"):
        assert await _verdict(page, f"http://169.254.169.254{path}") == "abort"


async def test_route_guard_honors_allow_private_network(monkeypatch):
    """Opting into private fetches must relax the browser guard too — otherwise the
    documented escape hatch would silently only half-work."""
    _patch_config(monkeypatch, {"net": {"ssrf": {"allow_private_network": "true"}}})
    page = await _guarded_page(policy_from_config())
    assert await _verdict(page, "http://127.0.0.1:8765/api/deck/exec") == "continue"


async def test_browser_fetch_installs_guard_before_navigating(monkeypatch):
    """The guard is worthless if armed after the first navigation — assert ordering,
    and that the browser is always torn down."""
    _patch_config(monkeypatch, {})
    import navig.tools.browser_fetch as bf

    calls: list[str] = []

    class _Context:
        async def route(self, pattern, handler):
            calls.append("route")

    class _Page:
        async def goto(self, url, **kw):
            calls.append("goto")

        async def content(self):
            return "<html>rendered</html>"

        async def screenshot(self, **kw):
            raise RuntimeError("no screenshot in tests")

    class _Controller:
        def __init__(self, config=None):
            # The guards go on the context, so popups and new tabs are covered too.
            self._context = _Context()
            self._page = _Page()

        async def start(self):
            calls.append("start")

        async def stop(self):
            calls.append("stop")

    monkeypatch.setattr("navig.browser.controller.BrowserController", _Controller)
    monkeypatch.setattr("navig.browser.controller.BrowserConfig", lambda **kw: None)

    html, method, shot = await bf._browser_fetch(
        "https://example.test/", None, policy_from_config()
    )

    assert html == "<html>rendered</html>"
    assert method == "playwright"
    assert shot is None  # screenshot failure is non-fatal
    assert calls.index("route") < calls.index("goto")  # armed BEFORE navigation
    assert calls[-1] == "stop"  # browser always torn down


# ── ics_calendar: moved with the code to plugins/navig-calendar/tests/test_ics_ssrf.py ──


# ── web_fetch (shared sync fetcher: agent web tool, MCP tool, board items) ──


def test_web_fetch_blocked_by_ssrf(monkeypatch):
    _patch_config(monkeypatch, {})
    from navig.tools.web import REQUESTS_AVAILABLE, web_fetch

    if not REQUESTS_AVAILABLE:
        import pytest

        pytest.skip("requests not installed")
    result = web_fetch("http://169.254.169.254/latest/meta-data/")
    assert result.success is False
    assert "SSRF guard" in (result.error or "")


def test_web_fetch_blocks_localhost(monkeypatch):
    _patch_config(monkeypatch, {})
    from navig.tools.web import REQUESTS_AVAILABLE, web_fetch

    if not REQUESTS_AVAILABLE:
        import pytest

        pytest.skip("requests not installed")
    result = web_fetch("http://127.0.0.1:8765/api/deck/exec")
    assert result.success is False
    assert "private/internal" in (result.error or "")


def test_web_fetch_dns_failure_is_a_failed_result(monkeypatch):
    # review F0376: socket.gaierror from the SSRF resolver escaped web_fetch.
    _patch_config(monkeypatch, {})
    monkeypatch.setattr("navig.net.ssrf.resolve_host", _unresolvable)
    from navig.tools.web import REQUESTS_AVAILABLE, web_fetch

    if not REQUESTS_AVAILABLE:
        pytest.skip("requests not installed")
    result = web_fetch("https://no-such-host.invalid/", use_cache=False)
    assert result.success is False
    assert "Could not resolve host" in (result.error or "")


# ── api_pack web.api.get_json / post_json (agent-controlled "any endpoint") ──


def test_api_get_json_blocks_ssrf(monkeypatch):
    _patch_config(monkeypatch, {})
    from navig.tools.domains.api_pack import _api_get_json

    result = _api_get_json("http://169.254.169.254/latest/meta-data/")
    assert result["status"] == "error"
    assert "SSRF" in result.get("error", "")


def test_api_post_json_blocks_ssrf(monkeypatch):
    _patch_config(monkeypatch, {})
    from navig.tools.domains.api_pack import _api_post_json

    result = _api_post_json("http://127.0.0.1:8765/api/deck/exec", body={"x": 1})
    assert result["status"] == "error"
    assert "SSRF" in result.get("error", "")


@pytest.fixture
def redirect_to_metadata(monkeypatch):
    """A loopback server that answers every GET/POST with a 302 to cloud metadata.

    The entry check is relaxed to admit the loopback server (it stands in for a
    public endpoint) while every 169.254.169.254 url stays blocked, so the test
    proves the REDIRECT hop is what gets checked. Nothing leaves the machine:
    the blocked hop is refused before it is requested.
    """
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Redirect(BaseHTTPRequestHandler):
        def _bounce(self):
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = _bounce

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self._bounce()

        def log_message(self, *args):
            pass

    real_check = check_url

    def _check(url, policy=None):
        if "169.254.169.254" in url:
            real_check(url, policy)  # the real guard blocks it
        # the loopback stand-in for a public endpoint is admitted

    monkeypatch.setattr("navig.net.ssrf.check_url", _check)
    _patch_config(monkeypatch, {})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Redirect)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/api"
    finally:
        srv.shutdown()
        srv.server_close()


def test_api_get_json_rechecks_a_redirect_to_metadata(redirect_to_metadata):
    from navig.tools.domains.api_pack import _api_get_json

    result = _api_get_json(redirect_to_metadata, timeout=2)
    assert result["status"] == "error"
    assert "SSRF" in result.get("error", "")


def test_api_post_json_rechecks_a_redirect_to_metadata(redirect_to_metadata):
    from navig.tools.domains.api_pack import _api_post_json

    result = _api_post_json(redirect_to_metadata, body={"x": 1}, timeout=2)
    assert result["status"] == "error"
    assert "SSRF" in result.get("error", "")
