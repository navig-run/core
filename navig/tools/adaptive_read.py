"""One bounded, evidence-carrying read of a public web page.

``read_page`` spends the least that answers the question: one HTTP fetch; if the HTML is only a
JavaScript shell, one attempt with the optional light engine; if that is not enough and the CALLER
is allowed a browser, one attempt with Playwright. It reports what happened instead of guessing:

* ``complete`` -- the page's own content was read. Only this may be cited, cached or shared.
* ``partial``  -- some real text, but the page did not finish; useful as a lead, not as evidence.
* ``blocked``  -- policy, login, challenge, rate limit. Terminal: no other engine is tried.
* ``failed``   -- nothing usable.

On by default; ``web.read.adaptive: false`` restores the old routing, and nothing here runs. Page text is untrusted data. It can never choose an engine, a policy, a permission or
another page to visit: links are returned as suggestions and nothing here follows them.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import dataclasses
import functools
import hashlib
import logging
import re
import socket
import threading
import time
import urllib.parse
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any

from navig.connectors.circuit_breaker import CircuitBreaker
from navig.net.ssrf import SsrfBlockedError, SsrfPolicy, check_url, policy_from_config

if TYPE_CHECKING:
    from navig.browser.light_engine import LightEngine, LightSnapshot
    from navig.tools.web import WebFetchResult

logger = logging.getLogger(__name__)

StatusFn = Callable[[str], Awaitable[None]]

_HTTP_TIMEOUT = 15.0
_LIGHT_TIMEOUT = 12.0
_BROWSER_TIMEOUT = 25.0
#: A 492-page standard took 42 s; a paper of 15 pages, 2 s.
_PDF_TIMEOUT = 40.0
_SETTLE = 4.0
#: Chromium may take this long while the page's data is still arriving. After that it is partial.
_SETTLE_BUSY = 8.0
#: A loaded page that still shows nothing after this long goes to the browser, if one is allowed.
_STUCK = 0.5
#: Chromium: scripts and data must have been quiet this long before still text means "finished".
_QUIET = 0.25
#: A request open longer than this is a stream or a long poll, not the page's content.
_LONG_POLL = 2.0
#: Chromium: a main thread busier than this share of the time is still building the page. Finished
#: pages measured about 5%, unfinished ones 94-100%.
_BUSY_SHARE = 0.75
#: Work that has gone on this long without changing the text is an animation, not the page's content.
_ANIMATION = 2.0
#: An address asked for more often than this is a beacon or a poll.
_POLL_AFTER = 3
_MAX_BYTES = 4 * 1024 * 1024
_MAX_REDIRECTS = 5
_CACHE_MINUTES = 15
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

#: Reasons that mean "this page needs its scripts to run". Nothing else starts a renderer.
SHELL_REASONS = frozenset({"empty_root", "loading_marker", "js_required", "empty_body", "script_content"})


# ── types ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FetchedPage:
    """An HTTP response NAVIG itself fetched. Never build one from page or model text."""

    url: str
    final_url: str
    status: int
    content_type: str
    text: str
    truncated: bool = False
    bytes_in: int = 0
    retrieved_at: str = ""
    #: The undecoded body, kept for a PDF only.
    raw: bytes = field(default=b"", repr=False)


@dataclass(frozen=True)
class ReadRequest:
    url: str
    #: The caller's own right to start Playwright. Derived from the tool, never from arguments.
    allow_browser: bool = False
    #: Strings the caller expects on the page. Matching one selects the evidence passage.
    facts: tuple[str, ...] = ()
    question: str = ""
    want_links: bool = False
    want_screenshot: bool = False
    mode: str = "markdown"
    max_chars: int = 8000
    deadline_s: float = 50.0
    use_cache: bool = True
    policy: SsrfPolicy | None = None
    prior: FetchedPage | None = None
    #: Content hash and evidence reference of an earlier read of this page, if the caller kept them.
    known_hash: str = ""
    known_ref: str = ""


@dataclass(frozen=True)
class Attempt:
    engine: str
    outcome: str
    elapsed_ms: float
    bytes_in: int = 0


@dataclass(frozen=True)
class Link:
    url: str
    text: str
    context: str


@dataclass(frozen=True)
class Observation:
    """What was seen, where and when. Offsets index the normalized snapshot that was hashed."""

    requested_url: str
    final_url: str
    title: str
    http_status: int | None  # None: the engine did not report one
    retrieved_at: str
    engine: str
    reason: str
    elapsed_ms: float
    truncated: bool
    content_sha256: str
    content_chars: int
    passage: str = ""
    passage_start: int | None = None
    passage_end: int | None = None

    def redacted(self) -> dict[str, Any]:
        """For logs and diagnostics: no query values, no page text."""
        data = dataclasses.asdict(self)
        for key in ("passage", "title"):
            data.pop(key)
        for key in ("requested_url", "final_url"):
            data[key] = redact_url(data[key])
        return data


@dataclass(frozen=True)
class ReadResult:
    status: str
    reason: str
    url: str
    final_url: str = ""
    title: str = ""
    content: str = ""
    engine: str = "httpx"
    http_status: int | None = None
    truncated: bool = False
    cached: bool = False
    missing_facts: tuple[str, ...] = ()
    links: tuple[Link, ...] = ()
    observation: Observation | None = None
    attempts: tuple[Attempt, ...] = ()
    elapsed_ms: float = 0.0
    queue_ms: float = 0.0
    unchanged_ref: str = ""
    screenshot: bytes | None = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        return self.status == "complete"

    def explain(self) -> str:
        """One plain sentence for a failed or partial read."""
        what = _EXPLAIN.get(self.reason, self.reason.replace("_", " "))
        if self.status == "partial":
            return f"Only part of this page could be read ({what}); do not cite it as complete."
        return f"The page could not be read: {what}."


_EXPLAIN = {
    "policy_blocked": (
        "it resolves or redirects to a private/internal address (SSRF guard). To allow local "
        "fetches: navig config set net.ssrf.allow_private_network true"
    ),
    "login_required": "it asks for a sign-in",
    "challenge": "it shows a bot check",
    "rate_limited": "the site is rate limiting requests",
    "access_denied": "the site refused access",
    "redirect_loop": "it redirects without end",
    "http_error": "the site answered with an error",
    "not_text": "it is not a text document",
    "pdf_password": "the PDF needs a password",
    "pdf_unreadable": "the PDF is damaged or has no readable pages",
    "pdf_support_missing": "PDF support is not installed; run: pip install pypdf",
    "pdf_cut": "the PDF is too long to read in full",
    "scanned_pdf": "the PDF holds scanned pictures of pages, without text",
    "scanned_pages": "most pages of the PDF are pictures without text",
    "empty_root": "its content is drawn by JavaScript that did not run",
    "loading_marker": "it never finished loading",
    "js_required": "it needs JavaScript",
    "empty_body": "it has no readable text",
    "script_content": "its main text is written by JavaScript that did not run",
    "oversized": "it is larger than the read limit",
    "unknown_host": "cannot resolve host; check the address",
    "network_error": "the connection failed",
    "timeout": "it did not answer in time",
}


# ── configuration ────────────────────────────────────────────────────────────


def _settings() -> dict[str, Any]:
    """``web.read`` from the GLOBAL config only: a cloned project must not name an executable."""
    try:
        from navig.config import get_config_manager  # noqa: PLC0415

        web = (get_config_manager().get_global_config() or {}).get("web") or {}
        read = web.get("read") if isinstance(web, dict) else None
        return read if isinstance(read, dict) else {}
    except Exception as exc:  # noqa: BLE001 - unreadable config means the defaults
        logger.debug("web.read config unavailable: %s", exc)
        return {}


def adaptive_enabled() -> bool:
    """``web.read.adaptive``: on unless the operator turned it off."""
    from navig.core.coerce import coerce_bool  # noqa: PLC0415

    return coerce_bool(_settings().get("adaptive"), default=True)


_engine_lock = threading.Lock()
_engine: tuple[str, LightEngine] | None = None


def _light_engine() -> LightEngine | None:
    """The configured engine, or None when no path is set or navig-browser is missing."""
    global _engine
    path = str(_settings().get("engine_path") or "").strip()
    if not path:
        return None
    with _engine_lock:
        if _engine is None or _engine[0] != path:
            try:
                from navig.browser.light_engine import default_engine  # noqa: PLC0415
            except ImportError:
                return None
            _engine = (path, default_engine(path))
        return _engine[1]


# ── page assessment ──────────────────────────────────────────────────────────

_VOID = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)
_HIDDEN = frozenset({"script", "style", "noscript", "template", "svg", "head"})
_CHROME = frozenset({"nav", "footer", "aside", "dialog"})
_INLINE = frozenset("a abbr b bdi code em i kbd mark q s small span strong sub sup u var".split())
_ROOT_IDS = frozenset({"root", "app", "__nuxt", "__next", "main-content", "main_content"})
_CONSENT = re.compile(r"(?<!has-)(?<!no-)(?<!with-)(?<!without-)(consent|cookie|gdpr)", re.I)
#: Elements that may stay open in valid HTML until the next one of their kind starts.
_REPEATS = frozenset("a dd dt li option p td th tr".split())
#: All that a <head> may hold. Its end tag is optional: anything else is already the page.
_HEAD_TAGS = frozenset("base head link meta noscript script style template title".split())
_LOADING = re.compile(r"^\W*(loading|please wait|one moment)\b", re.I)
_REDIRECTING = re.compile(r"^\W*(redirecting|you (are|will be) (being )?redirected)\b", re.I)
_REFRESH = re.compile(r"\s*(\d+)[\d.]*\s*[;,\s]\s*(?:url\s*=\s*)?[\"']?([^\"'\s]+)", re.I)
#: A page that sends the visitor on within this many seconds is a redirect, unless it has content.
_REFRESH_WITHIN = 5
_REFRESH_MAX_TEXT = 1000
_CHALLENGE = re.compile(
    r"just a moment|checking your browser|verify (that )?you are (a )?human|are you a robot"
    r"|attention required|unusual traffic|complete the captcha", re.I,
)
_CAPTCHA = re.compile(r"g-recaptcha|h-captcha|cf-turnstile|cf-chl", re.I)
_NEEDS_JS = re.compile(r"javascript", re.I)
#: A loading indicator that is drawn, not written: a spinner, a splash screen, a skeleton.
_BUSY_CLASS = re.compile(
    r"(?<![a-z])(splash|spinner|loader|preloader|loading|skeleton)(?![a-z])", re.I
)
_BUSY_LABEL = re.compile(r"^\W*loading\b", re.I)
#: Above this much text a leftover indicator says nothing about the page as a whole.
_BUSY_MAX_TEXT = 1000


#: A script that puts text on the page, and the sentences it holds as string literals.
_WRITES_PAGE = re.compile(
    r"document\.write(?:ln)?\s*\(|\.(?:inner|outer)HTML\s*\+?=|\.insertAdjacentHTML\s*\(|"
    r"\.(?:textContent|innerText)\s*\+?=|\.(?:append|prepend|html)\s*\("
)
_LITERAL = re.compile(r'"((?:[^"\\\n]|\\.)*)"|\'((?:[^\'\\\n]|\\.)*)\'')
_SCRIPT_MAX_CHARS = 300_000
#: What a browser runs. Anything else, such as ``application/ld+json``, is data.
_JAVASCRIPT = re.compile(r"\s*(module|(text|application)/(x-)?(java|ecma)script\b.*)?\s*", re.I)


def _script_prose(script: str) -> int:
    """Characters of sentences an inline script holds and writes to the page; markup is not prose."""
    if not _WRITES_PAGE.search(script):
        return 0
    literals = (a or b for a, b in _LITERAL.findall(script))
    return sum(len(text) for text in literals if text.count(" ") >= 4 and "<" not in text)


def _is_busy(attrs: dict[str, str]) -> bool:
    if "hidden" in attrs or re.search(r"display\s*:\s*none", attrs.get("style", ""), re.I):
        return False
    return (
        attrs.get("aria-busy") == "true"
        or attrs.get("role") == "progressbar"
        or bool(_BUSY_CLASS.search(attrs.get("class", "")))
        or bool(_BUSY_LABEL.search(attrs.get("alt") or attrs.get("aria-label") or ""))
    )


@dataclass
class _Anchor:
    href: str
    start: int
    end: int = 0


class _PageParser(HTMLParser):
    """Separates the page's own text from navigation, consent banners and code.

    Counts what is open instead of searching the stack, so that the many unclosed tags of an old or
    hostile page cost no more than closed ones.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, str]] = []  # (tag, role)
        self.open: Counter[str] = Counter()  # open elements by tag
        self.roles: Counter[str] = Counter()  # open elements by role
        self.parts: list[str] = []
        self.length = 0
        self.title = ""
        self.base = ""
        self.refresh = ""
        self.anchors: list[_Anchor] = []
        self.link_chars = 0
        self.noscript = ""
        self.scripts = 0
        self.inline: list[str] = []  # inline JavaScript, one entry per script, capped in total
        self._runs = False  # the open script is JavaScript
        self._inline_chars = 0
        self.password = False
        self.captcha = False
        self.busy = False
        self.roots: list[tuple[int, int]] = []  # (depth, characters seen before it opened)
        self.empty_root = False
        self._seen = 0  # characters outside hidden elements so far

    def _role(self, tag: str, attrs: dict[str, str]) -> str:
        if tag in _HIDDEN:
            return "hidden"
        label = f"{attrs.get('class', '')} {attrs.get('id', '')}"
        if tag in _CHROME or attrs.get("role") in ("navigation", "dialog"):
            return "chrome"
        if tag not in ("html", "body", "main", "article") and _CONSENT.search(label):
            return "consent"
        return ""

    def _emit(self, text: str) -> None:
        self.parts.append(text)
        self.length += len(text)

    def _pop(self) -> str:
        depth, (tag, role) = len(self.stack), self.stack.pop()
        self.open[tag] -= 1
        self.roles[role] -= 1
        if self.roots and self.roots[-1][0] == depth:
            self.empty_root |= self.roots.pop()[1] == self._seen
        if tag == "a" and self.anchors and not self.anchors[-1].end:
            self.anchors[-1].end = self.length
        return tag

    def _leave_head(self) -> None:
        while self.open["head"]:
            self._pop()

    def handle_starttag(self, tag: str, raw: list[tuple[str, str | None]]) -> None:
        attrs = {k: v or "" for k, v in raw}
        top = self.stack[-1][0] if self.stack else ""
        if tag == "body" or (top == "head" and tag not in _HEAD_TAGS):
            self._leave_head()
        elif tag == top and tag in _REPEATS:
            self._pop()
        if tag == "base" and not self.base:
            self.base = attrs.get("href", "")
        if (tag == "meta" and attrs.get("http-equiv", "").lower() == "refresh"
                and not self.refresh and not self.open["noscript"]):
            self.refresh = attrs.get("content", "")
        self.scripts += tag == "script"
        if tag == "script":
            self._runs = bool(_JAVASCRIPT.fullmatch(attrs.get("type", "")))
            if self._runs:
                self.inline.append("")
        self.password |= tag == "input" and attrs.get("type", "").lower() == "password"
        self.captcha |= bool(_CAPTCHA.search(f"{attrs.get('class', '')} {attrs.get('src', '')}"))
        if tag not in _INLINE:
            self._emit("\n")
        role = self._role(tag, attrs)
        if self.roles["consent"] and (tag in ("main", "article") or attrs.get("role") == "main"):
            # What holds the page's main content is a wrapper named after its banner, not a banner.
            self.stack = [(t, "" if r == "consent" else r) for t, r in self.stack]
            self.roles[""] += self.roles.pop("consent")
        if not self.busy and not role and not self._outside():
            self.busy = tag not in ("html", "body") and _is_busy(attrs)
        if tag in _VOID:
            return
        self.stack.append((tag, role))
        self.open[tag] += 1
        self.roles[role] += 1
        if attrs.get("id") in _ROOT_IDS or "-" in tag:
            self.roots.append((len(self.stack), self._seen))
        if tag == "a" and attrs.get("href"):
            self.anchors.append(_Anchor(attrs["href"], self.length))

    def _outside(self) -> bool:
        """Inside something that is not the page's own content."""
        return bool(self.roles["hidden"] or self.roles["chrome"] or self.roles["consent"])

    def handle_endtag(self, tag: str) -> None:
        if not self.open[tag]:
            return
        while self._pop() != tag:
            pass
        if tag not in _INLINE:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self.open["title"] and not self.open["svg"]:
            self.title += data
            return
        size = len(data.strip())
        if size and self.stack and self.stack[-1][0] == "head":
            self._leave_head()
        if self.open["noscript"]:
            self.noscript += data
        if self.roles["hidden"]:
            if self.stack[-1][0] == "script" and self._runs and self._inline_chars < _SCRIPT_MAX_CHARS:
                part = data[: _SCRIPT_MAX_CHARS - self._inline_chars]
                self.inline[-1] += part
                self._inline_chars += len(part)
            return
        self._seen += size
        if self._outside():
            return
        self._emit(data)
        if self.open["a"]:
            self.link_chars += size

    def finish(self) -> None:
        self.close()
        self.empty_root |= any(before == self._seen for _, before in self.roots)


@dataclass(frozen=True)
class Assessment:
    verdict: str  # complete | shell | blocked | empty
    reason: str
    title: str
    own_text: str
    parsed: _PageParser


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def assess_html(html: str, facts: tuple[str, ...] = (), *, rendered: bool = False) -> Assessment:
    """Judge whether *html* already holds its content. Length alone decides nothing.

    *rendered*: a browser engine already ran the scripts, so what they hold is on the page.
    """
    page = _PageParser()
    page.feed(html)
    page.finish()
    own = _squash("".join(page.parts))
    title = _squash(page.title)
    prose = len(own) - page.link_chars

    def verdict(kind: str, reason: str) -> Assessment:
        return Assessment(kind, reason, title, own, page)

    if prose < 600 and (_CHALLENGE.search(title) or _CHALLENGE.search(own)
                        or (page.captcha and prose < 200)):
        return verdict("blocked", "challenge")
    if page.password and prose < 300 and len(own) < 1500:  # not an index with a sign-in form on it
        return verdict("blocked", "login_required")
    if facts and all(fact.lower() in own.lower() for fact in facts):
        return verdict("complete", "facts_found")
    if len(own) < 200 and (_LOADING.search(own) or (page.scripts and _REDIRECTING.search(own))):
        return verdict("shell", "loading_marker")
    if page.scripts and page.empty_root and prose < 200:
        return verdict("shell", "empty_root")
    if page.scripts and prose < 200 and _NEEDS_JS.search(page.noscript):
        return verdict("shell", "js_required")
    if not own:
        return verdict("shell" if page.scripts else "empty", "empty_body")
    # A menu and a footer around a script that still holds the text is not the page.
    # Each script is judged alone: one that holds text and another that writes prove nothing.
    if not rendered and prose < 200 and any(
        _script_prose(script) > max(200, 2 * prose) for script in page.inline
    ):
        return verdict("shell", "script_content")
    return verdict("complete", "content_ready")


def refresh_target(html: str, final_url: str) -> str:
    """Where a ``<meta http-equiv="refresh">`` stub sends its visitor, or ``""``."""
    if "refresh" not in html[:16384].lower():
        return ""
    page = assess_html(html)
    match = _REFRESH.match(page.parsed.refresh)
    if not match or int(match[1]) > _REFRESH_WITHIN or len(page.own_text) > _REFRESH_MAX_TEXT:
        return ""
    try:
        target = urllib.parse.urldefrag(
            urllib.parse.urljoin(urllib.parse.urljoin(final_url, page.parsed.base), match[2])
        )[0]
    except ValueError:
        return ""
    same = target == urllib.parse.urldefrag(final_url)[0]
    return target if not same and target.startswith(("http://", "https://")) else ""


# ── evidence ─────────────────────────────────────────────────────────────────


def redact_url(url: str) -> str:
    """Scheme, host and path; query keys stay, their values do not."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        keys = [k for k, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)]
        query = "&".join(f"{key}=…" for key in keys)
        return urllib.parse.urlunsplit((parts.scheme, host + port, parts.path, query, ""))
    except ValueError:
        return "<invalid url>"


_TRACKING = re.compile(r"^(utm_[a-z_]+|gclid|fbclid|msclkid|mc_cid|mc_eid|igshid)$", re.I)
_PRIMARY = re.compile(
    r"official|changelog|release notes|releases?\b|documentation|specification|announcement", re.I
)
_WORD = re.compile(r"[a-z0-9]{4,}", re.I)


def _link_identity(url: str) -> str:
    """Drops the fragment and known tracking parameters; every other query value identifies."""
    parts = urllib.parse.urlsplit(url)
    kept = [
        pair for pair in parts.query.split("&")
        if pair and not _TRACKING.match(urllib.parse.unquote(pair.partition("=")[0]))
    ]
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", "&".join(kept), "")
    )


def select_links(
    assessment: Assessment, final_url: str, *, question: str = "", missing: tuple[str, ...] = (),
    limit: int = 5,
) -> tuple[Link, ...]:
    """The few outgoing links most likely to answer the question. Suggestions, never visits."""
    page = assessment.parsed
    text = "".join(page.parts)
    wanted = {w.lower() for w in _WORD.findall(" ".join((question, *missing)))}
    try:
        base = urllib.parse.urljoin(final_url, page.base)
    except ValueError:
        base = final_url
    here = _link_identity(final_url)
    best: dict[str, tuple[int, int, Link]] = {}
    for order, anchor in enumerate(page.anchors):
        end = anchor.end or anchor.start
        label = _squash(text[anchor.start:end])[:160]
        try:
            target = _link_identity(urllib.parse.urljoin(base, anchor.href.strip()))
            parts = urllib.parse.urlsplit(target)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or not label or "@" in parts.netloc:
            continue
        if target == here or len(target) > 2048:
            continue
        context = _squash(text[max(0, anchor.start - 140):end + 140])
        near = f"{label} {context}".lower()
        score = 3 * bool(_PRIMARY.search(f"{label} {parts.path}"))
        score += 2 * sum(word in f"{label} {parts.path}".lower() for word in wanted)
        score += sum(word in near for word in wanted)
        if target not in best or score > -best[target][0]:
            best[target] = (-score, order, Link(target, label, context))
    return tuple(link for _, _, link in sorted(best.values(), key=lambda item: item[:2])[:limit])


def locate_passage(
    snapshot: str, facts: tuple[str, ...], question: str
) -> tuple[str, int | None, int | None]:
    """A short supporting passage and its offsets in *snapshot*; unknown stays unknown."""
    lowered = snapshot.lower()
    hits = [i for i in (lowered.find(f.lower()) for f in facts if f) if i >= 0]
    if not hits and question:
        words = {w.lower() for w in _WORD.findall(question)}
        lines = [(m.start(), m.group().lower()) for m in re.finditer(r"[^\n]+", snapshot)]
        scored = [(sum(w in line for w in words), -at) for at, line in lines]
        top = max(scored, default=(0, 0))
        hits = [-top[1]] if top[0] else []
    if not hits:
        return "", None, None
    at = min(hits)
    start = max(snapshot.rfind("\n", 0, at) + 1, at - 200)
    stop = snapshot.find("\n", at)
    end = min(stop if stop >= 0 else len(snapshot), start + 500)
    return snapshot[start:end], start, end


def _snapshot_text(html: str, mode: str) -> str:
    if mode == "text":
        from navig.tools.browser_fetch import _extract_text  # noqa: PLC0415

        return _extract_text(html)
    from navig.tools.web import html_to_markdown  # noqa: PLC0415

    return str(html_to_markdown(html)["text"])


# ── bounded work ─────────────────────────────────────────────────────────────


class _Budget:
    def __init__(self, seconds: float) -> None:
        self.started = time.monotonic()
        self.end = self.started + seconds

    def left(self, cap: float = float("inf")) -> float:
        return max(0.0, min(cap, self.end - time.monotonic()))

    def elapsed_ms(self) -> float:
        return (time.monotonic() - self.started) * 1000


# One renderer of each kind at a time. Thread primitives, because the agent registry runs every
# tool in its own thread with its own event loop. Raise only after measuring the target host.
_LIGHT_SLOT = threading.BoundedSemaphore(1)
_BROWSER_SLOT = threading.BoundedSemaphore(1)
_PDF_SLOT = threading.BoundedSemaphore(2)
_light_health = CircuitBreaker("web-read-light-engine", failure_threshold=3, recovery_timeout=300)


@contextlib.asynccontextmanager
async def _slot(gate: threading.BoundedSemaphore, budget: _Budget) -> AsyncIterator[float]:
    started = time.monotonic()
    while not gate.acquire(blocking=False):
        if budget.left() <= 1.0:
            raise asyncio.TimeoutError
        await asyncio.sleep(0.05)
    try:
        yield (time.monotonic() - started) * 1000
    finally:
        gate.release()


class _HttpFailure(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@functools.lru_cache(maxsize=1)
def _tls() -> Any:
    """One verifying TLS context per process: building it costs more than most page fetches."""
    import httpx  # noqa: PLC0415

    return httpx.create_ssl_context()


def _is_pdf(ctype: str, body: bytes | bytearray) -> bool:
    """By its first bytes: servers also send PDFs as octet-stream, and error pages as PDFs."""
    return not ctype.endswith(("html", "html+xml")) and b"%PDF-" in body[:1024]


async def _http_get(url: str, policy: SsrfPolicy) -> FetchedPage:
    """GET with every redirect hop policy-checked and the decoded body capped."""
    import httpx  # noqa: PLC0415

    from navig.tools import web  # noqa: PLC0415
    from navig.tools.html_text import decode_html  # noqa: PLC0415
    from navig.tools.pdf_text import MAX_BYTES as pdf_bytes  # noqa: PLC0415

    current = url
    async with httpx.AsyncClient(
        follow_redirects=False, timeout=_HTTP_TIMEOUT, verify=_tls()
    ) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            await asyncio.to_thread(check_url, current, policy)
            async with client.stream(
                "GET", current,
                headers={
                    # Per hop: the name for one site must not follow a redirect to another.
                    "User-Agent": web.user_agent_for(current, _USER_AGENT),
                    "Accept": "text/html,*/*;q=0.8",
                },
            ) as response:
                location = response.headers.get("location")
                if response.is_redirect and location:
                    current = urllib.parse.urljoin(current, location)
                    continue
                ctype = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                body = bytearray()
                truncated = False
                async for chunk in response.aiter_bytes(65536):
                    body += chunk
                    cap = pdf_bytes if _is_pdf(ctype, body) else _MAX_BYTES
                    if len(body) > cap:
                        del body[cap:]
                        truncated = True
                        break
                if _is_pdf(ctype, body):
                    return FetchedPage(
                        url, current, response.status_code, "application/pdf", "", truncated,
                        len(body), _now(), bytes(body),
                    )
                head = bytes(body[:2048])
                if not ctype:
                    ctype = "text/html" if b"<" in head else "text/plain"
                text = decode_html(bytes(body), response.charset_encoding)
                return FetchedPage(
                    url, current, response.status_code, ctype, text, truncated, len(body), _now()
                )
    raise _HttpFailure("redirect_loop")


async def _read_pdf(read: _Read, page: FetchedPage) -> ReadResult:
    from navig.tools.pdf_text import read_pdf  # noqa: PLC0415

    def failed(reason: str) -> ReadResult:
        return read.end("failed", reason, final_url=page.final_url, http=page.status, engine="pdf")

    if page.truncated:  # its index is at the end, so a cut file cannot be opened
        return failed("oversized")
    started = time.monotonic()
    try:
        async with _slot(_PDF_SLOT, read.budget) as waited:
            read.queue_ms += waited
            started = time.monotonic()
            pdf = await asyncio.to_thread(read_pdf, page.raw, read.budget.left(_PDF_TIMEOUT))
    except asyncio.TimeoutError:
        read.tried("pdf", "queue_timeout", started)
        return failed("timeout")
    read.tried("pdf", pdf.status, started)
    if pdf.status == "failed":
        return failed(pdf.reason)
    return read.deliver(
        pdf.status, pdf.reason, "pdf", pdf.text, pdf.title, page.status, page.final_url,
        cut=pdf.status == "partial", retrieved_at=page.retrieved_at,
    )


_HTML = ("text/html", "application/xhtml+xml")


async def _follow_refresh(page: FetchedPage, policy: SsrfPolicy) -> FetchedPage:
    """Follow the page's own ``<meta>`` redirects: checked and counted exactly like HTTP ones."""
    for _ in range(_MAX_REDIRECTS + 1):
        if page.status >= 400 or page.content_type not in _HTML:
            return page
        target = await asyncio.to_thread(refresh_target, page.text, page.final_url)
        if not target:
            return page
        page = dataclasses.replace(await _http_get(target, policy), url=page.url)
    raise _HttpFailure("redirect_loop")


async def _run_light(
    engine: LightEngine, url: str, policy: SsrfPolicy, timeout_s: float, stuck_s: float = 0.0
) -> LightSnapshot:
    """Run the synchronous engine off the loop; cancelling this kills its process tree."""
    from navig.browser.light_engine import LightRequest  # noqa: PLC0415

    cancel = threading.Event()
    request = LightRequest(
        url=url, timeout_s=timeout_s, settle_s=min(_SETTLE, timeout_s / 2),
        allow_private=policy.allow_private_network, stuck_s=stuck_s,
    )
    work = asyncio.ensure_future(asyncio.to_thread(engine.read, request, cancel))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        cancel.set()
        with contextlib.suppress(Exception):
            await work
        raise


class _InFlight:
    """The page's open script and data requests, so that a pause in its text is not its end."""

    KINDS = frozenset({"script", "xhr", "fetch"})

    def __init__(self) -> None:
        self._open: dict[Any, float] = {}
        self._asked: dict[str, int] = {}
        self._last = 0.0

    def watch(self, page: Any) -> None:
        page.on("request", self.began)
        page.on("requestfinished", self.ended)
        page.on("requestfailed", self.ended)

    def began(self, request: Any) -> None:
        if request.resource_type not in self.KINDS:
            return
        address = request.url.partition("?")[0]
        self._asked[address] = self._asked.get(address, 0) + 1
        if self._asked[address] <= _POLL_AFTER:
            self._open[request] = time.monotonic()

    def ended(self, request: Any) -> None:
        # However long it took, the page still has to draw what has just arrived.
        if self._open.pop(request, None) is not None:
            self._last = time.monotonic()

    def quiet(self) -> bool:
        now = time.monotonic()
        return now - self._last >= _QUIET and all(
            now - began >= _LONG_POLL for began in self._open.values()
        )


class _MainThread:
    """How busy Chromium's main thread is, so that text still being computed is waited for."""

    def __init__(self) -> None:
        self._cdp: Any = None
        self._before: tuple[float, float] | None = None
        self._busy_at = float("-inf")
        self._still = 0.0
        self._size = -1

    async def watch(self, page: Any) -> None:
        try:
            self._cdp = await page.context.new_cdp_session(page)
            await self._cdp.send("Performance.enable")
        except Exception as exc:  # noqa: BLE001 - without the meter, text and requests decide alone
            logger.debug("main thread is not metered: %s", type(exc).__name__)
            self._cdp = None

    def saw(self, now: float, spent: float, size: int) -> None:
        """Note that the thread has worked *spent* seconds in all, with *size* characters shown."""
        if size != self._size:
            self._size, self._still = size, now
        if self._before is not None:
            then, was = self._before
            if spent < was or spent - was > _BUSY_SHARE * (now - then):  # less: a new document
                self._busy_at = now
        self._before = (now, spent)

    async def sample(self, size: int) -> None:
        if self._cdp is None:
            return
        try:
            metrics = (await self._cdp.send("Performance.getMetrics"))["metrics"]
        except Exception as exc:  # noqa: BLE001 - the same fallback as in watch()
            logger.debug("main thread meter lost: %s", type(exc).__name__)
            self._cdp = None
            return
        spent = next((m["value"] for m in metrics if m["name"] == "TaskDuration"), 0.0)
        self.saw(time.monotonic(), spent, size)

    def quiet(self) -> bool:
        now = time.monotonic()
        return now - self._busy_at >= _QUIET or now - self._still >= _ANIMATION


@dataclass(frozen=True)
class _BrowserPage:
    html: str
    final_url: str
    status: int | None
    bytes_in: int
    denied: int
    screenshot: bytes | None
    pending: bool = False  # data was still arriving when the wait ended


async def _run_browser(
    url: str, policy: SsrfPolicy, timeout_s: float, want_screenshot: bool
) -> _BrowserPage:
    """One read in a fresh Playwright context whose every connection passes the egress proxy."""
    from navig.browser.controller import BrowserConfig, BrowserController  # noqa: PLC0415
    from navig.browser.egress import EgressProxy  # noqa: PLC0415
    from navig.browser.light_engine import READY_JS  # noqa: PLC0415
    from navig.browser.ssrf_guard import install_ssrf_route_guard  # noqa: PLC0415

    end = time.monotonic() + timeout_s
    async with EgressProxy(policy) as egress:
        browser = BrowserController(
            BrowserConfig(headless=True, timeout_ms=int(timeout_s * 1000), proxy=egress.url)
        )
        try:
            await browser.start()
            page = browser._page
            await install_ssrf_route_guard(page, policy)
            document: dict[str, Any] = {}

            def seen(response: Any) -> None:
                request = response.request
                if request.is_navigation_request() and request.frame == page.main_frame:
                    document.update(url=response.url, status=response.status)

            page.on("response", seen)
            traffic = _InFlight()
            traffic.watch(page)
            thread = _MainThread()
            await thread.watch(page)
            await page.goto(url, wait_until="domcontentloaded")
            limit = time.monotonic() + _SETTLE_BUSY
            pending = True
            while time.monotonic() < end - 0.5:
                try:
                    settled = await page.evaluate(READY_JS, int(_SETTLE * 1000))
                    await thread.sample(await page.evaluate("window.__navigRead?.n ?? -1"))
                    if settled:
                        pending = not (traffic.quiet() and thread.quiet())
                        if not pending or time.monotonic() >= limit:
                            break
                except Exception as exc:  # noqa: BLE001 - a client redirect replaced the document
                    logger.debug("page navigated while settling: %s", type(exc).__name__)
                await asyncio.sleep(0.1)
            html, final_url = await page.content(), str(page.url)
            shot = None
            if want_screenshot:
                with contextlib.suppress(Exception):
                    shot = await page.screenshot(type="jpeg", quality=60, full_page=False)
            return _BrowserPage(
                html, final_url, document.get("status"), egress.bytes_in, egress.denied, shot,
                pending,
            )
        finally:
            await browser.stop()


# ── the read ─────────────────────────────────────────────────────────────────


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _http_verdict(status: int | None) -> tuple[str, str] | None:
    """(result status, reason) for an HTTP status that ends the read, else None."""
    if status is None or status < 400:
        return None
    if status in (401, 407):
        return "blocked", "login_required"
    if status == 403:
        return "blocked", "access_denied"
    if status == 429:
        return "blocked", "rate_limited"
    return "failed", "http_error"


@dataclass
class _Read:
    """Mutable state of one read; ``finish`` turns it into the immutable result."""

    request: ReadRequest
    policy: SsrfPolicy
    budget: _Budget
    attempts: list[Attempt] = field(default_factory=list)
    queue_ms: float = 0.0
    best: tuple[int, str, Assessment, str, int | None, str] | None = None

    def tried(self, engine: str, outcome: str, started: float, bytes_in: int = 0) -> None:
        self.attempts.append(
            Attempt(engine, outcome, round((time.monotonic() - started) * 1000, 1), bytes_in)
        )

    def keep(self, engine: str, page: Assessment, html: str, status: int | None, url: str) -> None:
        """Remember the candidate with the most text of its own, for a partial result."""
        size = len(page.own_text)
        if page.reason == "loading_marker" and size < 60:
            size = 0  # nothing but the marker
        if self.best is None or size >= self.best[0]:  # a tie goes to the engine that ran scripts
            self.best = (size, engine, page, html, status, url)

    def end(self, status: str, reason: str, *, final_url: str = "", http: int | None = None,
            engine: str = "httpx") -> ReadResult:
        return ReadResult(
            status, reason, self.request.url, final_url or self.request.url, engine=engine,
            http_status=http, attempts=tuple(self.attempts), queue_ms=round(self.queue_ms, 1),
            elapsed_ms=round(self.budget.elapsed_ms(), 1),
        )

    def deliver(
        self, status: str, reason: str, engine: str, snapshot: str, title: str, http: int | None,
        final_url: str, *, page: Assessment | None = None, cut: bool = False,
        screenshot: bytes | None = None, retrieved_at: str = "",
    ) -> ReadResult:
        req = self.request
        result = self.end(status, reason, final_url=final_url, http=http, engine=engine)
        digest = hashlib.sha256(snapshot.encode("utf-8", "replace")).hexdigest()
        passage, start, stop = locate_passage(snapshot, req.facts, req.question)
        haystack = _squash(snapshot).lower()
        missing = tuple(f for f in req.facts if _squash(f).lower() not in haystack)
        truncated = cut or len(snapshot) > req.max_chars
        links = select_links(page, final_url, question=req.question, missing=missing) if (
            page is not None and req.want_links) else ()
        return dataclasses.replace(
            result, title=title, content=snapshot[: req.max_chars], truncated=truncated,
            missing_facts=missing, links=links, screenshot=screenshot,
            unchanged_ref=req.known_ref if status == "complete" and digest == req.known_hash else "",
            observation=Observation(
                req.url, final_url, title, http, retrieved_at or _now(), engine, reason,
                result.elapsed_ms, truncated, digest, len(snapshot), passage, start, stop,
            ),
        )


async def _judge(
    read: _Read, engine: str, html: str, http: int | None, final_url: str, *, cut: bool = False,
    screenshot: bytes | None = None, retrieved_at: str = "", light: bool = False, pending: bool = False,
) -> ReadResult | None:
    """A terminal result for this candidate, or None when a stronger reader is worth trying."""
    page = await asyncio.to_thread(assess_html, html, read.request.facts, rendered=engine != "httpx"
    )
    # The light engine can stop at a splash screen while a banner or advert supplies the text.
    # Only its pages are held to this: they were a script shell a moment ago.
    # No page counts as complete while its data is still arriving, whichever engine read it.
    splash = page.parsed.busy and len(page.own_text) < _BUSY_MAX_TEXT
    if page.reason == "content_ready" and (pending or (light and splash)):
        page = dataclasses.replace(page, verdict="shell", reason="loading_marker")
    if page.verdict == "blocked":
        return read.end("blocked", page.reason, final_url=final_url, http=http, engine=engine)
    if page.verdict == "complete":
        snapshot = await asyncio.to_thread(_snapshot_text, html, read.request.mode)
        status, reason = ("partial", "oversized") if cut else ("complete", page.reason)
        return read.deliver(
            status, reason, engine, snapshot, page.title, http, final_url, page=page, cut=cut,
            screenshot=screenshot, retrieved_at=retrieved_at,
        )
    read.keep(engine, page, html, http, final_url)
    return None


async def _checked_final(url: str, policy: SsrfPolicy) -> bool:
    try:
        await asyncio.to_thread(check_url, url, policy)
        return True
    except (OSError, ValueError):
        return False


async def _light_stage(read: _Read, url: str) -> ReadResult | None:
    engine = _light_engine()
    if engine is None or urllib.parse.urlsplit(url).hostname in read.policy.allowed_domains:
        return None  # not configured, or an allowlisted host the engine's policy cannot express
    from navig.browser.light_engine import ENGINE_FAULTS, LightEngineError  # noqa: PLC0415

    started = time.monotonic()
    try:
        async with _slot(_LIGHT_SLOT, read.budget) as waited:
            read.queue_ms += waited
            started = time.monotonic()
            if not _light_health.allow_request():
                read.tried(engine.name, "bypassed", started)
                return None
            shot = await _run_light(
                engine, url, read.policy, read.budget.left(_LIGHT_TIMEOUT),
                _STUCK if read.request.allow_browser else 0.0,
            )
            _light_health.record_success()
    except asyncio.TimeoutError:
        read.tried(engine.name, "queue_timeout", started)
        return None
    except LightEngineError as exc:
        read.tried(engine.name, exc.code, started)
        if exc.code in ENGINE_FAULTS:
            _light_health.record_failure()
        else:
            _light_health.record_success()  # the engine worked; the page or the setup did not
        if exc.code == "policy_denied":
            return read.end("blocked", "policy_blocked", engine=engine.name)
        return None
    except Exception as exc:  # noqa: BLE001 - an adapter bug must not lose the page
        logger.warning("light engine raised %s", type(exc).__name__)
        _light_health.record_failure()
        read.tried(engine.name, "crashed", started)
        return None
    if not await _checked_final(shot.final_url, read.policy):
        read.tried(shot.engine, "unverified_url", started, shot.bytes_out)
        return None
    ended = _http_verdict(shot.status)
    result = read.end(*ended, final_url=shot.final_url, http=shot.status, engine=shot.engine) if (
        ended) else await _judge(
            read, shot.engine, shot.html, shot.status, shot.final_url, light=True,
            pending=getattr(shot, "pending", False))
    outcome = result.status if result else "insufficient"
    read.tried(shot.engine, outcome, started, shot.bytes_out)
    return dataclasses.replace(result, attempts=tuple(read.attempts)) if result else None


async def _browser_stage(read: _Read, url: str) -> ReadResult | None:
    started = time.monotonic()
    try:
        async with _slot(_BROWSER_SLOT, read.budget) as waited:
            read.queue_ms += waited
            started = time.monotonic()
            limit = read.budget.left(_BROWSER_TIMEOUT)
            page = await asyncio.wait_for(
                _run_browser(url, read.policy, limit, read.request.want_screenshot), limit
            )
    except asyncio.TimeoutError:
        read.tried("playwright", "timeout", started)
        return None
    except ImportError:
        read.tried("playwright", "unavailable", started)
        return None
    except Exception as exc:  # noqa: BLE001 - browser missing, crashed, or the site failed
        logger.warning("browser read failed: %s", type(exc).__name__)
        read.tried("playwright", "failed", started)
        return None
    if not page.final_url.startswith(("http://", "https://")) or not await _checked_final(
        page.final_url, read.policy
    ):
        denied = page.denied > 0
        read.tried("playwright", "policy_denied" if denied else "unverified_url", started)
        return read.end("blocked", "policy_blocked", engine="playwright") if denied else None
    ended = _http_verdict(page.status)
    result = read.end(
        *ended, final_url=page.final_url, http=page.status, engine="playwright"
    ) if ended else await _judge(
        read, "playwright", page.html[:_MAX_BYTES], page.status, page.final_url,
        cut=len(page.html) > _MAX_BYTES, screenshot=page.screenshot, pending=page.pending,
    )
    read.tried("playwright", result.status if result else "insufficient", started, page.bytes_in)
    return dataclasses.replace(result, attempts=tuple(read.attempts)) if result else None


async def _read(read: _Read, on_status: StatusFn | None) -> ReadResult:
    req, started = read.request, time.monotonic()
    fetched = req.prior
    try:
        if fetched is not None:
            if fetched.url != req.url or not await _checked_final(fetched.final_url, read.policy):
                return read.end("blocked", "policy_blocked")
        else:
            fetched = await asyncio.wait_for(
                _http_get(req.url, read.policy), read.budget.left(_HTTP_TIMEOUT)
            )
        fetched = await asyncio.wait_for(
            _follow_refresh(fetched, read.policy), read.budget.left(_HTTP_TIMEOUT)
        )
    except SsrfBlockedError:
        read.tried("httpx", "policy_denied", started)
        return read.end("blocked", "policy_blocked")
    except _HttpFailure as exc:
        read.tried("httpx", exc.reason, started)
        return read.end("failed", exc.reason)
    except asyncio.TimeoutError:
        read.tried("httpx", "timeout", started)
        return read.end("failed", "timeout")
    except ValueError:
        read.tried("httpx", "invalid_url", started)
        return read.end("failed", "invalid_url")
    except socket.gaierror:
        read.tried("httpx", "unknown_host", started)
        return read.end("failed", "unknown_host")
    except Exception as exc:  # noqa: BLE001 - TLS, connection: all "could not reach it"
        timed_out = "Timeout" in type(exc).__name__
        read.tried("httpx", type(exc).__name__, started)
        return read.end("failed", "timeout" if timed_out else "network_error")

    read.tried("httpx" if req.prior is None else "prior", str(fetched.status), started,
               fetched.bytes_in)
    ended = _http_verdict(fetched.status)
    if ended:
        return read.end(*ended, final_url=fetched.final_url, http=fetched.status)
    if fetched.raw:
        return await _read_pdf(read, fetched)
    ctype = fetched.content_type
    if ctype not in _HTML:
        if not (ctype.startswith("text/") or ctype.endswith(("json", "xml"))):
            return read.end("failed", "not_text", final_url=fetched.final_url, http=fetched.status)
        return read.deliver(
            "partial" if fetched.truncated else "complete",
            "oversized" if fetched.truncated else "plain_text", "httpx", fetched.text, "",
            fetched.status, fetched.final_url, cut=fetched.truncated,
            retrieved_at=fetched.retrieved_at,
        )
    result = await _judge(
        read, "httpx", fetched.text, fetched.status, fetched.final_url, cut=fetched.truncated,
        retrieved_at=fetched.retrieved_at,
    )
    if result is not None:
        return result

    # A script shell. One light attempt, then one browser attempt, inside what is left.
    assert read.best is not None  # noqa: S101 - _judge kept this candidate
    if read.best[2].reason in SHELL_REASONS and read.best[2].verdict == "shell" and _public(req.url):
        if on_status is not None:
            await on_status("Reading dynamic content…")
        for stage, allowed in ((_light_stage, True), (_browser_stage, req.allow_browser)):
            if allowed and read.budget.left() > 1.0:
                result = await stage(read, fetched.final_url)
                if result is not None:
                    return result

    size, engine, page, html, http, final_url = read.best
    if size < 40:
        return read.end("failed", page.reason, final_url=final_url, http=http, engine=engine)
    snapshot = await asyncio.to_thread(_snapshot_text, html, req.mode)
    return read.deliver(
        "partial", page.reason, engine, snapshot, page.title, http, final_url, page=page
    )


def _public(url: str) -> bool:
    """No credentials in the URL: such a read is never rendered, cached or shared."""
    try:
        parts = urllib.parse.urlsplit(url)
        return not (parts.username or parts.password)
    except ValueError:
        return False


# Identical concurrent public reads share one run. Followers wait on their own future, so one
# caller cancelling never disturbs another, and anything but a complete result is not shared.
_flight_lock = threading.Lock()
_flights: dict[str, list[concurrent.futures.Future[ReadResult | None]]] = {}


async def _coalesced(
    key: str, budget: _Budget, run: Callable[[], Awaitable[ReadResult]]
) -> ReadResult:
    waiter: concurrent.futures.Future[ReadResult | None] | None = None
    with _flight_lock:
        if key in _flights:
            waiter = concurrent.futures.Future()
            _flights[key].append(waiter)
        else:
            _flights[key] = []
    if waiter is not None:
        try:
            shared = await asyncio.wait_for(asyncio.wrap_future(waiter), budget.left())
        except asyncio.TimeoutError:
            shared = None
        return shared if shared is not None else await run()
    result: ReadResult | None = None
    try:
        result = await run()
        return result
    finally:
        with _flight_lock:
            followers = _flights.pop(key)
        for follower in followers:
            if follower.set_running_or_notify_cancel():
                follower.set_result(result if result is not None and result.ok else None)


async def read_page(request: ReadRequest, on_status: StatusFn | None = None) -> ReadResult:
    """Read one page within ``request.deadline_s``. Raises only ``CancelledError``."""
    from navig.tools import web  # noqa: PLC0415 - the existing in-memory page cache

    policy = request.policy or policy_from_config()
    budget = _Budget(request.deadline_s)
    request = dataclasses.replace(request, url=urllib.parse.urldefrag(request.url)[0])
    read = _Read(request, policy, budget)

    # Everything that can change the answer is in the key, so a caller without browser rights is
    # never handed another caller's browser-made result, nor one made under another policy.
    shareable = _public(request.url) and request.prior is None and not request.want_screenshot
    scope = dataclasses.replace(request, policy=policy, known_hash="", known_ref="", deadline_s=0,
                                use_cache=True)
    key = web._cache_key(repr(scope), kind="adaptive", engine=str(_settings().get("engine_path")))

    async def run() -> ReadResult:
        return await _read(read, on_status)

    result: ReadResult | None = None
    if shareable and request.use_cache:
        hit = web._get_cached(web._fetch_cache, key)
        if hit is not None and await _checked_final(request.url, policy) and await _checked_final(
            hit.final_url, policy
        ):
            result = dataclasses.replace(hit, cached=True, attempts=(), queue_ms=0.0,
                                         elapsed_ms=round(budget.elapsed_ms(), 1))
    if result is None:
        result = await (_coalesced(key, budget, run) if shareable else run())
        if shareable and result.ok and not result.cached:
            web._set_cached(web._fetch_cache, key,
                            dataclasses.replace(result, unchanged_ref=""), _CACHE_MINUTES)
    if result.ok and result.observation is not None and request.known_hash:
        same = result.observation.content_sha256 == request.known_hash
        result = dataclasses.replace(result, unchanged_ref=request.known_ref if same else "")
    logger.info(
        "web read %s: %s/%s via %s, %.0f ms, queue %.0f ms, %d bytes, cache %s, route %s",
        redact_url(request.url), result.status, result.reason, result.engine, result.elapsed_ms,
        result.queue_ms, sum(a.bytes_in for a in result.attempts), "hit" if result.cached else "miss",
        " > ".join(f"{a.engine}:{a.outcome}" for a in result.attempts) or "-",
    )
    return result


def read_page_sync(request: ReadRequest) -> ReadResult:
    """``read_page`` for synchronous callers, also from inside a running event loop.

    It runs in its own thread and ends at its own deadline, so the wait is bounded.
    """
    with concurrent.futures.ThreadPoolExecutor(1, "navig-web-read") as pool:
        return pool.submit(lambda: asyncio.run(read_page(request))).result()


def fetch(
    url: str, *, extract_mode: str = "markdown", max_chars: int = 50_000, timeout_seconds: int = 30
) -> WebFetchResult:
    """``web_fetch`` through this reader when it is on, without browser rights.

    A partial read is not a success: its text comes with ``error`` saying what is missing.
    """
    from navig.tools import web  # noqa: PLC0415

    if not adaptive_enabled():
        return web.web_fetch(url=url, extract_mode=extract_mode, max_chars=max_chars,
                             timeout_seconds=timeout_seconds)
    read = read_page_sync(ReadRequest(
        url=url if "://" in url else "https://" + url,
        mode="markdown" if extract_mode == "markdown" else "text",
        max_chars=max_chars, deadline_s=float(timeout_seconds),
    ))
    return web.WebFetchResult(
        success=read.ok, text=read.content, title=read.title or None,
        final_url=read.final_url or None, status_code=read.http_status,
        error=None if read.ok else failure_text(dataclasses.replace(read, content="")),
        truncated=read.truncated, cached=read.cached,
    )


def tool_output(result: ReadResult) -> dict[str, Any]:
    """Optional keys the web tools add beside their existing ones."""
    extra: dict[str, Any] = {"read_status": result.status, "read_reason": result.reason}
    if result.truncated:
        extra["truncated"] = True
    seen = result.observation
    if seen is not None:
        extra["evidence"] = {
            "final_url": seen.final_url, "title": seen.title, "retrieved_at": seen.retrieved_at,
            "engine": seen.engine, "sha256": seen.content_sha256,
        }
    return extra


def failure_text(result: ReadResult) -> str:
    """Error text for a tool result. Partial page text rides along, labelled as unverified."""
    text = result.explain()
    if result.http_status is not None and result.http_status >= 400:
        text += f" (HTTP {result.http_status})"
    if result.status == "partial" and result.content:
        text += f"\nUnverified partial text:\n{result.content[:2000]}"
    return text
