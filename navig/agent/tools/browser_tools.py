"""``browser_tool`` — a single, batchable CLI-like browser tool for the agent.

Ported from the navig-os agent browser UX (``session-tools-core`` +
``browser-pane-manager.ts``) onto navig-core's Playwright ``BrowserController``,
so core is the one canonical browser engine (Telegram + CLI consume it; navig-os
will delegate to it later).

The agent drives it with one ``command`` argument — a string (``;``-batchable) or
an array (one command, whitespace/semicolons preserved in args):

    navigate <url> | open <url>     go to a page
    back | forward | reload         history
    snapshot                        a11y tree with @eN refs (do this before click/fill)
    click @eN | click-at <x> <y>    click a ref, or raw pixel coords
    fill @eN <value>                type into a ref (the value is never echoed back)
    fill @eN vault://web/<site>/<user>#password     type a saved secret, on its own site only
    login                           sign in with the login saved for this site
    select @eN <option>             choose in a dropdown
    check @eN | uncheck @eN         tick or untick
    press [@eN] <key>               press a key (Enter, Tab, Escape, ArrowDown, …)
    upload @eN <file>               attach a file from the goal's folder
    download @eN | download <url>   save a file (into the goal's folder)
    bookmark [note]                 save this page to the operator's bookmarks
    wait <ms> | wait <text>         wait for time, or for text to appear
    evaluate <js>                   run JS, return its value
    screenshot                      full-viewport JPEG (returned to the chat)
    screenshot-region <x> <y> <w> <h> | --ref @eN | --selector <css> [--padding N]
    extract | content               readable page text
    close                           end the browser session

Batches stop after a navigation-class command (navigate/open/back/forward/reload/
click/click-at) since page state changes — re-``snapshot`` after. Screenshots are
attached to the result and surfaced to Telegram automatically.

Inside a mission nobody is watching, so the click that pays, orders, sends, publishes,
deletes or hands in a form is not made: it is written down for the operator
(``browser_gate`` decides which click that is, ``missions.web_actions`` holds it), and
made once after they approve exactly that one.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from navig.agent.tools.browser_session import (
    _close,
    get_or_open,
    run_on_browser_loop,
    save_state,
)
from navig.tools.registry import BaseTool, StatusCallback, ToolResult

logger = logging.getLogger(__name__)

_MAX_BATCH = 12
_PER_CMD_TIMEOUT = 30.0
_MAX_TEXT = 6_000

# Commands after which the rest of a batch is skipped (page state changed).
_NAV_CLASS = frozenset({"navigate", "open", "back", "forward", "reload", "click", "click-at"})
_VALID = _NAV_CLASS | {
    "snapshot", "fill", "evaluate", "screenshot", "screenshot-region",
    "extract", "content", "close",
    "select", "check", "uncheck", "press", "upload", "download", "bookmark", "wait", "login",
}
#: Verbs that may take longer than the default (a file, a sign-in with redirects).
_VERB_TIMEOUTS = {"download": 75.0, "login": 60.0, "upload": 60.0}
_MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
_MAX_WAIT_MS = 15_000
#: Keys that only move around a page. Any other key can set something off.
_MOVING_KEYS = frozenset({
    "escape", "tab", "shift+tab", "arrowup", "arrowdown", "arrowleft", "arrowright",
    "pageup", "pagedown", "home", "end", "backspace",
})
_ACTIVATING_KEYS = frozenset({"enter", "numpadenter", "space", " "})


@dataclass(frozen=True)
class MissionGate:
    """The mission this browser works for. Its presence is what turns the last-click gate on."""

    goal_id: str = ""
    folder: str | None = None


# ── Parsing (pure, no browser) ──────────────────────────────────────────────


@dataclass
class ParsedCommand:
    verb: str
    rest: str = ""              # everything after the verb (for values/js)
    argv: list[str] = field(default_factory=list)  # rest.split()


def parse_commands(command: Any) -> list[ParsedCommand]:
    """Parse the ``command`` arg into a list of ParsedCommand.

    - list  → ONE command (argv preserved verbatim; no ``;`` splitting)
    - str   → split on top-level ``;`` into a batch of commands
    """
    if isinstance(command, list):
        parts = [str(x) for x in command]
        if not parts:
            return []
        verb = parts[0].strip().lower()
        argv = parts[1:]
        return [ParsedCommand(verb=verb, rest=" ".join(argv), argv=argv)]

    text = str(command or "").strip()
    out: list[ParsedCommand] = []
    for chunk in text.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        bits = chunk.split(None, 1)
        verb = bits[0].strip().lower()
        rest = bits[1].strip() if len(bits) > 1 else ""
        out.append(ParsedCommand(verb=verb, rest=rest, argv=rest.split()))
    return out


def _ref_id(token: str) -> int | None:
    """'@e12' / 'e12' / '12' → 12; else None."""
    m = re.fullmatch(r"@?e?(\d+)", token.strip(), re.IGNORECASE)
    return int(m.group(1)) if m else None


def _relabel_refs(annotated: str) -> str:
    """Rewrite the controller's leading ``[N]`` ref markers to the ``@eN`` form."""
    # Playwright's own listing starts each line with "- ".
    return re.sub(r"(?m)^(\s*(?:- )?)\[(\d+)\]", r"\1@e\2", annotated)


# ── Execution (runs ON the browser loop) ────────────────────────────────────


@dataclass
class _CmdResult:
    text: str
    screenshot: bytes | None = None
    url: str | None = None
    mutated: bool = False
    stop_batch: bool = False


def _safe_mode_blocks(action: str) -> str | None:
    """A refusal for *action* while the `navig do` safe-mode gate is on, else None.

    For the verbs the label check cannot vet (raw coordinates, arbitrary JS): there is
    no button text to judge, so under the gate they are refused outright.
    """
    from navig.browser import safe_mode

    if not safe_mode.is_active():
        return None
    return (
        f"BLOCKED ({safe_mode.get_level()} mode): `{action}` cannot be checked for an "
        f"outward action (send/submit/publish/pay/delete). Use `snapshot` + `click @eN`, "
        f"or the user must re-run with --yes to allow it. Do not attempt to bypass this."
    )


async def _grab_screenshot(ctrl: Any) -> bytes | None:
    try:
        return base64.b64decode(await ctrl.screenshot_base64(quality=60))
    except Exception as exc:  # noqa: BLE001
        logger.debug("[browser] screenshot failed: %s", exc)
        return None


def _local_page_url(raw: str, root: str | None) -> str | None:
    """``file://`` URL for *raw* when it names a file inside *root* (a goal's folder).

    A goal that built a page has to be able to look at it. A file inside its own folder
    makes no network request, so this opens it without touching the SSRF policy; a path
    outside the folder, or its browser profile, is not opened this way.
    """
    if not root:
        return None
    from pathlib import Path  # noqa: PLC0415
    from urllib.parse import unquote, urlsplit  # noqa: PLC0415

    text = raw.strip()
    if text.lower().startswith("file://"):
        text = unquote(urlsplit(text).path)
        if len(text) > 2 and text[0] == "/" and text[2] == ":":  # /C:/… on Windows
            text = text[1:]
    elif "://" in text:
        return None
    try:
        base = Path(root).resolve()
        target = (base / text).resolve()
    except OSError:
        return None
    if base not in target.parents or not target.is_file():
        return None
    if target.relative_to(base).parts[0] in (".browser", ".navig-goal"):
        return None
    return target.as_uri()


async def _refused_address(url: str) -> str | None:
    """Why *url* may not be opened (the SSRF policy), or None. DNS blocks, so off the loop."""
    import asyncio  # noqa: PLC0415

    from navig.net.ssrf import (  # noqa: PLC0415
        SsrfBlockedError,
        check_url,
        policy_from_config,
    )

    try:
        await asyncio.to_thread(check_url, url, policy_from_config())
    except SsrfBlockedError as exc:
        return f"blocked by SSRF policy: {exc}"
    except ValueError as exc:
        return f"invalid url — {exc}"
    return None


def _locate(ctrl: Any, sess: Any, ref: int) -> Any:
    """The element behind ``@eN``: same role, same name, and — when a page repeats a name —
    the same position. ``None`` for a ref the last snapshot did not list."""
    node = (sess.ref_map or {}).get(ref)
    role = str((node or {}).get("role") or "").strip()
    if not role:
        return None
    name = str(node.get("name") or "").strip()
    # Without a name the browser matches the named ones too, so the position counts them.
    twins = [
        r for r, n in sorted(sess.ref_map.items())
        if str(n.get("role") or "").strip() == role and (not name or str(n.get("name") or "").strip() == name)
    ]
    found = ctrl._page.get_by_role(role, name=name, exact=True) if name else ctrl._page.get_by_role(role)
    return found.nth(twins.index(ref))


def _on_local_page(ctrl: Any) -> bool:
    """True on a ``file://`` page: the goal's own work, where no click leaves the machine."""
    return str(getattr(ctrl._page, "url", "") or "").startswith("file://")


async def _ask_operator(ctrl: Any, gate: MissionGate, facts: dict, kind: str, *, enter: bool) -> str | None:
    """Settle a last click. ``None`` = the operator approved exactly this one, press it now."""
    import asyncio  # noqa: PLC0415

    from navig.agent.tools.browser_gate import UNREADABLE, describe  # noqa: PLC0415
    from navig.missions import web_actions  # noqa: PLC0415

    if kind == UNREADABLE:
        return (
            "REFUSED: this control has no readable label, so nobody can tell what it does. Use a "
            "labelled control, or report what is needed under Needs you. Do not try another way."
        )
    click = describe(facts, kind, enter=enter)
    what = f"{kind} on {click.site}: “{click.label}”" + (f" · {click.amount}" if click.amount else "")
    if not gate.goal_id:
        return f"REFUSED: a mission does not {kind} on its own ({what}). Report it as a next step instead."
    try:
        if await asyncio.to_thread(web_actions.take_approved, gate.goal_id, click.fingerprint):
            return None
        shot = await _grab_screenshot(ctrl)
        saved = _save_goal_screenshot(gate.folder, shot) if shot else None
        row, new = await asyncio.to_thread(
            lambda: web_actions.request(gate.goal_id, click, screenshot=saved or "")
        )
    except Exception as exc:  # noqa: BLE001 — an unusable store means nobody was asked: do not click
        logger.warning("[browser] the last click could not be put to the operator: %s", exc)
        return f"REFUSED: {what} needs the operator, and the question could not be saved ({exc}). Report it."
    if row.get("state") == web_actions.DECLINED:
        return f"REFUSED: the operator declined this before ({what}). Do not try it again."
    if not new:
        return f"WAITING: the operator already has a card for this ({what}). Carry on with something else."
    return (
        f"STOPPED before the last click — {what}. Nothing was pressed. The operator gets a card with the "
        "values and a screenshot; when they approve, a cycle fills the form again and presses it. "
        "Do not press it another way. Carry on with other work."
    )


async def _activate(sess: Any, cmd: ParsedCommand, ref: int, gate: MissionGate, key: str = "") -> _CmdResult:
    """Click (or press *key* on) a ref inside a mission, stopping before a last click."""
    from navig.agent.tools.browser_gate import DELETE, FACTS_JS, classify  # noqa: PLC0415

    ctrl = sess.controller
    loc = _locate(ctrl, sess, ref)
    if loc is None:
        return _CmdResult(f"{cmd.verb}: no element with ref @e{ref} — run `snapshot` again")
    # One handle for judging and pressing, so what is pressed is what was judged.
    handle = await loc.element_handle(timeout=5000)
    approved = False
    if not _on_local_page(ctrl):
        facts = await handle.evaluate(FACTS_JS)
        enter = key.lower() in ("enter", "numpadenter")
        name = str((sess.ref_map.get(ref) or {}).get("name") or "")
        kind = classify(facts, node_name=name, enter=enter)
        href = str(facts.get("href") or "")
        if href and kind != DELETE and (kind or facts.get("newTab")):
            # A link only goes somewhere ("Unsubscribe" and "Delete" links do more: those ask). Opening its address does that, and nothing a
            # script hung on it; a new tab would leave this session on the old page.
            refused = await _refused_address(href)
            if refused:
                return _CmdResult(f"{cmd.verb}: {refused}")
            info = await ctrl.navigate(href)
            return _CmdResult(
                f"opened the link → {info.get('url')} · {info.get('title')!r}",
                url=info.get("url"), mutated=True, stop_batch=True,
            )
        if kind:
            answer = await _ask_operator(ctrl, gate, facts, kind, enter=enter)
            if answer:
                return _CmdResult(answer, stop_batch=True)
            approved = True

    async def _accept(dialog: Any) -> None:
        await dialog.accept()

    if approved:
        # "Are you sure?" is part of the click the operator approved.
        ctrl._page.once("dialog", _accept)
    try:
        if key:
            await handle.press(key, timeout=5000)
        else:
            await handle.click(timeout=5000)
        if approved:
            await ctrl.wait_for_stable()
    finally:
        if approved:
            try:
                ctrl._page.remove_listener("dialog", _accept)
            except Exception:  # noqa: BLE001 — already used: once() removed it
                logger.debug("[browser] dialog listener was already gone")
    done = f"pressed {key} on @e{ref}" if key else f"clicked @e{ref}"
    if approved:
        done += " — the operator approved this click; it is used up. Check the page says it worked."
    return _CmdResult(done, mutated=True, stop_batch=True)


async def _fill_value(sess: Any, value: str) -> tuple[str, str, bool]:
    """``(text to type, error, secret)`` for a ``fill`` value; resolves ``vault://`` logins.

    Only a saved website login has a site of its own, so only that can be typed into a
    page, and only on that site over https. An API token has none: it is refused.
    """
    if not value.startswith("vault://"):
        return value, "", False
    import asyncio  # noqa: PLC0415

    from navig.browser.origin_match import credential_matches  # noqa: PLC0415

    ref, _, wanted = value.partition("#")
    parts = ref[len("vault://"):].strip("/").split("/")
    if len(parts) != 3 or parts[0] != "web":  # navig_vault.logins.LOGIN_PROVIDER
        return "", "only a saved website login can be typed (vault://web/<site>/<user>#password)", False
    page_url = str(getattr(sess.controller._page, "url", "") or "")
    if not credential_matches(page_url, parts[1]):
        return "", f"this login belongs to {parts[1]}, not to the page that is open — not typed", False

    def _read() -> str:
        from navig_vault.logins import get_login  # noqa: PLC0415

        login = get_login(parts[1], parts[2])
        if login is None:
            return ""
        if wanted == "username":
            return str(login.username or "")
        if wanted == "totp":
            from navig_vault.totp import totp_now  # noqa: PLC0415

            return str(totp_now(login.totp_secret)) if login.totp_secret else ""
        return str(login.password or "") if wanted in ("", "password") else ""

    text = await asyncio.to_thread(_read)
    return (text, "", True) if text else ("", f"nothing is saved at {value}", False)


def _allowed_folder(root: str | None) -> Any:
    """Where files may come from and go to: the goal's folder, else navig's downloads folder."""
    from pathlib import Path  # noqa: PLC0415

    if root:
        return Path(root)
    from navig.platform import paths  # noqa: PLC0415

    return paths.config_dir() / "downloads"


def _keep_download(folder: Any, name: str, data: bytes) -> str:
    from navig.browser.cdp_actions import _safe_download_name, _unique_path  # noqa: PLC0415

    folder.mkdir(parents=True, exist_ok=True)
    target = _unique_path(folder, _safe_download_name(name))
    target.write_bytes(data)
    return str(target)


async def _fetch_file(ctrl: Any, url: str) -> tuple[str, bytes] | str | None:
    """*url* fetched with the browser's cookies: ``(name, bytes)``, an error, or ``None`` for a web page.

    Every hop is checked: this request does not pass the page's own route guard.
    """
    import re as _re  # noqa: PLC0415
    from urllib.parse import unquote, urljoin, urlsplit  # noqa: PLC0415

    for _hop in range(6):
        refused = await _refused_address(url)
        if refused:
            return refused
        resp = await ctrl._context.request.get(url, max_redirects=0, timeout=60_000)
        headers = resp.headers
        if 300 <= resp.status < 400 and headers.get("location"):
            url = urljoin(url, headers["location"])
            continue
        if resp.status >= 400:
            return f"the site answered HTTP {resp.status}"
        given = headers.get("content-disposition", "")
        if "text/html" in headers.get("content-type", "") and "attachment" not in given.lower():
            return None
        if int(headers.get("content-length") or 0) > _MAX_DOWNLOAD_BYTES:
            return "the file is over the 100 MB limit"
        data = await resp.body()
        if len(data) > _MAX_DOWNLOAD_BYTES:
            return "the file is over the 100 MB limit"
        named = _re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", given, _re.IGNORECASE)
        return unquote(named.group(1) if named else urlsplit(url).path.rsplit("/", 1)[-1]), data
    return "too many redirects"


async def _download(sess: Any, cmd: ParsedCommand, root: str | None, gate: MissionGate | None) -> _CmdResult:
    from pathlib import Path  # noqa: PLC0415

    ctrl = sess.controller
    folder = _allowed_folder(root)
    if root:
        folder = folder / "downloads"
    target = cmd.argv[0] if cmd.argv else ""
    ref = _ref_id(target) if target else None
    if not target:
        return _CmdResult("download: expected `download @eN` or `download <url>`")
    url = ""
    if ref is None:
        url = target if target.startswith(("http://", "https://")) else "https://" + target
    else:
        loc = _locate(ctrl, sess, ref)
        if loc is None:
            return _CmdResult(f"download: no element with ref @e{ref} — run `snapshot` again")
        href = str(await loc.evaluate("(e) => { const a = e.closest('a[href]'); return a ? a.href : ''; }") or "")
        url = href if href.startswith(("http://", "https://")) else ""
    if url:
        got = await _fetch_file(ctrl, url)
        if isinstance(got, tuple):
            saved = _keep_download(folder, *got)
            return _CmdResult(f"downloaded {Path(saved).name} ({len(got[1])} bytes) → {saved}")
        if isinstance(got, str):
            return _CmdResult(f"download: {got}")
        if ref is None:
            return _CmdResult("download: that address is a web page, not a file — `navigate` to it instead")
    page = ctrl._page
    pressed: _CmdResult | None = None
    try:
        async with page.expect_download(timeout=30_000) as waiting:
            if gate is not None:
                pressed = await _activate(sess, cmd, ref, gate)  # type: ignore[arg-type]
                if not pressed.mutated:
                    raise _NotPressed
            else:
                await loc.click(timeout=5000)
        started = await waiting.value
    except _NotPressed:
        return pressed or _CmdResult("download: not started")
    except Exception as exc:  # noqa: BLE001 — a page that starts no download is a result
        if type(exc).__name__ == "TimeoutError":
            return _CmdResult("download: the click started no download within 30 s", mutated=True, stop_batch=True)
        raise
    failure = await started.failure()
    if failure:
        return _CmdResult(f"download: the browser reported {failure}")
    path = Path(await started.path())
    if path.stat().st_size > _MAX_DOWNLOAD_BYTES:
        return _CmdResult("download: the file is over the 100 MB limit")
    saved = _keep_download(folder, started.suggested_filename, path.read_bytes())
    return _CmdResult(f"downloaded {Path(saved).name} ({path.stat().st_size} bytes) → {saved}", mutated=True)


class _NotPressed(Exception):
    """The click that should have started a download was stopped or refused."""


async def _upload(sess: Any, cmd: ParsedCommand, root: str | None, gate: MissionGate | None) -> _CmdResult:
    from pathlib import Path  # noqa: PLC0415

    ref = _ref_id(cmd.argv[0]) if cmd.argv else None
    raw = cmd.rest.split(None, 1)[1].strip() if len(cmd.rest.split(None, 1)) > 1 else ""
    if ref is None or not raw:
        return _CmdResult("upload: expected `upload @eN <file in your folder>`")
    base = _allowed_folder(root).resolve()
    try:
        path = (base / Path(raw).expanduser()).resolve()
    except OSError:
        path = base
    hidden = base in path.parents and path.relative_to(base).parts[0] in (".browser", ".navig-goal")
    if base not in path.parents or hidden or not path.is_file():
        return _CmdResult(f"upload: only a file inside {base} can be attached, and {raw!r} is not one")
    loc = _locate(sess.controller, sess, ref)
    if loc is None:
        return _CmdResult(f"upload: no element with ref @e{ref} — run `snapshot` again")
    if await loc.evaluate("(e) => e.tagName === 'INPUT' && e.type === 'file'"):
        await loc.set_input_files(str(path))
    else:
        async with sess.controller._page.expect_file_chooser(timeout=10_000) as waiting:
            if gate is not None:
                pressed = await _activate(sess, cmd, ref, gate)
                if not pressed.mutated:
                    return pressed
            else:
                await loc.click(timeout=5000)
        await (await waiting.value).set_files(str(path))
    return _CmdResult(f"attached {path.name} ({path.stat().st_size} bytes)", mutated=True)


def _bookmark(url: str, title: str, note: str) -> str:
    """Save *url* to the operator's bookmarks (never twice)."""
    try:
        from navig_bookmarks.store import BookmarkStore, default_db_path  # noqa: PLC0415
    except ImportError:
        return "bookmark: the bookmarks plugin is not installed here"
    store = BookmarkStore(default_db_path())
    known = store.find_duplicate(url)
    if known:
        return f"already in the bookmarks (id {known.id})"
    saved = store.add(url, title=title or None, notes=note or None, tags=("navig-goal",), tag_source="ai")
    return f"bookmarked as {saved}: {title or url}"


async def _press(sess: Any, cmd: ParsedCommand, gate: MissionGate | None) -> _CmdResult:
    ctrl = sess.controller
    ref = _ref_id(cmd.argv[0]) if cmd.argv and cmd.argv[0].startswith("@") else None
    combo = (cmd.argv[1] if ref is not None and len(cmd.argv) > 1 else cmd.argv[0] if cmd.argv and ref is None else "")
    if not combo:
        return _CmdResult("press: expected `press [@eN] <key>`, e.g. `press @e3 Enter`")
    last = combo.lower().rsplit("+", 1)[-1] if combo != "+" else "+"
    moving = combo.lower() in _MOVING_KEYS
    if gate is not None and not moving and not _on_local_page(ctrl):
        if last not in _ACTIVATING_KEYS:
            return _CmdResult(
                f"press: {combo} can set off a shortcut nobody can check. Use Enter, Tab, Escape, the arrow "
                "keys, or `click` / `fill` / `select`."
            )
        if ref is None:
            return _CmdResult("press: say which element, e.g. `press @e3 Enter`")
        # Ctrl+Enter sends in many editors: judged as Enter, pressed as given.
        judged = "Enter" if last in ("enter", "numpadenter") else ""
        if judged and combo.lower() != "enter":
            return _CmdResult("press: use plain Enter, or `click` the button")
        return await _activate(sess, cmd, ref, gate, key=judged or "Space")
    if gate is None and not moving:
        blocked = _safe_mode_blocks(f"press {combo}")
        if blocked:
            return _CmdResult(blocked)
    if ref is not None:
        loc = _locate(ctrl, sess, ref)
        if loc is None:
            return _CmdResult(f"press: no element with ref @e{ref} — run `snapshot` again")
        await loc.press(combo, timeout=5000)
    else:
        await ctrl._page.keyboard.press(combo)
    return _CmdResult(f"pressed {combo}", mutated=True, stop_batch=not moving)


async def _run_one(
    sess: Any, cmd: ParsedCommand, root: str | None = None, gate: MissionGate | None = None
) -> _CmdResult:
    ctrl = sess.controller
    v = cmd.verb

    if v in ("navigate", "open"):
        if not cmd.argv:
            return _CmdResult("navigate: missing <url>")
        url = cmd.argv[0]
        local = _local_page_url(url, root)
        if local:
            info = await ctrl.navigate(local)
            return _CmdResult(
                f"opened local page → {info.get('url')} · {info.get('title')!r}",
                url=info.get("url"), mutated=True, stop_batch=True,
            )
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        # SSRF guard: refuse internal / link-local / private targets before the
        # browser ever connects. The agent can be steered here by injected page
        # content ("open http://169.254.169.254/…" / the local gateway), and
        # extract/evaluate would read the response back to the model. DNS resolution
        # is blocking, so run the check off the browser loop (as browser_fetch does).
        refused = await _refused_address(url)
        if refused:
            return _CmdResult(f"navigate {refused}" if refused.startswith("blocked") else f"navigate: {refused}")
        info = await ctrl.navigate(url)
        return _CmdResult(
            f"navigated → {info.get('url')} · {info.get('title')!r} (HTTP {info.get('status')})",
            url=info.get("url"), mutated=True, stop_batch=True,
        )

    if v == "back":
        await ctrl.go_back()
        return _CmdResult("went back", mutated=True, stop_batch=True)
    if v == "forward":
        await ctrl.go_forward()
        return _CmdResult("went forward", mutated=True, stop_batch=True)
    if v == "reload":
        await ctrl.reload()
        return _CmdResult("reloaded", mutated=True, stop_batch=True)

    if v == "snapshot":
        annotated, ref_map = await ctrl.get_a11y_snapshot_with_refs()
        sess.ref_map = ref_map or {}
        body = _relabel_refs(annotated or "").strip()
        if not body:
            return _CmdResult("snapshot: no a11y tree (canvas/PDF page?) — try screenshot")
        return _CmdResult("a11y snapshot (@eN = clickable refs):\n" + body[:_MAX_TEXT])

    if v == "click":
        if not cmd.argv or (ref := _ref_id(cmd.argv[0])) is None:
            return _CmdResult("click: expected a ref, e.g. `click @e12` (run `snapshot` first)")
        if not sess.ref_map:
            return _CmdResult("click: no refs yet — run `snapshot` before clicking")
        # Hard safe-mode gate (navig do without --yes): refuse outward-action clicks
        # (Send/Submit/Publish/Pay/Delete…) at the tool layer, not just via a prompt.
        _node = (sess.ref_map or {}).get(ref) or {}
        from navig.browser.safe_mode import blocked_reason
        _blocked = blocked_reason(f"{_node.get('name', '')} {_node.get('role', '')}")
        if _blocked:
            return _CmdResult(_blocked)
        if gate is not None:
            return await _activate(sess, cmd, ref, gate)
        res = await ctrl.click_by_ref(ref, sess.ref_map)
        if not res.get("ok"):
            hint = res.get("suggestion", "")
            return _CmdResult(f"click @e{ref} failed: {res.get('error')}{' — ' + hint if hint else ''}")
        return _CmdResult(f"clicked @e{ref}", mutated=True, stop_batch=True)

    if v == "click-at":
        if len(cmd.argv) < 2 or not cmd.argv[0].lstrip("-").isdigit():
            return _CmdResult("click-at: expected `<x> <y>` pixel coords")
        x, y = int(cmd.argv[0]), int(cmd.argv[1])
        # Safe mode vets a click by its target's label; raw coordinates have none, so
        # a click-at could land on Send/Pay unvetted. Refuse it while the gate is on.
        _blocked = _safe_mode_blocks(f"click-at ({x}, {y})")
        if _blocked:
            return _CmdResult(_blocked)
        if gate is not None and not _on_local_page(ctrl):
            return _CmdResult(_UNCHECKABLE.format(verb="click-at"))
        await ctrl._page.mouse.click(x, y)
        return _CmdResult(f"clicked at ({x}, {y})", mutated=True, stop_batch=True)

    if v == "fill":
        if not cmd.argv or (ref := _ref_id(cmd.argv[0])) is None:
            return _CmdResult("fill: expected `fill @eN <value>` (run `snapshot` first)")
        value = cmd.rest.split(None, 1)[1] if len(cmd.rest.split(None, 1)) > 1 else ""
        # The exact element: matching a part of the name typed "Nom" into "Prénom".
        loc = _locate(ctrl, sess, ref)
        if loc is None:
            return _CmdResult(f"fill: no element with ref @e{ref} — re-`snapshot`")
        value, problem, secret = await _fill_value(sess, value)
        if problem:
            return _CmdResult(f"fill: {problem}")
        await loc.fill(value)
        if secret:
            sess.secrets.add(value)
            await loc.evaluate("(e) => e.setAttribute('data-navig-vault', '')")
            return _CmdResult(f"filled @e{ref} from the vault", mutated=True)
        # Never the value: a password typed here went into the transcript, the audit log
        # and the next cycle's memory.
        return _CmdResult(f"filled @e{ref} ({len(value)} characters)", mutated=True)

    if v == "select":
        ref = _ref_id(cmd.argv[0]) if cmd.argv else None
        option = cmd.rest.split(None, 1)[1].strip() if len(cmd.rest.split(None, 1)) > 1 else ""
        loc = _locate(ctrl, sess, ref) if ref is not None else None
        if loc is None or not option:
            return _CmdResult("select: expected `select @eN <option>` for a ref of the last `snapshot`")
        if not await loc.evaluate("(e) => e.tagName === 'SELECT'"):
            return _CmdResult("select: not a plain dropdown — `click` it, `snapshot`, then `click` the option")
        options = await loc.evaluate("(e) => [...e.options].map((o) => [o.text.trim(), o.value])")
        chosen = next((val for text, val in options if text == option or val == option), None)
        if chosen is None:
            return _CmdResult(f"select: no option {option!r}. Options: {', '.join(t for t, _ in options[:40])}")
        await loc.select_option(value=chosen, timeout=5000)
        return _CmdResult(f"selected {option!r} in @e{ref}", mutated=True)

    if v in ("check", "uncheck"):
        ref = _ref_id(cmd.argv[0]) if cmd.argv else None
        loc = _locate(ctrl, sess, ref) if ref is not None else None
        if loc is None:
            return _CmdResult(f"{v}: expected `{v} @eN` for a ref of the last `snapshot`")
        if not await loc.evaluate("(e) => e.tagName === 'INPUT' && ['checkbox', 'radio'].includes(e.type)"):
            return _CmdResult(f"{v}: @e{ref} is not a plain checkbox — use `click @e{ref}`")
        await loc.set_checked(v == "check", timeout=5000)
        return _CmdResult(f"{v}ed @e{ref}", mutated=True)

    if v == "press":
        return await _press(sess, cmd, gate)
    if v == "download":
        return await _download(sess, cmd, root, gate)
    if v == "upload":
        return await _upload(sess, cmd, root, gate)

    if v == "wait":
        if cmd.rest.isdigit():
            ms = min(int(cmd.rest), _MAX_WAIT_MS)
            await ctrl._page.wait_for_timeout(ms)
            return _CmdResult(f"waited {ms} ms")
        if not cmd.rest:
            return _CmdResult("wait: expected `wait <ms>` or `wait <text>`")
        try:
            await ctrl._page.get_by_text(cmd.rest).first.wait_for(timeout=_MAX_WAIT_MS)
        except Exception as exc:  # noqa: BLE001 — not appearing is the answer
            if type(exc).__name__ != "TimeoutError":
                raise
            return _CmdResult(f"wait: {cmd.rest!r} did not appear within {_MAX_WAIT_MS // 1000} s")
        return _CmdResult(f"{cmd.rest!r} is on the page")

    if v == "bookmark":
        import asyncio  # noqa: PLC0415

        url = str(ctrl._page.url or "")
        if not url.startswith(("http://", "https://")):
            return _CmdResult("bookmark: open a web page first")
        return _CmdResult(await asyncio.to_thread(_bookmark, url, await ctrl._page.title(), cmd.rest))

    if v == "login":
        from navig.browser.autofill import auto_login  # noqa: PLC0415

        done = await auto_login(ctrl)
        status = str(done.get("status") or "error")
        detail = str(done.get("detail") or done.get("error") or "")
        return _CmdResult(
            f"login: {status}" + (f" — {detail}" if detail else "")
            + (" — ask the operator to save one: navig vault login add <site>" if status == "no_credential" else ""),
            mutated=status in ("logged_in", "filled", "session_restored"), stop_batch=True,
        )

    if v == "evaluate":
        if not cmd.rest:
            return _CmdResult("evaluate: missing <js>")
        # Arbitrary JS can submit a form or click any button (`form.submit()`), so it
        # gets past the label check entirely. Refused while the gate is on.
        _blocked = _safe_mode_blocks("evaluate")
        if _blocked:
            return _CmdResult(_blocked)
        if gate is not None and not _on_local_page(ctrl):
            return _CmdResult(_UNCHECKABLE.format(verb="evaluate"))
        val = await ctrl.evaluate(cmd.rest)
        return _CmdResult(f"evaluate → {str(val)[:1000]}")

    if v == "screenshot":
        sb = await _grab_screenshot(ctrl)
        return _CmdResult("screenshot captured" if sb else "screenshot failed", screenshot=sb)

    if v == "screenshot-region":
        clip = await _resolve_region(ctrl, sess, cmd.argv)
        if clip is None:
            return _CmdResult("screenshot-region: give `<x> <y> <w> <h>` or `--ref @eN` or `--selector <css>`")
        raw = await ctrl._page.screenshot(clip=clip, type="jpeg", quality=60)
        return _CmdResult("region screenshot captured", screenshot=raw)

    if v in ("extract", "content"):
        txt = ""
        try:
            txt = await ctrl.get_text()
        except Exception:  # noqa: BLE001
            txt = ""
        if not (txt or "").strip():
            txt = await ctrl.get_content()
        return _CmdResult((txt or "").strip()[:_MAX_TEXT] or "(empty page)")

    if v == "close":
        return _CmdResult("__close__")

    return _CmdResult(f"unknown command {v!r} — valid: {', '.join(sorted(_VALID))}")


async def _resolve_region(ctrl: Any, sess: Any, argv: list[str]) -> dict | None:
    pad = 0
    if "--padding" in argv:
        i = argv.index("--padding")
        if i + 1 < len(argv) and argv[i + 1].isdigit():
            pad = int(argv[i + 1])
    box: dict | None = None
    if "--ref" in argv:
        i = argv.index("--ref")
        ref = _ref_id(argv[i + 1]) if i + 1 < len(argv) else None
        node = (sess.ref_map or {}).get(ref) if ref is not None else None
        if node:
            role, name = (node.get("role") or "").strip(), (node.get("name") or "").strip()
            loc = ctrl._page.get_by_role(role, name=name) if (role and name) else ctrl._page.get_by_role(role)
            box = await loc.first.bounding_box()
    elif "--selector" in argv:
        i = argv.index("--selector")
        if i + 1 < len(argv):
            el = await ctrl._page.query_selector(argv[i + 1])
            box = await el.bounding_box() if el else None
    elif len(argv) >= 4 and all(a.lstrip("-").isdigit() for a in argv[:4]):
        x, y, w, h = (int(a) for a in argv[:4])
        box = {"x": x, "y": y, "width": w, "height": h}
    if not box:
        return None
    return {
        "x": max(0, box["x"] - pad),
        "y": max(0, box["y"] - pad),
        "width": box["width"] + 2 * pad,
        "height": box["height"] + 2 * pad,
    }


async def _execute(
    key: str,
    parsed: list[ParsedCommand],
    *,
    root: str | None = None,
    user_data_dir: str | None = None,
    gate: MissionGate | None = None,
) -> dict:
    """Run a parsed batch against the session's controller. Runs on the browser loop.

    *root* / *user_data_dir* are a full-grant goal's folder and browser state folder;
    the browser loop is its own thread, so they are passed in rather than read from context.
    """
    import asyncio

    sess = await get_or_open(key, state_dir=user_data_dir)
    lines: list[str] = []
    shot: bytes | None = None
    page_url: str | None = None
    mutated = False

    for idx, cmd in enumerate(parsed):
        if cmd.verb == "close":
            # Close directly (we're already on the browser loop — never call the
            # sync close_session() here or it would deadlock on this same loop).
            await _close(key)
            lines.append("browser session closed")
            return {"text": "\n".join(lines), "screenshot": None, "url": None}
        try:
            limit = _VERB_TIMEOUTS.get(cmd.verb, _PER_CMD_TIMEOUT)
            r = await asyncio.wait_for(_run_one(sess, cmd, root, gate), timeout=limit)
        except asyncio.TimeoutError:
            lines.append(f"{cmd.verb}: timed out ({int(limit)}s)")
            break
        except Exception as exc:  # noqa: BLE001 - per-command isolation
            lines.append(f"{cmd.verb}: error — {str(exc)[:200]}")
            break
        lines.append(r.text)
        if r.screenshot is not None:
            shot = r.screenshot
        if r.url:
            page_url = r.url
        if r.mutated:
            mutated = True
        if r.stop_batch and idx < len(parsed) - 1:
            lines.append(f"(batch stopped after '{cmd.verb}'; re-snapshot before more actions)")
            break

    if mutated and shot is None:
        shot = await _grab_screenshot(sess.controller)
    if page_url is None and getattr(sess.controller, "is_running", False):
        try:
            page_url = sess.controller._page.url
        except Exception:  # noqa: BLE001
            page_url = None
    if user_data_dir and mutated:
        # The cycle's session is torn down with its agent: keep the logins now.
        await save_state(sess.controller, user_data_dir)
    text = "\n".join(lines)
    for secret in sorted(getattr(sess, "secrets", ()) or (), key=len, reverse=True):
        # A page (or its a11y tree) can show a typed password back.
        if secret:
            text = text.replace(secret, "••••")
    return {"text": text, "screenshot": shot, "url": page_url}


#: Neither can be judged before it happens: coordinates have no label, a script can do anything.
_UNCHECKABLE = (
    "REFUSED: `{verb}` cannot be checked for a payment, a message or a submission, so a mission may not "
    "use it on a website. Use `snapshot`, then `click @eN` / `fill` / `select` / `extract`."
)


def _mission_gate() -> MissionGate | None:
    """The gate for the mission this call runs under; ``None`` in an ordinary chat.

    Whatever its grant: a mission nobody is watching never makes a last click by itself.
    """
    from navig.tools.approval import current_mission_grant  # noqa: PLC0415

    grant = current_mission_grant()
    return None if grant is None else MissionGate(goal_id=grant.goal_id, folder=grant.workspace)


def _goal_browser_dirs() -> tuple[str | None, str | None]:
    """(folder, browser profile) of the browsing goal this call runs under, if any."""
    try:
        from navig.tools.approval import current_mission_grant  # noqa: PLC0415

        grant = current_mission_grant()
    except Exception:  # noqa: BLE001 — no grant machinery, no goal folder
        return None, None
    if grant is None or not (grant.full_access or grant.web_access) or not grant.workspace:
        return None, None
    import os  # noqa: PLC0415

    return grant.workspace, os.path.join(grant.workspace, ".browser")


def _save_goal_screenshot(root: str | None, data: bytes) -> str | None:
    """Keep a goal's screenshot in its folder. A mission has no chat to show it in."""
    if not root:
        return None
    import os  # noqa: PLC0415
    import time  # noqa: PLC0415

    try:
        folder = os.path.join(root, "screenshots")
        os.makedirs(folder, exist_ok=True)
        name = time.strftime("shot-%Y%m%d-%H%M%S", time.gmtime()) + f"-{int(time.time() * 1000) % 1000:03d}.jpg"
        path = os.path.join(folder, name)
        with open(path, "wb") as fh:
            fh.write(data)
        return f"screenshots/{name}"
    except OSError as exc:
        logger.warning("[browser] could not save the goal's screenshot: %s", exc)
        return None


# ── The tool ────────────────────────────────────────────────────────────────


class BrowserTool(BaseTool):
    name = "browser_tool"
    owner_only = True
    #: One persistent browser per chat — see `_execute(key, …)` / `get_or_open(key)`.
    needs_session = True
    #: A web page changes between two identical calls (look, click, look again).
    repeats_allowed = 4
    description = (
        "Drive a real headless browser to read/act on live websites. ONE `command` "
        "arg — a string (batch with `;`) or array. Commands:\n"
        "  navigate <url> | back | forward | reload\n"
        "  snapshot            → a11y tree with @eN refs (ALWAYS snapshot before click/fill)\n"
        "  click @eN | click-at <x> <y> | fill @eN <value>\n"
        "  evaluate <js> | extract\n"
        "  select @eN <option> | check @eN | uncheck @eN | press [@eN] <key> | wait <ms or text>\n"
        "  login               → sign in with the login saved in the vault for this site\n"
        "  fill @eN vault://web/<site>/<user>#password → type a saved secret, on its own site\n"
        "  download <@eN or url> | upload @eN <file in your folder> | bookmark [note]\n"
        "  screenshot | screenshot-region <x y w h | --ref @eN | --selector <css>> [--padding N]\n"
        "  close\n"
        "Batches stop after navigate/click (page changes) — re-snapshot then. Screenshots "
        "are shown to the user automatically. Typical flow: `navigate URL` → `snapshot` → "
        "`click @e5` → `extract`."
    )
    parameters = [
        {
            "name": "command",
            "type": "string",
            "required": True,
            "description": "Browser command, e.g. 'navigate https://news.ycombinator.com' or "
                           "'snapshot' or 'click @e12' or batched 'fill @e1 hi; click @e2'.",
        }
    ]

    async def run(
        self,
        args: dict[str, Any],
        on_status: StatusCallback | None = None,
    ) -> ToolResult:
        command = args.get("command")
        if command is None or (isinstance(command, str) and not command.strip()):
            return ToolResult(name=self.name, success=False, error="command arg required")

        parsed = parse_commands(command)
        if not parsed:
            return ToolResult(name=self.name, success=False, error="no command parsed")
        if len(parsed) > _MAX_BATCH:
            return ToolResult(
                name=self.name, success=False,
                error=f"too many batched commands ({len(parsed)} > {_MAX_BATCH})",
            )
        bad = [c.verb for c in parsed if c.verb not in _VALID]
        if bad:
            return ToolResult(
                name=self.name, success=False,
                error=f"unknown command(s): {', '.join(bad)}. Valid: {', '.join(sorted(_VALID))}",
            )

        key = str(args.get("_session_id") or "_default")
        await self._emit(on_status, "Browsing…", parsed[0].rest[:60] or parsed[0].verb, 30)

        root, profile = _goal_browser_dirs()
        try:
            result = run_on_browser_loop(
                _execute(key, parsed, root=root, user_data_dir=profile, gate=_mission_gate())
            )
        except RuntimeError as exc:  # Playwright/Chromium missing
            return ToolResult(name=self.name, success=False, error=str(exc))
        except Exception as exc:  # noqa: BLE001 - never raise (BaseTool contract)
            logger.exception("browser_tool failed")
            return ToolResult(name=self.name, success=False, error=str(exc)[:300])

        output: dict[str, Any] = {"result": result["text"]}
        if result.get("url"):
            output["url"] = result["url"]
        if result.get("screenshot"):
            output["_screenshot"] = result["screenshot"]  # → Telegram photo seam
            saved = _save_goal_screenshot(root, result["screenshot"])
            if saved:
                output["result"] += f"\n(screenshot saved to {saved})"
        return ToolResult(name=self.name, success=True, output=output)
