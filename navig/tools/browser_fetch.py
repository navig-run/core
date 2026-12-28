"""BrowserFetchTool — Two-stage URL fetcher with auto JS-gate detection.

Stage 1: httpx (fast, no overhead, works for >90% of URLs)
Stage 2: Playwright via BrowserController (auto-triggered for JS-gated pages)

Replaces WebFetchTool in the pipeline registry.

Detection heuristic for JS-gated pages:
  • Body text < 200 chars after HTML strip
  • React/Next/Vue/Angular root ``<div id="root|app|__nuxt">`` with no text children
  • HTML contains ``<script`` references to JS bundles but empty visible content
  • ``<noscript>`` tag with "enable JavaScript" text
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

# The Playwright redirect/subresource route-guard lives in navig.browser.ssrf_guard so the
# agent's interactive browser tool shares the exact same re-validation. Re-exported under
# the original private name so existing call sites / tests are unchanged.
from navig.browser.ssrf_guard import install_ssrf_route_guard as _install_ssrf_route_guard
from navig.net.ssrf import (
    SsrfBlockedError,
    SsrfPolicy,
    check_url,
    policy_from_config,
    safe_fetch,
)
from navig.tools.registry import BaseTool, StatusCallback, ToolResult

logger = logging.getLogger(__name__)

_MAX_CHARS = 8_000
_HTTPX_TIMEOUT = 15.0
_BROWSER_TIMEOUT_MS = 20_000

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# JS-gate heuristics
# ---------------------------------------------------------------------------

_JS_GATE_PATTERNS = [
    # noscript "enable JavaScript"
    re.compile(r"<noscript[^>]*>.*?(enable|javascript|required)", re.DOTALL | re.IGNORECASE),
    # empty SPA root divs  (id = root | app | __nuxt | __next | main-content)
    re.compile(
        r'<div\s+id=["\'](?:root|app|__nuxt|__next|main[-_]content)["\'][^>]*>\s*</div>',
        re.IGNORECASE,
    ),
    # typical CRA/Vite JS bundle reference
    re.compile(r'<script[^>]+src=["\'][^"\']+(?:main|bundle|app)\.[a-z0-9]{8,}\.js["\']'),
    # Next.js data script tag
    re.compile(r'id=["\']__NEXT_DATA__["\']'),
    # Angular / Ember attributes
    re.compile(r"<app-root\b|<ember-app\b", re.IGNORECASE),
]


def _is_js_gated(html: str) -> bool:
    """Return True if the page likely needs JavaScript to render meaningful content."""
    # Quick text-content check
    bare = re.sub(r"<[^>]+>", "", html)
    bare = re.sub(r"\s+", " ", bare).strip()
    if len(bare) < 250:
        return True

    for pattern in _JS_GATE_PATTERNS:
        if pattern.search(html):
            return True

    return False


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------


def _extract_text(html: str) -> str:
    """Best-effort HTML → plain text. Prefers trafilatura when available."""
    try:
        import trafilatura

        text = trafilatura.extract(html, include_comments=False, include_tables=True)
        if text:
            return text.strip()
    except Exception:  # noqa: BLE001
        pass  # best-effort; failure is non-critical

    # Use html.parser for tag stripping (text extraction only — not a security sanitizer)
    import html as _html
    from html.parser import HTMLParser as _HTMLParser

    _SKIP_TAGS = frozenset({"script", "style", "noscript"})

    class _TextExtractor(_HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self._parts: list[str] = []
            self._skip = 0

        def handle_starttag(self, tag: str, attrs: list) -> None:
            if tag.lower() in _SKIP_TAGS:
                self._skip += 1

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() in _SKIP_TAGS:
                self._skip = max(0, self._skip - 1)

        def handle_data(self, data: str) -> None:
            if not self._skip:
                self._parts.append(data)

    _extractor = _TextExtractor()
    try:
        _extractor.feed(html)
        _extractor.close()
        text = " ".join(_extractor._parts)
    except Exception:  # noqa: BLE001
        text = _html.unescape(re.sub(r"<[^>]+>", " ", html))
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Stage 2: Playwright via BrowserController
# ---------------------------------------------------------------------------




async def _install_navigation_redirect_guard(page: Any, policy: SsrfPolicy) -> None:
    """Never let the browser follow an HTTP redirect on a navigation by itself.

    Playwright calls a route handler only for the FIRST url of a redirect chain the
    browser follows (measured: a ``/a`` → ``/b`` → ``/c`` chain reaches the handler
    once, for ``/a``), so the SSRF route guard alone never sees a ``302`` to
    ``169.254.169.254``. Here each http(s) navigation is fetched with
    ``max_redirects=0``: a redirect is aborted (stage 1's ``safe_fetch`` already
    walked and validated the chain, and stage 2 starts from its final url), anything
    else is handed to the page. Registered after the SSRF guard, so it runs first;
    non-navigation requests fall back to the guard.
    """
    from navig.browser.ssrf_guard import ssrf_verdict

    async def _handler(route: Any) -> None:
        try:
            request = route.request
            scheme = request.url.partition("://")[0].lower()
            if not request.is_navigation_request() or scheme not in ("http", "https"):
                await route.fallback()
                return
            if not await asyncio.to_thread(ssrf_verdict, request.url, policy):
                logger.warning("browser_fetch: blocked navigation to %s", request.url)
                await route.abort()
                return
            response = await route.fetch(max_redirects=0)
            if 300 <= response.status < 400:
                logger.warning(
                    "browser_fetch: refused a %s redirect on navigation to %s",
                    response.status,
                    request.url,
                )
                await route.abort()
                return
            await route.fulfill(response=response)
        except Exception as exc:  # noqa: BLE001 — fail closed; a raising handler hangs Playwright
            logger.debug("browser_fetch: navigation guard error: %s", exc)
            try:
                await route.abort()
            except Exception:  # noqa: BLE001
                pass

    await page.route("**/*", _handler)


async def _browser_fetch(
    url: str, on_status: StatusCallback | None, policy: SsrfPolicy | None = None
) -> tuple[str, str, bytes | None]:
    """Use navig BrowserController to render the page.  Returns (html, method_used, screenshot)."""
    if on_status:
        await on_status("Launching browser…", "Playwright headless", 55)

    try:
        from navig.browser.controller import BrowserConfig, BrowserController  # lazy
        from navig.browser.egress import EgressProxy
    except ImportError as _exc:
        raise RuntimeError("navig.browser not available (playwright not installed?)") from _exc

    policy = policy or policy_from_config()
    # The route guards cannot see a subresource's redirect hops, so the policy is
    # also enforced where the connections are made.
    async with EgressProxy(policy) as egress:
        config = BrowserConfig(
            headless=True,
            timeout_ms=_BROWSER_TIMEOUT_MS,
            proxy=egress.url,
            # A service worker's fetches bypass Playwright routing, so a hostile page could
            # register one and reach a private address around the SSRF guard below.
            service_workers="block",
        )
        browser = BrowserController(config=config)
        try:
            await browser.start()
            # Guard BEFORE any navigation — redirects and in-page requests never got the
            # entry check that stage 1 applied. On the CONTEXT, so popups/new tabs are covered.
            guarded = browser._context or browser._page
            await _install_ssrf_route_guard(guarded, policy)
            await _install_navigation_redirect_guard(guarded, policy)
            await browser._page.goto(url, wait_until="networkidle")
            html = await browser._page.content()
            screenshot_bytes = None
            try:
                screenshot_bytes = await browser._page.screenshot(
                    type="jpeg", quality=60, full_page=False
                )
            except Exception as _e:
                logger.debug("Failed to take screenshot: %s", _e)
            return html, "playwright", screenshot_bytes
        except Exception as exc:
            raise RuntimeError(f"Playwright failed: {exc}") from exc
        finally:
            await browser.stop()


# ---------------------------------------------------------------------------
# Main tool
# ---------------------------------------------------------------------------


class BrowserFetchTool(BaseTool):
    """Fetch a URL — httpx first, Playwright upgrade if JS-gated."""

    name = "browser_fetch"
    description = (
        "Fetch a URL and return the main text content. "
        "Auto-upgrades to headless browser for JavaScript-rendered pages."
    )

    async def run(
        self,
        args: dict[str, Any],
        on_status: StatusCallback | None = None,
    ) -> ToolResult:
        url: str = args.get("url", "").strip()
        if not url:
            return ToolResult(name=self.name, success=False, error="url arg required")

        if not url.startswith(("http://", "https://")):
            url = "https://" + url

        from navig.tools import adaptive_read  # noqa: PLC0415

        if adaptive_read.adaptive_enabled():
            return await self._run_adaptive(url, on_status)

        # SSRF guard — this URL comes from the model's tool-call args, so a
        # prompt-injected agent could aim it at cloud metadata (169.254.169.254),
        # the local daemon, or a private host. Validate before ANY network I/O;
        # both the httpx and Playwright stages below fetch this same url. DNS
        # resolution is blocking, so run the check off the event loop.
        # Resolved ONCE and reused by every stage: re-reading config per stage would
        # let a mid-fetch change leave the entry check and the browser guard disagreeing.
        policy = policy_from_config()
        try:
            await asyncio.to_thread(check_url, url, policy)
        except SsrfBlockedError:
            return ToolResult(
                name=self.name,
                success=False,
                error=(
                    f"Blocked: {url} resolves to a private/internal address (SSRF guard). "
                    "To allow local/internal fetches: "
                    "navig config set net.ssrf.allow_private_network true"
                ),
            )
        except OSError as exc:  # after SsrfBlockedError (an OSError): DNS failure (gaierror)
            return ToolResult(name=self.name, success=False, error=f"cannot resolve host: {exc}")
        except ValueError as exc:
            return ToolResult(name=self.name, success=False, error=f"invalid url: {exc}")

        await self._emit(on_status, "Connecting…", url[:70], 15)

        try:
            import httpx
        except ImportError:
            return ToolResult(name=self.name, success=False, error="httpx not installed")

        method_used = "httpx"
        html = ""
        elapsed_ms = 0.0

        # Stage 1 — httpx via safe_fetch (re-validates every redirect hop, so a
        # 302 to a private/internal address is blocked, not followed unchecked).
        try:
            t0 = time.monotonic()
            resp = await safe_fetch(
                url,
                policy,
                timeout=httpx.Timeout(_HTTPX_TIMEOUT),
                headers={"User-Agent": _USER_AGENT},
            )
            elapsed_ms = (time.monotonic() - t0) * 1000
            status_code = resp.status_code
            html = resp.text
            final_url = str(resp.url)

        except SsrfBlockedError:
            return ToolResult(
                name=self.name,
                success=False,
                error=(
                    f"Blocked: {url} redirects to a private/internal address (SSRF guard). "
                    "To allow: navig config set net.ssrf.allow_private_network true"
                ),
            )
        except httpx.TimeoutException:
            return ToolResult(name=self.name, success=False, error="request timed out (15s)")
        except httpx.ConnectError as exc:
            return ToolResult(name=self.name, success=False, error=f"connection failed: {exc}")
        except Exception as exc:  # noqa: BLE001
            return ToolResult(name=self.name, success=False, error=str(exc))

        await self._emit(
            on_status,
            "Analysing page…",
            f"HTTP {status_code} · {len(html):,} bytes",
            40,
        )

        screenshot_bytes: bytes | None = None

        # Stage 2 — upgrade to Playwright if JS-gated
        if _is_js_gated(html):
            await self._emit(on_status, "JS-gated — launching browser…", url[:70], 50)
            try:
                t0 = time.monotonic()
                # From stage 1's validated final url: the browser may not follow a
                # redirect itself (see _install_navigation_redirect_guard).
                html, method_used, screenshot_bytes = await _browser_fetch(
                    final_url, on_status, policy
                )
                elapsed_ms += (time.monotonic() - t0) * 1000
                logger.debug("browser_fetch: upgraded to Playwright for %s", url)
            except RuntimeError as exc:
                logger.warning("browser_fetch: Playwright fallback failed for %s: %s", url, exc)
                # Continue with whatever httpx returned — partial content is better than nothing

        await self._emit(on_status, "Extracting text…", f"{len(html):,} bytes · {method_used}", 80)

        text = _extract_text(html)[:_MAX_CHARS]

        output = {
            "url": final_url,
            "content": text,
            "method": method_used,
            "elapsed_ms": round(elapsed_ms, 1),
            "chars": len(text),
        }

        if screenshot_bytes:
            output["_screenshot"] = screenshot_bytes

        return ToolResult(
            name=self.name,
            success=True,
            output=output,
        )

    async def _run_adaptive(self, url: str, on_status: StatusCallback | None) -> ToolResult:
        """``web.read.adaptive`` on. This tool already owns browser rights, so it passes them on."""
        from navig.tools.adaptive_read import (  # noqa: PLC0415
            ReadRequest,
            failure_text,
            read_page,
            tool_output,
        )

        async def status(text: str) -> None:
            await self._emit(on_status, text, url[:70], 50)

        await self._emit(on_status, "Connecting…", url[:70], 15)
        # The Telegram result card posts ``_screenshot`` when Playwright ran, so keep taking it.
        read = await read_page(
            ReadRequest(
                url=url, allow_browser=True, want_screenshot=True, mode="text", max_chars=_MAX_CHARS
            ),
            status,
        )
        output = {
            "url": read.final_url or url,
            "content": read.content,
            "method": read.engine,
            "elapsed_ms": read.elapsed_ms,
            "chars": len(read.content),
            **tool_output(read),
        }
        if read.screenshot:
            output["_screenshot"] = read.screenshot
        if not read.ok:
            return ToolResult(name=self.name, success=False, output=output, error=failure_text(read))
        return ToolResult(name=self.name, success=True, output=output)
