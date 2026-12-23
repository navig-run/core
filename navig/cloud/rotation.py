"""Every derivative of ``deck.api_key`` — and what rotating it breaks.

``deck.api_key`` is not just a bearer token: its **sha256 is the Lighthouse tenant**
(the Durable Object the edge routes inbound traffic to), and its raw value is embedded
in the Mini App entry link. So a rotation silently moves the bot's mailbox, and every
*stored* derivative left behind keeps addressing a tenant nothing is attached to.

The gateway rotates the key **on its own** (mints one when missing; force-upgrades one
under 16 chars — ``gateway/deck/__init__.py``), and ``navig cloud key --rotate`` does
too. This module is the single inventory of what that breaks:

===============================  ==========================  ====================
derivative                       stored where                on rotation
===============================  ==========================  ====================
``/tg/<hash>``   webhook         config + Telegram           bot goes 100% deaf
``/connect?key=`` Mini App btn   **on Telegram**             deck can't reach brain
``/ingest/<hash>/<src>``         **on the user's website**   events silently dropped
``/sms/<hash>``                  **in the Twilio console**   inbound SMS dead
``/os/<hash>/connect``           **on each paired phone**    remote NAVIG OS dead
``ALLOWED_TENANTS``              the edge Worker             edge refuses the key
broker registration              api.navig.run               re-sent on gateway start
===============================  ==========================  ====================

Paired NAVIG OS devices keep their own device tokens (they are not derived from the
key), but each one stored the old tenant as its relay address. Before the key changes,
:func:`retire_os_relay` tells the edge the old tenant is retired, so those devices get
"pair again" (4404) instead of an "offline" that would never clear.

The first two we own and can repair automatically (:func:`repoint_owned`). The next two
live in systems we cannot reach, so the only honest thing is to hand the operator the
new URLs and say so plainly (:func:`manual_repoint_urls`) — never let them believe a
rotation was clean when their website is quietly dropping events.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def _cfg(cfg=None):
    if cfg is not None:
        return cfg
    from navig.core import Config

    return Config()


def _truthy(v) -> bool:
    """Tolerant bool for the ``navig config set`` raw-string gotcha — delegates to the
    canonical :func:`navig.core.coerce.coerce_bool` (one shared truth table)."""
    from navig.core.coerce import coerce_bool

    return coerce_bool(v, default=False)


def _lighthouse(cfg) -> tuple[str, str]:
    """(edge_url, api_key) — both empty strings when lighthouse isn't in play."""
    if str(cfg.get("cloud.mode", "") or "").lower() != "lighthouse":
        return "", ""
    edge = str(cfg.get("cloud.lighthouse_url", "") or "").strip().rstrip("/")
    key = str(cfg.get("deck.api_key", "") or "").strip()
    return (edge, key) if edge and key else ("", "")


# ── things we own: repair them ───────────────────────────────────────────────


def repoint_owned(cfg=None) -> tuple[list[str], list[str]]:
    """Re-point every derivative WE control at the current ``deck.api_key``.

    Returns ``(fixed, failed)`` as human-readable labels. Best-effort throughout: a
    rotation must never hard-fail because Telegram is briefly unreachable — the
    gateway also self-heals the webhook tenant on its next start.
    """
    cfg = _cfg(cfg)
    fixed: list[str] = []
    failed: list[str] = []

    # 1. The Telegram webhook — without this the bot receives NOTHING. Only the
    #    lighthouse webhook is tenant-bound; outside lighthouse there is none to move.
    edge, _key = _lighthouse(cfg)
    # An edge restricted to listed tenants refuses the new key until it is told
    # about it, and only a redeploy (which needs the Cloudflare credential) can.
    if edge and _truthy(cfg.get("cloud.lighthouse_tenant_gate")):
        failed.append("Lighthouse edge tenant list (run `navig lighthouse redeploy`)")
    if edge:
        try:
            from navig.commands.lighthouse import configure_telegram_webhook

            if configure_telegram_webhook(edge):
                fixed.append("Telegram webhook")
        except Exception as exc:  # noqa: BLE001
            logger.debug("webhook repoint failed", exc_info=True)
            failed.append(f"Telegram webhook ({exc})")

    # 2. The Mini App menu button — it embeds the RAW key in EVERY mode (direct,
    #    cloudflared, Tailscale too), so a rotation leaves the deck seeding a dead key
    #    into localStorage (blank screen / 401). A no-op without a deck URL or token.
    try:
        if repoint_menu_button(cfg):
            fixed.append("Mini App menu button")
    except Exception as exc:  # noqa: BLE001
        logger.debug("menu button repoint failed", exc_info=True)
        failed.append(f"Mini App menu button ({exc})")

    return fixed, failed


def menu_button_url(cfg=None) -> str:
    """The Mini App entry URL for the CURRENT key, or "" when no deck URL is known.

    Built from *cfg* only — no hidden reads of global config, so a caller (and a test)
    gets exactly the URL for the config it passed. Format is pinned to
    ``miniapp._connect_url`` by test_menu_button_url_matches_miniapp_format.
    """
    cfg = _cfg(cfg)
    from urllib.parse import quote

    base = str(cfg.get("deck.public_url", "") or "").strip().rstrip("/")
    if not base:
        base = str(cfg.get("cloud.public_url", "") or "").strip().rstrip("/")
    key = str(cfg.get("deck.api_key", "") or "").strip()
    if not base or not key:
        return ""
    return f"{base}/connect?key={quote(key, safe='')}"


def repoint_menu_button(cfg=None) -> bool:
    """Re-register the bot's Mini App button with the current key. False when N/A.

    A no-op (returns False) when there is no bot token or no deck URL — a user who
    never deployed the deck has no button to fix. A call Telegram rejects (or that
    never reached it) RAISES, so :func:`repoint_owned` reports it as failed instead of
    a silent "not applicable" while the button keeps the old key.
    """
    cfg = _cfg(cfg)
    url = menu_button_url(cfg)
    if not url:
        return False

    from navig.commands.miniapp import _bot_token, _tg_call

    token = _bot_token()
    if not token:
        return False

    result = _tg_call(
        token,
        "setChatMenuButton",
        {"menu_button": {"type": "web_app", "text": "NAVIG Deck", "web_app": {"url": url}}},
    )
    if not result.get("ok"):
        raise RuntimeError(str(result.get("description") or "setChatMenuButton failed"))
    # The default is only what a chat WITHOUT its own override sees. Re-pointing it
    # while a per-chat override still shadows it repairs nothing for that user.
    try:
        clear_stale_chat_menu_buttons(cfg, token=token)
    except Exception:  # noqa: BLE001 — the default is fixed; this is best-effort
        logger.debug("per-chat menu button sweep failed", exc_info=True)
    return True


# ── per-chat overrides: the button a user actually taps ──────────────────────
#
# ``setChatMenuButton`` with a ``chat_id`` sets a PER-CHAT button that wins over the
# bot default for that one chat. Nothing current writes one, but an old deploy did
# (``deck.navig.run/``, keyless), and it survived every re-point because all of them
# — rotation, ``miniapp register``, the doctor check — only ever read or wrote the
# DEFAULT. The operator's own chat therefore opened a keyless deck, sent no Bearer,
# and the edge answered a bare 401 before the brain ever saw a request: "session
# expired" on every launch, while every check reported the (correct) default button.


def _known_private_chats(cfg) -> set[int]:
    """Private chats whose button matters: the configured Telegram allowlist.

    Groups (negative ids) have no menu button of their own, so they are skipped.
    """
    from navig.core.coerce import coerce_id_set

    ids, _ = coerce_id_set(cfg.get("telegram.allowed_users", None))
    return {i for i in ids if i > 0}


def _url_carries_key(url: str, key: str) -> bool:
    from urllib.parse import parse_qs, urlsplit

    have = (parse_qs(urlsplit(url).query).get("key") or [""])[0].strip()
    return bool(have) and bool(key) and have == key


def stale_chat_menu_buttons(cfg=None, *, token: str | None = None) -> list[tuple[int, str]]:
    """``[(chat_id, origin)]`` for per-chat buttons that shadow the default with a URL
    that is not the current entry: no live key, or (when the bot default is a web app)
    any URL other than the default's — an old origin or a stale ``v=`` bundle signature
    keeps that user on the wrong deck. ``origin`` is scheme+host only — the URL carries
    the raw key, so it is never returned or logged. Empty when there is no token, no
    key, or nothing stale. RAISES when Telegram cannot answer for a chat: an
    uninspected override is unknown, never "no override" (a health row must not go green
    and a sweep must not report clean over a button it never saw).
    """
    cfg = _cfg(cfg)
    key = str(cfg.get("deck.api_key", "") or "").strip()
    if not key:
        return []

    from urllib.parse import urlsplit

    from navig.commands.miniapp import _bot_token, _tg_call

    token = token or _bot_token()
    if not token:
        return []

    chats = sorted(_known_private_chats(cfg))
    if not chats:
        return []
    # The default every chat should inherit (no chat_id = the bot-wide button).
    dresp = _tg_call(token, "getChatMenuButton", {})
    dinfo = (dresp.get("result") or {}) if dresp.get("ok") else {}
    default_url = ""
    if str(dinfo.get("type") or "") == "web_app":
        default_url = str((dinfo.get("web_app") or {}).get("url") or "")

    stale: list[tuple[int, str]] = []
    for chat_id in chats:
        resp = _tg_call(token, "getChatMenuButton", {"chat_id": chat_id})
        if not resp.get("ok"):
            raise RuntimeError(
                f"getChatMenuButton failed for chat {chat_id}: "
                f"{resp.get('description') or 'no answer from Telegram'}"
            )
        info = resp.get("result") or {}
        # "default" = inherits the bot default (correct); "commands" = a deliberate
        # non-app button. Only a web_app override can shadow the deck.
        if str(info.get("type") or "") != "web_app":
            continue
        url = str((info.get("web_app") or {}).get("url") or "")
        if not _url_carries_key(url, key) or (default_url and url != default_url):
            parts = urlsplit(url)
            stale.append((chat_id, f"{parts.scheme}://{parts.netloc}" if parts.netloc else "?"))
    return stale


def clear_stale_chat_menu_buttons(cfg=None, *, token: str | None = None) -> list[int]:
    """Reset every stale per-chat override to ``default`` so that chat inherits the
    live, keyed bot button. Returns the chat ids actually reset.
    """
    cfg = _cfg(cfg)
    from navig.commands.miniapp import _bot_token, _tg_call

    token = token or _bot_token()
    if not token:
        return []

    cleared: list[int] = []
    for chat_id, origin in stale_chat_menu_buttons(cfg, token=token):
        resp = _tg_call(
            token, "setChatMenuButton", {"chat_id": chat_id, "menu_button": {"type": "default"}}
        )
        if resp.get("ok"):
            cleared.append(chat_id)
            logger.info("Reset stale per-chat Mini App button (chat %s, was %s).", chat_id, origin)
        else:
            logger.warning(
                "Could not reset stale per-chat Mini App button for chat %s: %s",
                chat_id,
                resp.get("description"),
            )
    return cleared


# ── things we do NOT own: tell the operator, precisely ───────────────────────


def manual_repoint_urls(cfg=None) -> list[tuple[str, str]]:
    """``[(where_it_lives, new_url)]`` the operator must update by hand.

    These URLs were pasted into systems we cannot reach — a website's event snippet,
    a Twilio console. Rotation orphans them silently: the edge keeps accepting the
    POST and queues it for a tenant that will never connect, so nothing errors and
    the data is simply gone. Empty list when nothing of the sort is configured.
    """
    cfg = _cfg(cfg)
    edge, key = _lighthouse(cfg)
    if not edge:
        return []

    from navig.cloud import api_key_hash

    tenant = api_key_hash(key)
    out: list[tuple[str, str]] = []

    # Signals: the ingest URL lives in the USER'S WEBSITE.
    try:
        from navig.notify import signals

        for row in signals.list_sources() or []:
            name = (row.get("name") or "").strip()
            if name:
                out.append((f"website ingest '{name}'", f"{edge}/ingest/{tenant}/{name}"))
    except Exception:  # noqa: BLE001 — signals may never have been configured
        logger.debug("signals sources unavailable", exc_info=True)

    # Remote NAVIG OS: each paired device holds the old tenant as its relay address.
    try:
        from navig.store.os_devices import get_os_device_store

        if get_os_device_store().list_devices():
            out.append(
                ("paired NAVIG OS devices", "pair each again: NAVIG OS > Settings > Remote access")
            )
    except Exception:  # noqa: BLE001 — no devices store yet means nothing was paired
        logger.debug("os device store unavailable", exc_info=True)

    # SMS: the inbound webhook lives in the Twilio (or equivalent) console.
    try:
        sms = cfg.get("adapters.sms")
        enabled = sms.get("enabled") if isinstance(sms, dict) else cfg.get("sms.enabled")
        if _truthy(enabled):
            out.append(("SMS provider console", f"{edge}/sms/{tenant}"))
    except Exception:  # noqa: BLE001
        logger.debug("sms config unreadable", exc_info=True)

    return out


def retire_os_relay(timeout: float = 3.0) -> bool | None:
    """Ask the running daemon to retire the CURRENT relay tenant — call before rotating.

    Only the daemon holds the uplink, and only the old key's uplink can reach the old
    tenant's Durable Object, so this has to happen while the old key is still live.
    Returns True when the edge was told, False when the daemon is up but has no live
    uplink, None when no daemon answered (the devices will then see "offline").
    Uses the plain loopback path: the deck's local-desktop bypass, which is the only
    thing /api/deck/os/retire accepts.
    """
    try:
        import requests

        from navig.gateway_client import gateway_base_url

        res = requests.post(f"{gateway_base_url()}/api/deck/os/retire", timeout=timeout)
        if res.status_code != 200:
            return False
        return bool((res.json() or {}).get("retired"))
    except Exception:  # noqa: BLE001 — a missing daemon is an answer, not an error
        return None
