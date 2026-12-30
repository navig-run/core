"""Persistent browser worker for the agent ``browser_tool``.

Why a dedicated thread + loop
-----------------------------
Playwright objects are bound to the event loop that created them, but the agent
tool dispatcher (``AgentToolRegistry.execute`` → ``_run_tool_sync``) runs *every*
tool call in a **throwaway thread with a brand-new event loop**. A controller
stashed in a plain dict therefore cannot be reused on the next call.

So we host ONE long-lived daemon thread that owns a persistent asyncio loop;
all ``BrowserController`` sessions live on it and survive across tool calls.
Tools (running on their own ephemeral threads) marshal coroutines onto it via
:func:`run_on_browser_loop`. ``_SESSIONS`` is only ever touched *on* the browser
loop, so it needs no extra locking.
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, TypeVar

logger = logging.getLogger(__name__)

# Auto-close a session after this many seconds idle (no orphan Chromium).
IDLE_TIMEOUT = 300.0
# Hard cap on concurrent browser sessions; open one more → close the LRU.
MAX_SESSIONS = 3
_GC_INTERVAL = 60.0
# Per-command wall clock; the whole tool call stays under the 120 s _run_tool_sync cap.
DEFAULT_CALL_TIMEOUT = 90.0

T = TypeVar("T")

_loop: asyncio.AbstractEventLoop | None = None
_thread: threading.Thread | None = None
_start_lock = threading.Lock()


def _ensure_loop() -> asyncio.AbstractEventLoop:
    """Return the shared browser loop, starting its daemon thread on first use."""
    global _loop, _thread
    with _start_lock:
        if _loop is not None and _loop.is_running():
            return _loop
        loop = asyncio.new_event_loop()

        def _run() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(lambda: loop.create_task(_gc_task()))
            loop.run_forever()

        t = threading.Thread(target=_run, name="navig-browser-loop", daemon=True)
        t.start()
        _loop = loop
        _thread = t
        logger.info("[browser] persistent browser loop started")
        return loop


def run_on_browser_loop(coro: Awaitable[T], timeout: float = DEFAULT_CALL_TIMEOUT) -> T:
    """Run *coro* on the shared browser loop from any thread and block for the result."""
    loop = _ensure_loop()
    fut = asyncio.run_coroutine_threadsafe(coro, loop)  # type: ignore[arg-type]
    return fut.result(timeout=timeout)


# ── Session registry (browser-loop-only state) ──────────────────────────────


@dataclass
class BrowserSession:
    controller: Any  # BrowserController | StealthController
    ref_map: dict[int, dict] = field(default_factory=dict)
    #: Vault values typed into this browser: masked in everything read back from it.
    secrets: set[str] = field(default_factory=set)
    egress: Any = None  # EgressProxy the browser was launched through; closed with it
    #: Attached and guarded only: the operator's tabs that the agent has not used. ``None`` when
    #: there is no guard to outlive (a launched browser, or private addresses are allowed).
    untouched: set[Any] | None = None
    created_at: float = field(default_factory=time.monotonic)
    last_used: float = field(default_factory=time.monotonic)

    def touch(self) -> None:
        self.last_used = time.monotonic()
        if self.untouched is not None:
            self.untouched.discard(getattr(self.controller, "page", None))


_SESSIONS: dict[str, BrowserSession] = {}
_STOP_LOADS_TIMEOUT = 5.0

# Per-key open lock: get_or_open() does get→miss→`await _open_controller()`→insert, and the
# await is a yield point — two coroutines racing the same key would BOTH launch a browser and
# the first one, overwritten in _SESSIONS, becomes untracked (never GC'd/closed) → a leaked
# headless Chromium. The lock serialises the miss→open→insert window per key.
_KEY_LOCKS: dict[str, asyncio.Lock] = {}


def _key_lock(key: str) -> asyncio.Lock:
    lock = _KEY_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _KEY_LOCKS[key] = lock
    return lock


# session_key -> CDP endpoint of a *visible* browser (e.g. navig-os's WebView2
# pane) that navig-os has advertised. When set, the agent ATTACHES to that
# browser (via CDPBridge) instead of launching its own headless one — so the
# agent drives the exact pane the user sees ("one browser everywhere"). Set/read
# across threads; plain-dict ops are GIL-atomic and register is rare.
_DESKTOP_ENDPOINTS: dict[str, str] = {}


def _port_from_endpoint(cdp_url: str) -> int | None:
    """'http://127.0.0.1:9333' / 'http://127.0.0.1:9333/' -> 9333."""
    try:
        host_port = cdp_url.split("//", 1)[-1].split("/", 1)[0]
        return int(host_port.rsplit(":", 1)[-1])
    except (ValueError, IndexError):
        return None


async def _guard_controller(ctrl: Any) -> None:
    """Install the SSRF route-guard on an AGENT browser controller (started).

    The agent navigates to model-chosen URLs; after the entry URL passes ``check_url``
    the page can still be steered to an internal host by a redirect / ``<meta refresh>`` /
    JS ``location=`` / subresource. The guard re-validates every in-page request and aborts
    the blocked ones. Installed on the browser *context* so it covers every tab the agent
    opens. Scoped to agent sessions only — the operator's own ``navig cdp`` browsers use a
    different path and are untouched; local/LAN targets are reachable only with
    ``net.ssrf.allow_private_network``.

    Playwright calls the guard for the FIRST request of a redirect chain only, so a launched
    browser also goes through an ``EgressProxy`` (see :func:`_open_egress`). An attached desktop
    pane is already running and cannot be given one: see :func:`_guard_attached`.

    Best-effort: if route interception is unavailable we log and continue — the proxy and the
    per-navigate ``check_url`` on the entry URL (in ``browser_tools``) still apply.
    """
    try:
        from navig.browser.ssrf_guard import install_ssrf_route_guard
        from navig.net.ssrf import policy_from_config

        target = getattr(ctrl, "_context", None) or getattr(ctrl, "_page", None)
        if target is not None:
            await install_ssrf_route_guard(target, policy_from_config())
    except Exception as exc:  # noqa: BLE001 — never block opening the browser on the guard
        logger.warning("[browser] could not install SSRF route guard: %s", exc)


async def _guard_attached(ctrl: Any) -> None:
    """Check every request, redirect hops included, of a running browser the agent attached to.

    The counterpart of the egress proxy, so it has the same rule: if it cannot be installed, the
    error propagates and the agent does not get the browser.
    """
    from navig.net.ssrf import policy_from_config

    policy = policy_from_config()
    if policy.allow_private_network:
        return
    from navig.browser.ssrf_guard import install_browser_fetch_guard

    await install_browser_fetch_guard(ctrl._browser, policy)


def _private_allowed() -> bool:
    from navig.net.ssrf import policy_from_config

    return policy_from_config().allow_private_network


def _pages(ctrl: Any) -> set[Any]:
    browser = getattr(ctrl, "_browser", None)
    return {p for c in browser.contexts for p in c.pages} if browser else set()


async def _stop_agent_loads(sess: BrowserSession) -> None:
    """Stop what the agent's pages are still loading, before the guard goes with the connection.

    The browser outlives the session. A popup the agent opened would otherwise finish loading with
    nothing checking its redirects. The operator's own tabs are left alone. A page left open can
    still make requests later from its own timers, like any page in the operator's browser.
    """
    untouched = sess.untouched
    if untouched is None:
        return
    stopped: set[Any] = set()

    async def stop(page: Any) -> None:
        try:
            cdp = await page.context.new_cdp_session(page)
            await cdp.send("Page.stopLoading")
        except Exception as exc:  # noqa: BLE001 - the page closed meanwhile, or a dead browser
            logger.debug("[browser] could not stop a page's loading: %s", type(exc).__name__)

    for _ in range(3):  # stopping one page can reveal a popup it had just opened
        pages = _pages(sess.controller) - untouched - stopped
        if not pages:
            return
        await asyncio.gather(*(stop(p) for p in pages))
        stopped |= pages


async def _open_egress() -> Any:
    """Start the loopback proxy that checks every connection a launched browser makes.

    ``None`` when ``net.ssrf.allow_private_network`` is on: there is nothing to enforce then.
    Any other failure propagates, so a browser is never launched without the check.
    """
    from navig.net.ssrf import policy_from_config

    policy = policy_from_config()
    if policy.allow_private_network:
        return None
    from navig.browser.egress import EgressProxy

    return await EgressProxy(policy).__aenter__()


async def _close_egress(egress: Any) -> None:
    if egress is not None:
        await egress.__aexit__(None, None, None)


async def _open_controller(
    stealth: bool, cdp_url: str | None = None, proxy: str | None = None
) -> Any:
    """Open a controller for a session.

    * ``cdp_url`` set  → ATTACH to that running browser via CDPBridge (the visible
      desktop pane); does not launch a new process.
    * otherwise        → launch a fresh headless BrowserController (or stealth),
      with all its traffic going through ``proxy`` when given.
    Raises RuntimeError if navig.browser/Playwright is absent.
    """
    try:
        from navig.browser.controller import BrowserConfig, BrowserController
    except ImportError as exc:  # pragma: no cover - env-dependent
        raise RuntimeError(
            "navig.browser is unavailable — install Playwright + Chromium "
            "(run: playwright install chromium)"
        ) from exc

    if cdp_url:
        port = _port_from_endpoint(cdp_url)
        if port is None:
            raise RuntimeError(f"invalid desktop CDP endpoint: {cdp_url!r}")
        from navig.browser.cdp_bridge import CDPBridge

        ctrl = CDPBridge(debug_port=port)
        await ctrl.start()  # attaches to the existing browser — no new window
        try:
            await _guard_attached(ctrl)
        except BaseException:
            await ctrl.stop()  # disconnects; the user's pane keeps running
            raise
        await _guard_controller(ctrl)
        return ctrl

    if stealth:
        try:
            from navig.browser.stealth import StealthConfig, StealthController

            # HEADFUL, but OFFSCREEN and MUTED — not headless.
            #
            # `StealthConfig.headless` defaults to False on purpose ("headless=False is
            # harder to detect for most CAPTCHAs"), so forcing headless here would defeat
            # the only reason to use this engine. But an agent has no screen, and a bare
            # StealthController() put a real, visible, audible window on the operator's
            # desktop on every stealth call — the same blank-window complaint the
            # visibility work fixed everywhere else, arriving through the one path that
            # legitimately cannot go headless.
            #
            # The engine already supports the answer: a large negative window position is
            # "real enough to defeat headless bot-detection, invisible to the user".
            # navig-download's TikTok path has run exactly this way for the same reason
            # ("headless gets an empty comment body from TikTok's anti-bot"), so this is
            # the house pattern rather than a new idea.
            ctrl = StealthController(StealthConfig(
                window_position=(-2400, -2400),
                mute_audio=True,
                proxy=proxy,
            ))
        except Exception:  # noqa: BLE001 - stealth optional; fall back to Tier-1
            ctrl = BrowserController(BrowserConfig(headless=True, timeout_ms=30_000, proxy=proxy))
    else:
        ctrl = BrowserController(BrowserConfig(headless=True, timeout_ms=30_000, proxy=proxy))
    await ctrl.start()
    await _guard_controller(ctrl)
    return ctrl


_STATE_FILE = "state.json"


async def restore_state(ctrl: Any, state_dir: str | None) -> int:
    """Put a goal's saved cookies back into a freshly opened browser. Returns how many.

    A full-grant goal's logins have to survive from one cycle to the next. A
    persistent Chromium profile would do it, but that launch path has never worked
    (the controller passes Playwright a wrong argument name), and a profile folder is
    locked by whichever browser opened it last. Cookies saved to one file and added
    back need only the public context API, whatever the installed plugin is.
    """
    if not state_dir:
        return 0
    import json  # noqa: PLC0415
    import os  # noqa: PLC0415

    path = os.path.join(state_dir, _STATE_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            cookies = (json.load(fh) or {}).get("cookies") or []
        context = getattr(ctrl, "_context", None)
        if not cookies or context is None:
            return 0
        await context.add_cookies(cookies)
        return len(cookies)
    except FileNotFoundError:
        return 0
    except Exception as exc:  # noqa: BLE001 — a bad state file must not stop the browser opening
        logger.warning("[browser] could not restore the goal's cookies: %s", exc)
        return 0


async def save_state(ctrl: Any, state_dir: str | None) -> bool:
    """Write the browser's cookies to the goal's state file (owner-readable only)."""
    if not state_dir:
        return False
    import json  # noqa: PLC0415
    import os  # noqa: PLC0415

    try:
        context = getattr(ctrl, "_context", None)
        if context is None:
            return False
        state = await context.storage_state()
        os.makedirs(state_dir, exist_ok=True)
        path = os.path.join(state_dir, _STATE_FILE)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"cookies": state.get("cookies") or []}, fh)
        os.replace(tmp, path)
        return True
    except Exception as exc:  # noqa: BLE001 — losing a login is a nuisance, not a failed call
        logger.warning("[browser] could not save the goal's cookies: %s", exc)
        return False


async def get_or_open(
    key: str, stealth: bool = False, state_dir: str | None = None
) -> BrowserSession:
    """Return the live session for *key*, opening one (LRU-capped) if needed. On loop.

    If navig-os has registered a desktop CDP endpoint for *key*, attach to that
    visible pane instead of launching a headless browser.
    """
    # Fast path — a live session needs no lock.
    sess = _SESSIONS.get(key)
    if sess is not None and getattr(sess.controller, "is_running", False):
        sess.touch()
        return sess

    async with _key_lock(key):
        # Re-check under the lock: a coroutine that raced us may have just opened it.
        sess = _SESSIONS.get(key)
        if sess is not None and getattr(sess.controller, "is_running", False):
            sess.touch()
            return sess

        await _close(key)  # stale/closed → drop, with its proxy
        if len(_SESSIONS) >= MAX_SESSIONS:
            oldest = min(_SESSIONS.items(), key=lambda kv: kv[1].last_used)[0]
            await _close(oldest)

        cdp_url = _DESKTOP_ENDPOINTS.get(key)
        if cdp_url:
            egress = None
            ctrl = await _open_controller(stealth, cdp_url=cdp_url)
        else:
            egress = await _open_egress()
            try:
                ctrl = await _open_controller(stealth, proxy=egress.url if egress else None)
            except BaseException:
                await _close_egress(egress)
                raise
            if state_dir:
                await restore_state(ctrl, state_dir)
        sess = BrowserSession(controller=ctrl, egress=egress)
        if cdp_url and not _private_allowed():
            sess.untouched = _pages(ctrl)
            sess.touch()
        _SESSIONS[key] = sess
        logger.info(
            "[browser] opened session %r via %s (total=%d)",
            key, "desktop-pane CDP" if cdp_url else "headless", len(_SESSIONS),
        )
        return sess


async def _close(key: str) -> bool:
    sess = _SESSIONS.pop(key, None)
    if sess is None:
        return False
    try:
        await asyncio.wait_for(_stop_agent_loads(sess), _STOP_LOADS_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - a hung page must not keep the session open
        logger.warning("[browser] %r may still be loading a page: %s", key, type(exc).__name__)
    try:
        await sess.controller.stop()
    except Exception as exc:  # noqa: BLE001 - teardown is best-effort
        logger.debug("[browser] error closing %r: %s", key, exc)
    finally:
        await _close_egress(sess.egress)
    logger.info("[browser] closed session %r (remaining=%d)", key, len(_SESSIONS))
    return True


async def _gc_task() -> None:
    """Idle-GC: close sessions unused for IDLE_TIMEOUT. Runs forever on the loop."""
    while True:
        try:
            await asyncio.sleep(_GC_INTERVAL)
            now = time.monotonic()
            stale = [k for k, s in _SESSIONS.items() if now - s.last_used > IDLE_TIMEOUT]
            for k in stale:
                await _close(k)
        except asyncio.CancelledError:  # pragma: no cover
            raise
        except Exception as exc:  # noqa: BLE001 - GC must never die
            logger.debug("[browser] GC error: %s", exc)


# ── Public sync helpers (safe to call from any thread) ──────────────────────


def close_session(key: str) -> bool:
    """Close a session by key (e.g. on chat /reset). Best-effort; never raises."""
    try:
        return run_on_browser_loop(_close(key), timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[browser] close_session(%r) failed: %s", key, exc)
        return False


def close_all() -> None:
    """Close every browser session (e.g. on agent-cache flush). Best-effort."""
    async def _all() -> None:
        for k in list(_SESSIONS.keys()):
            await _close(k)

    if _loop is None or not _loop.is_running():
        return  # loop never started → nothing to close
    try:
        run_on_browser_loop(_all(), timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[browser] close_all failed: %s", exc)


def _close_all_at_exit() -> None:
    """Last-chance teardown when the process ends normally.

    Up to ``MAX_SESSIONS`` Chromiums can be live here, and every other teardown path needs
    something to still be running: the 300 s GC, the LRU eviction and the explicit ``close``
    verb all live on the browser loop. So an interpreter that exits with sessions open
    orphaned all of them, and — unlike a `navig cdp` browser — these are launched by
    Playwright, not recorded in ``cdp-launched.json``, so the idle reaper cannot reclaim
    them either. They are simply gone.

    ⚠ This does NOT cover a hard kill (`taskkill /F`, a power loss): `atexit` does not run
    then, and nothing in-process can make it. It covers the normal exit, which is the case
    that was silently leaking.
    """
    try:
        close_all()
    except Exception:  # noqa: BLE001 — never raise out of interpreter shutdown
        pass


atexit.register(_close_all_at_exit)


def register_desktop_endpoint(key: str, cdp_url: str) -> None:
    """navig-os advertises its visible pane's CDP endpoint for session *key*.

    The next ``get_or_open(key)`` will ATTACH to that browser. Any session already
    open for *key* (e.g. a headless one) is closed so it re-opens attached.
    """
    _DESKTOP_ENDPOINTS[key] = cdp_url
    if key in _SESSIONS:
        close_session(key)  # runs _close on the loop; next open re-attaches
    logger.info("[browser] desktop pane registered for %r → %s", key, cdp_url)


def clear_desktop_endpoint(key: str) -> None:
    """Drop the desktop pane for *key* (pane closed) and close the attached session."""
    _DESKTOP_ENDPOINTS.pop(key, None)
    if key in _SESSIONS:
        close_session(key)


def active_session_count() -> int:
    return len(_SESSIONS)
