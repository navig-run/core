"""Inbound SMS webhook: POST /sms/webhook  (alias /sms/inbound)

Twilio (and Vonage) POST inbound SMS here, form-encoded. We surface each message
through the notification router as an ``sms_inbound`` event, so it:
  - shows up in the deck (bell + Inbox + toast) — your in-app SMS view, and
  - forwards to every channel you enabled for incoming SMS (Telegram, email, …)
    in Settings → Notifications.
It also touches the SMS thread store so the Messages thread list reflects it.

**Two-way (text NAVIG, get an answer):** a text from a number listed in
``sms.allowed_numbers`` is answered by the assistant, and the answer is texted back.
Both conditions are required, every time:

  * the sender is on the allowlist (deny by default — an SMS From number is only a
    claim, so the list is the operator saying "these numbers are me"), AND
  * the request carries a VALID Twilio signature, checked against the stored
    ``twilio_auth_token`` whether or not ``sms.verify_signature`` is on — a From
    number is trivially forged without it.

The assistant is reached with ``allow_cli=False``: a text starting with ``navig …``
goes to the assistant (whose tools ask for approval), never straight to the CLI.
The reply is sent after the webhook returns, because Twilio gives up on a webhook
after 15 s and an assistant turn can take longer.

Configure in the Twilio console:
  Messaging Service → Integration → "Send a webhook" / inbound request URL →
    https://<your-navig-tunnel>/sms/webhook   (HTTP POST)
  or, with Lighthouse, the edge URL ``navig lighthouse status`` prints
  (``<edge>/sms/<tenant>``).
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiohttp import web

    from navig.gateway.server import NavigGateway  # noqa: F401

try:
    from aiohttp import web
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("aiohttp is required for gateway routes") from exc

logger = logging.getLogger("navig.notify")

_TWIML_OK = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'

#: One reply is at most this many BILLED SMS segments. Every segment is billed, and a
#: runaway answer should not cost the operator dozens of messages. The cap is on
#: segments, not sends: one 1500-character send is ~10 GSM-7 or ~23 UCS-2 segments.
_REPLY_MAX_SEGMENTS = 3
#: Characters per segment of a concatenated (multi-part) SMS.
_GSM7_SEGMENT = 153
_UCS2_SEGMENT = 67
#: ASCII on purpose: "…" is not GSM-7 and would flip the whole reply to UCS-2.
_TRUNCATED_SUFFIX = " ...(full answer on the deck)"
# GSM 03.38 default alphabet; the extension table's characters take two septets.
_GSM7_BASIC = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM7_EXTENDED = frozenset("^{}\\[~]|€\f")


def register(app: "web.Application", gateway: "NavigGateway") -> None:
    """Register the inbound SMS webhook (public — Twilio posts here)."""
    handler = _make_handler(gateway)
    app.router.add_post("/sms/webhook", handler)
    app.router.add_post("/sms/inbound", handler)


def _account_sid_ok(form: dict) -> bool:
    """Light anti-spoof: if Twilio sent AccountSid, require it to match ours."""
    import hmac

    incoming = (form.get("AccountSid") or "").strip()
    if not incoming:
        return True  # nothing to check (Vonage / older payloads)
    try:
        from navig.vault import get_vault

        stored = (get_vault().get_secret("twilio_account_sid").reveal() or "").strip()
        return not stored or hmac.compare_digest(stored, incoming)
    except Exception:
        return True  # never block delivery on a vault read hiccup


def _signature_ok(request: "web.Request", form: dict) -> bool:
    """Verify Twilio's X-Twilio-Signature when ``sms.verify_signature`` is enabled (P-F).

    **Opt-in** (default off) so it never breaks intake until the operator has
    stored ``twilio_auth_token`` and confirmed the public webhook URL. When on,
    a missing token or signature fails closed.
    """
    try:
        from navig.config import get_config_manager
        from navig.core.coerce import coerce_bool

        # coerce_bool tolerates the string `navig config set sms.verify_signature true`
        # stores; default off so intake never breaks before the operator opts in.
        # get_live, not get: the daemon's snapshot is process-lifetime, so switching
        # verification ON from a terminal did nothing until a restart.
        enabled = coerce_bool(
            get_config_manager().get_live("sms.verify_signature"), default=False
        )
    except Exception:  # noqa: BLE001
        enabled = False
    if not enabled:
        return True  # default: no enforcement

    sig = request.headers.get("X-Twilio-Signature", "")
    if not sig:
        logger.warning("inbound sms rejected: missing X-Twilio-Signature (verification on)")
        return False
    try:
        from navig.vault import get_vault

        token = (get_vault().get_secret("twilio_auth_token").reveal() or "").strip()
    except Exception:  # noqa: BLE001
        token = ""
    if not token:
        logger.warning("sms.verify_signature is on but no 'twilio_auth_token' in vault — rejecting")
        return False

    from navig.webhooks.signatures import verify_twilio_signature

    params = {k: str(v) for k, v in form.items()}
    return verify_twilio_signature(_signed_url(request), params, sig, token)


def _signed_url(request: "web.Request") -> str:
    """The PUBLIC URL Twilio signed — which is not the URL this request arrived on.

    * Behind cloudflared / a user domain the request is proxied, and the public host
      arrives in forwarded headers.
    * Behind Lighthouse the edge received ``<edge>/sms/<tenant>`` and the uplink
      replays it as a loopback POST to ``/sms/webhook``, with no forwarded host at
      all. Rebuilding from that request gave ``http://127.0.0.1:…/sms/webhook``, so
      every signature check failed there. The uplink marks those requests
      ``X-Navig-Via: lighthouse``; for them the signed URL is the tenant URL.
    """
    if request.headers.get("X-Navig-Via", "").lower() == "lighthouse":
        url = _lighthouse_sms_url()
        if url:
            return url
    proto = request.headers.get("X-Forwarded-Proto") or request.scheme
    host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or request.host
    return f"{proto}://{host}{request.path_qs}"


def _lighthouse_sms_url() -> str | None:
    """``<edge>/sms/<sha256(deck.api_key)>`` from FRESH config (the key can rotate)."""
    try:
        from navig.cloud.uplink import api_key_hash
        from navig.config import get_config_manager

        cm = get_config_manager()
        cm.refresh_global_config()
        # Config, then NAVIG_LIGHTHOUSE_URL — the same resolution the uplink is built
        # from (server.py:_start_cloud_manager); an env-only setup otherwise fell back to
        # the loopback URL and every relayed signature failed.
        import os

        edge = (
            str(cm.get("cloud.lighthouse_url") or "").strip()
            or os.environ.get("NAVIG_LIGHTHOUSE_URL", "").strip()
        ).rstrip("/")
        key = str(cm.get("deck.api_key") or "").strip()
    except Exception:  # noqa: BLE001
        return None
    return f"{edge}/sms/{api_key_hash(key)}" if edge and key else None


def _signature_valid(request: "web.Request", form: dict) -> bool:
    """A VALID Twilio signature, regardless of ``sms.verify_signature``.

    That toggle governs whether unsigned texts are accepted into the inbox. Letting a
    text drive the assistant is a different bar: it always needs proof the text came
    from Twilio, because the From number alone proves nothing.
    """
    sig = request.headers.get("X-Twilio-Signature", "")
    if not sig:
        return False
    try:
        from navig.vault import get_vault

        token = (get_vault().get_secret("twilio_auth_token").reveal() or "").strip()
    except Exception:  # noqa: BLE001
        return False
    if not token:
        return False
    from navig.webhooks.signatures import verify_twilio_signature

    params = {k: str(v) for k, v in form.items()}
    return verify_twilio_signature(_signed_url(request), params, sig, token)


def _normalize_number(raw: str) -> str:
    """``+1 (555) 010-0100`` → ``+15550100100``; comparison form for the allowlist."""
    raw = str(raw or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    return ("+" if raw.startswith("+") else "") + digits


def _allowed_numbers() -> set[str]:
    """``sms.allowed_numbers`` as normalized numbers. A list, or the comma-separated
    string ``navig config set sms.allowed_numbers "+1555…,+1555…"`` stores."""
    try:
        from navig.config import get_config_manager

        # get_live: the daemon's snapshot is process-lifetime, so a number added or
        # revoked with `navig config set` must not wait for a restart to apply.
        raw = get_config_manager().get_live("sms.allowed_numbers")
    except Exception:  # noqa: BLE001
        return set()
    items = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(",")
    return {n for n in (_normalize_number(x) for x in items) if len(n) > 1}


def _is_gsm7(text: str) -> bool:
    return all(c in _GSM7_BASIC or c in _GSM7_EXTENDED for c in text)


def _sms_units(text: str, gsm7: bool) -> int:
    """Length in the encoding's billing units: septets (GSM-7) or UTF-16 code units."""
    if gsm7:
        return sum(2 if c in _GSM7_EXTENDED else 1 for c in text)
    return len(text.encode("utf-16-le")) // 2


def _reply_chunks(text: str) -> list[str]:
    """The reply as ONE send, truncated to at most ``_REPLY_MAX_SEGMENTS`` billed segments."""
    text = (text or "").strip()
    if not text:
        return []
    gsm7 = _is_gsm7(text)
    budget = (_GSM7_SEGMENT if gsm7 else _UCS2_SEGMENT) * _REPLY_MAX_SEGMENTS
    if _sms_units(text, gsm7) <= budget:
        return [text]
    room = budget - _sms_units(_TRUNCATED_SUFFIX, gsm7)
    cut = text[:room]  # every character costs at least one unit
    while cut and _sms_units(cut, gsm7) > room:
        cut = cut[:-1]
    return [cut.rstrip() + _TRUNCATED_SUFFIX]


def _claim_message(sid: str) -> bool:
    """Claim the provider message id; False = a redelivery or replay already answered.

    Durable (notify.db), so a Twilio retry or a replayed signed request — Twilio
    signatures carry no timestamp — after a daemon restart is still recognised.
    A store failure lets the text through: losing the operator's message is worse
    than a rare duplicate answer.
    """
    try:
        from navig.notify import signals

        return signals.claim_event("sms", sid)
    except Exception:  # noqa: BLE001
        logger.warning("sms message dedupe unavailable; answering anyway", exc_info=True)
        return True


def _settle_message(sid: str, sent: bool) -> None:
    """Make the claim permanent once a reply went out, else release it. Never raises."""
    if not sid:
        return
    try:
        from navig.notify import signals

        if sent:
            signals.mark_delivered("sms", sid)
        else:
            signals.release_event("sms", sid)
    except Exception:  # noqa: BLE001
        logger.debug("sms message claim settle failed", exc_info=True)


async def _answer(gateway: "NavigGateway", sender: str, body: str, sid: str = "") -> None:
    """Run the assistant on the text and text the answer back. Never raises.

    *sid* is the provider message id claimed by ``_claim_message``: it is settled
    as delivered once the reply went out, and released when it could not be sent.
    """
    try:
        reply = await gateway.router.route_message(
            channel="sms",
            user_id=sender,
            message=body,
            metadata={"username": sender, "source": "sms"},
            allow_cli=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("sms agent turn failed for %s: %s", sender[-4:], exc)
        reply = "Sorry, I couldn't process that just now. Try again, or check the deck."

    sent = False
    try:
        from navig.messaging.adapter_registry import get_adapter_registry

        adapter = get_adapter_registry().get("sms")
        if adapter is None:
            logger.warning("sms reply dropped: no usable SMS adapter (adapters.sms)")
            return
        for chunk in _reply_chunks(str(reply or "")):
            receipt = await adapter.send_message(sender, chunk)
            if not getattr(receipt, "ok", False):
                logger.warning("sms reply failed: %s", getattr(receipt, "error", "unknown"))
                return
            sent = True
    except Exception:  # noqa: BLE001
        logger.warning("sms reply failed", exc_info=True)
    finally:
        _settle_message(sid, sent)
        if not sent:
            # The durable claim was just released; drop the in-memory record too,
            # or the retry is acked as a duplicate and never answered.
            _seen_sids.pop(sid, None)


#: How many recent message ids we remember, and for how long. Twilio retries a slow
#: webhook with the same MessageSid, and a captured signed request stays valid forever
#: (the signature carries no timestamp) — without this either would mean a second
#: agent turn, a second reply and a second notification for one text.
_SEEN_MAX = 1024
_SEEN_TTL_S = 24 * 3600.0
_seen_sids: "OrderedDict[str, float]" = OrderedDict()


def _already_seen(form: dict, now: float | None = None, *, authentic: bool = True) -> bool:
    """True when this message id was handled recently; records it otherwise.

    An id from a request without a valid signature is remembered apart: anyone can
    post one, so it must never suppress the signed delivery of the same message.
    """
    sid = str(form.get("MessageSid") or form.get("SmsSid") or form.get("messageId") or "").strip()
    if not sid:
        return False
    now = time.monotonic() if now is None else now
    while _seen_sids:
        oldest, at = next(iter(_seen_sids.items()))
        if now - at <= _SEEN_TTL_S:
            break
        _seen_sids.pop(oldest, None)
    key = sid if authentic else f"?{sid}"
    if sid in _seen_sids or key in _seen_sids:
        return True
    # Room is made only for a new id: evicting first forgot the very id being retried.
    while len(_seen_sids) >= _SEEN_MAX:
        _seen_sids.popitem(last=False)
    _seen_sids[key] = now
    return False


def _make_handler(gateway: "NavigGateway"):
    async def handler(request: "web.Request") -> "web.Response":
        return await _handle(request, gateway)

    return handler


async def _handle(request: "web.Request", gateway: "NavigGateway | None") -> "web.Response":
    try:
        form = dict(await request.post())
    except Exception:
        form = {}

    sender = str(form.get("From") or form.get("msisdn") or "").strip()
    body = str(form.get("Body") or form.get("text") or "").strip()

    if not (sender or body):
        return web.Response(text=_TWIML_OK, content_type="application/xml")
    if not _signature_ok(request, form):
        return web.Response(text=_TWIML_OK, content_type="application/xml")
    if not _account_sid_ok(form):
        logger.warning("inbound sms rejected: AccountSid mismatch")
        return web.Response(text=_TWIML_OK, content_type="application/xml")
    if _already_seen(form, authentic=_signature_valid(request, form)):
        logger.info("inbound sms ignored: message id already handled (retry or replay)")
        return web.Response(text=_TWIML_OK, content_type="application/xml")

    to_agent = False
    if gateway is not None and body and getattr(gateway, "router", None) is not None:
        if _normalize_number(sender) in _allowed_numbers():
            if _signature_valid(request, form):
                to_agent = True
            else:
                logger.warning(
                    "sms from an allowed number NOT answered: no valid Twilio signature "
                    "(store 'twilio_auth_token' in the vault and check the webhook URL)"
                )

    # A redelivered or replayed text the assistant already took must not start a
    # second agent turn (more LLM work, more billed SMS, repeated proposals). It was
    # recorded the first time, so it is acked and dropped here.
    sid = str(form.get("MessageSid") or form.get("SmsSid") or "").strip()
    if to_agent and sid and not _claim_message(sid):
        logger.info("sms %s already answered: duplicate delivery dropped", sid[-6:])
        return web.Response(text=_TWIML_OK, content_type="application/xml")

    # Surface + forward via the notification router (deck + matrix-enabled channels).
    # A text the assistant is answering is the operator talking to NAVIG, not news to
    # forward back to them — so it is recorded in the thread store below but not pushed.
    if not to_agent:
        try:
            from navig.notify import dispatch as notify_dispatch

            await notify_dispatch(
                "sms_inbound",
                f"SMS from {sender or 'unknown'}",
                body,
                data={"from": sender, "channel": "sms"},
            )
        except Exception:
            logger.debug("inbound sms dispatch failed", exc_info=True)

    # Best-effort: record in the SMS thread store so Messages reflects it.
    try:
        from navig.messaging.adapter_registry import get_adapter_registry

        adapter = get_adapter_registry().get_unchecked("sms")
        if adapter is not None:
            event = await adapter.receive_webhook(form)
            await adapter.ingest_event(event)
    except Exception:
        logger.debug("inbound sms ingest failed", exc_info=True)

    if to_agent:
        from navig.core.background import spawn

        spawn(_answer(gateway, sender, body, sid), name="sms-reply")

    # Empty TwiML = accept now; any answer goes out separately via the REST API.
    return web.Response(text=_TWIML_OK, content_type="application/xml")
