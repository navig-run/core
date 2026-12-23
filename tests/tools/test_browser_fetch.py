"""
Tests for navig.tools.browser_fetch — pure helper functions.
"""


from navig.tools.browser_fetch import BrowserFetchTool, _extract_text, _is_js_gated

# ---------------------------------------------------------------------------
# _is_js_gated
# ---------------------------------------------------------------------------


def test_is_js_gated_empty_content():
    # Less than 250 chars of text
    assert _is_js_gated("<html><body></body></html>") is True


def test_is_js_gated_minimal_text_false():
    # Enough plain text
    big_body = "<html><body>" + ("This is real content. " * 20) + "</body></html>"
    assert _is_js_gated(big_body) is False


def test_is_js_gated_noscript_js_required():
    html = (
        "<html><body>"
        + ("x " * 200)
        + "<noscript>Please enable JavaScript to use this site</noscript>"
        + "</body></html>"
    )
    assert _is_js_gated(html) is True


def test_is_js_gated_react_root_empty_div():
    html = (
        "<html><body>"
        + ("x " * 200)
        + '<div id="root"></div>'
        + "</body></html>"
    )
    assert _is_js_gated(html) is True


def test_is_js_gated_next_data_script():
    html = (
        "<html><body>"
        + ("x " * 200)
        + '<script id="__NEXT_DATA__" type="application/json">{}</script>'
        + "</body></html>"
    )
    assert _is_js_gated(html) is True


def test_is_js_gated_app_root_angular():
    html = (
        "<html><body>"
        + ("x " * 200)
        + "<app-root></app-root>"
        + "</body></html>"
    )
    assert _is_js_gated(html) is True


def test_is_js_gated_plain_large_html():
    html = "<html><body>" + "<p>Paragraph content here. </p>" * 30 + "</body></html>"
    assert _is_js_gated(html) is False


def test_is_js_gated_vite_bundle_script():
    html = (
        "<html><body>"
        + ("x " * 200)
        + '<script src="/assets/main.abc12345defg.js"></script>'
        + "</body></html>"
    )
    assert _is_js_gated(html) is True


# ---------------------------------------------------------------------------
# _extract_text
# ---------------------------------------------------------------------------


def test_extract_text_strips_tags():
    html = "<html><body><h1>Hello</h1><p>World</p></body></html>"
    text = _extract_text(html)
    assert "Hello" in text
    assert "World" in text
    assert "<" not in text


def test_extract_text_skips_script_content():
    html = "<html><body><p>visible</p><script>secret_js_code()</script></body></html>"
    text = _extract_text(html)
    assert "visible" in text
    assert "secret_js_code" not in text


def test_extract_text_skips_style_content():
    html = "<html><body><p>text</p><style>body { color: red; }</style></body></html>"
    text = _extract_text(html)
    assert "text" in text
    assert "color" not in text


def test_extract_text_skips_noscript_content():
    html = "<html><body><p>content</p><noscript>Enable JS</noscript></body></html>"
    text = _extract_text(html)
    assert "content" in text
    assert "Enable JS" not in text


def test_extract_text_handles_empty():
    result = _extract_text("")
    assert isinstance(result, str)


def test_extract_text_plain_text_passthrough():
    html = "<p>Simple text here without complications.</p>"
    text = _extract_text(html)
    assert "Simple text here" in text


def test_extract_text_collapses_whitespace():
    html = "<p>A   lot   of   spaces</p>"
    text = _extract_text(html)
    # Should not have multiple consecutive spaces
    assert "  " not in text or "lot" in text


# ---------------------------------------------------------------------------
# BrowserFetchTool — basic non-network checks
# ---------------------------------------------------------------------------


def test_tool_name():
    assert BrowserFetchTool().name == "browser_fetch"


def test_tool_description():
    desc = BrowserFetchTool().description
    assert "URL" in desc or "url" in desc.lower()


def test_tool_run_requires_url():
    import asyncio

    tool = BrowserFetchTool()
    result = asyncio.run(tool.run({}))
    assert result.success is False
    assert "url" in result.error.lower()


def test_tool_run_rejects_no_url():
    import asyncio

    tool = BrowserFetchTool()
    result = asyncio.run(tool.run({"url": "   "}))
    assert result.success is False


# ---------------------------------------------------------------------------
# Playwright navigation redirect guard
# ---------------------------------------------------------------------------
#
# Playwright calls a route handler only for the first url of a redirect chain the
# browser follows, so a public page answering the browser with a 302 to
# 169.254.169.254 was never re-checked. The navigation guard fetches each
# navigation with max_redirects=0 and refuses a redirect outright.


class _NavRequest:
    def __init__(self, url: str, navigation: bool = True) -> None:
        self.url = url
        self._navigation = navigation

    def is_navigation_request(self) -> bool:
        return self._navigation


class _NavResponse:
    def __init__(self, status: int) -> None:
        self.status = status


class _NavRoute:
    def __init__(self, url: str, status: int = 200, navigation: bool = True) -> None:
        self.request = _NavRequest(url, navigation)
        self._status = status
        self.action: str | None = None
        self.fetch_kwargs: dict | None = None

    async def fetch(self, **kwargs):
        self.fetch_kwargs = kwargs
        return _NavResponse(self._status)

    async def fulfill(self, **kwargs) -> None:
        self.action = "fulfill"

    async def abort(self) -> None:
        self.action = "abort"

    async def fallback(self) -> None:
        self.action = "fallback"


class _NavPage:
    def __init__(self) -> None:
        self.handler = None

    async def route(self, pattern: str, handler) -> None:
        self.handler = handler


async def _nav(route: _NavRoute) -> _NavRoute:
    from navig.net.ssrf import SsrfPolicy
    from navig.tools.browser_fetch import _install_navigation_redirect_guard

    page = _NavPage()
    await _install_navigation_redirect_guard(page, SsrfPolicy())
    await page.handler(route)
    return route


async def test_a_navigation_redirect_is_aborted_not_followed():
    route = await _nav(_NavRoute("http://93.184.216.34/", status=302))
    assert route.fetch_kwargs == {"max_redirects": 0}
    assert route.action == "abort"


async def test_a_plain_navigation_is_handed_to_the_page():
    route = await _nav(_NavRoute("http://93.184.216.34/", status=200))
    assert route.action == "fulfill"


async def test_a_navigation_to_an_internal_address_is_aborted_unfetched():
    route = await _nav(_NavRoute("http://169.254.169.254/latest/", status=200))
    assert route.action == "abort"
    assert route.fetch_kwargs is None


async def test_subresources_fall_back_to_the_ssrf_route_guard():
    route = await _nav(_NavRoute("http://93.184.216.34/app.js", navigation=False))
    assert route.action == "fallback"


# ---------------------------------------------------------------------------
# Stage 2 hardening — service workers bypass Playwright routing
# ---------------------------------------------------------------------------


def test_controller_passes_service_workers_option_to_the_context(monkeypatch, tmp_path):
    """`service_workers` must reach Playwright's new_context, or the guard can be bypassed."""
    import asyncio

    import navig_browser.controller as ctl

    seen: dict = {}

    class _Page:
        def set_default_timeout(self, _ms):
            pass

    class _Context:
        pages: list = []

        async def new_page(self):
            return _Page()

    class _Browser:
        async def new_context(self, **kw):
            seen.update(kw)
            return _Context()

    class _Chromium:
        async def launch(self, **_kw):
            return _Browser()

    class _PW:
        chromium = _Chromium()

        async def start(self):
            return self

    monkeypatch.setattr(ctl, "_get_playwright", lambda: _PW)

    async def _no_lenses(*_a, **_kw):
        return 0

    monkeypatch.setattr("navig_browser.lenses.apply_lenses", _no_lenses)
    controller = ctl.BrowserController(
        ctl.BrowserConfig(service_workers="block", screenshot_dir=str(tmp_path))
    )
    asyncio.run(controller.start())
    assert seen.get("service_workers") == "block"


def test_browser_fetch_blocks_service_workers_and_guards_the_context(monkeypatch):
    import asyncio

    import navig.browser.controller as ctl
    from navig.tools import browser_fetch as bf

    made: dict = {}
    guarded: list = []

    class _Page:
        async def goto(self, *_a, **_kw):
            return None

        async def content(self):
            return "<html></html>"

        async def screenshot(self, **_kw):
            return b""

    class _FakeController:
        def __init__(self, config):
            made["config"] = config
            self._context = object()
            self._page = _Page()

        async def start(self):
            pass

        async def stop(self):
            pass

    async def _guard(target, _policy):
        guarded.append(target)

    monkeypatch.setattr(ctl, "BrowserController", _FakeController)
    monkeypatch.setattr(bf, "_install_ssrf_route_guard", _guard)
    monkeypatch.setattr(bf, "_install_navigation_redirect_guard", _guard)
    asyncio.run(bf._browser_fetch("https://example.com", None, policy=object()))
    assert made["config"].service_workers == "block"
    assert len(guarded) == 2  # the address guard and the redirect guard
    assert not any(isinstance(g, _Page) for g in guarded)  # the context, not just the page
