"""Cloud-tunnel handlers for the Deck API.

Exposes the local :class:`navig.cloud.CloudManager` state so the Deck UI can
show "Cloud: online · https://abc-def.trycloudflare.com · last beat 12s ago"
and lets the user toggle ``cloud.enabled`` from the Account -> Cloud subpage.

Routes:
    GET  /api/deck/cloud/status   -> snapshot of CloudManager state
    POST /api/deck/cloud/enabled  -> flip cloud.enabled (body: {enabled: bool})
    POST /api/deck/cloud/restart  -> stop+start the CloudManager in-place
"""

from __future__ import annotations

import logging
from typing import Any

from navig.core.coerce import coerce_bool

try:
    from aiohttp import web
except ImportError:
    web = None

logger = logging.getLogger(__name__)


def _gateway_from_request(request: "web.Request"):
    """Returns the NavigGateway instance attached to the running app."""
    return request.app.get("gateway") or request.app.get("navig_gateway")


def _config():
    from navig.core import Config
    return Config()


async def handle_deck_cloud_status(request: "web.Request") -> "web.Response":
    """Return a snapshot of CloudManager state + the persisted config flag.

    Safe to call when the manager is not running -- ``status`` will be ``off``
    and ``tunnel_url`` will be null.
    """
    cfg = _config()
    # Default ON to match _start_cloud_manager's behaviour. The previous
    # default of False here meant the Settings -> Cloud toggle rendered
    # "Enable cloud" while the manager was happily online -- confusing UX.
    # coerce_bool so a stored "false" string (navig config set) reads as disabled.
    enabled = coerce_bool(cfg.get("cloud.enabled", True))
    broker_url = cfg.get("cloud.broker_url", "https://api.navig.run")
    public_url = (cfg.get("cloud.public_url") or "").strip()
    # Reachability + deck-deploy state, so a single /cloud/status read tells the
    # onboarding UI everything (it was previously blind to Lighthouse mode and to
    # the deployed deck URL). `cloud_mode` is the persisted intent
    # (lighthouse|direct|tunnel|""); `mode` stays the legacy direct/tunnel binary.
    cloud_mode = (cfg.get("cloud.mode") or "").strip()
    lighthouse_url = (cfg.get("cloud.lighthouse_url") or "").strip()
    deck_public_url = (cfg.get("deck.public_url") or "").strip()

    payload: dict[str, Any] = {
        "enabled": enabled,
        "broker_url": broker_url,
        "public_url": public_url,
        "mode": "direct" if public_url else "tunnel",
        "cloud_mode": cloud_mode,
        "lighthouse_url": lighthouse_url,
        "deck_public_url": deck_public_url,
        "status": "off",
        "tunnel_url": None,
        "last_heartbeat_at": None,
        "last_error": None,
        "rotations": 0,
        "label": cfg.get("cloud.tunnel_label", "") or "",
        # Relay-gate fields. Direct mode is always allowed; tunnel mode
        # is subscription-gated. The Deck reads these to render the
        # "subscription required" / "lapsed grace" banner and decide
        # whether to offer the "enable relay" toggle.
        "relay_available": True,
        "relay_reason": "direct_mode" if public_url else "solo_free",
        "relay_banner": None,
        "relay_grace_days_left": None,
    }

    gw = _gateway_from_request(request)

    # Re-evaluate the gate live for the tunnel path so the Deck reflects
    # the current license state without waiting for a daemon restart.
    if not public_url:
        try:
            from navig.license import current_status
            from navig.license.relay_gate import evaluate_relay_access
            decision = evaluate_relay_access(current_status())
            payload["relay_available"] = decision.allowed
            payload["relay_reason"] = decision.reason
            payload["relay_banner"] = decision.banner
            payload["relay_grace_days_left"] = decision.grace_days_left
        except Exception as exc:  # noqa: BLE001
            logger.debug("relay gate evaluation in /cloud/status failed: %r", exc)

    cm = getattr(gw, "cloud_manager", None) if gw is not None else None
    if cm is not None:
        try:
            snap = cm.snapshot()
            payload.update(snap)
            # Source of truth: a live manager means cloud IS enabled, even if
            # the user's config file still has the old default.
            if snap.get("status") in ("online", "starting"):
                payload["enabled"] = True
        except Exception as exc:  # noqa: BLE001
            logger.debug("cloud_manager.snapshot failed: %r", exc)
    return web.json_response(payload)


def _relay_gate_exempt(cfg: Any) -> bool:
    """True when the hosted-relay gate does not apply: direct or Lighthouse mode.

    Mirrors ``NavigGateway._start_cloud_manager``: ``cloud.public_url`` (or
    ``$NAVIG_PUBLIC_URL``) is direct mode; ``cloud.lighthouse_url`` (or
    ``$NAVIG_LIGHTHOUSE_URL``) with ``cloud.mode`` empty or ``lighthouse`` is the
    self-hosted edge. Neither carries traffic through the hosted relay.
    """
    import os  # noqa: PLC0415

    public_url = (cfg.get("cloud.public_url") or os.environ.get("NAVIG_PUBLIC_URL", "") or "").strip()
    if public_url:
        return True
    lighthouse_url = (
        cfg.get("cloud.lighthouse_url") or os.environ.get("NAVIG_LIGHTHOUSE_URL", "") or ""
    ).strip()
    mode = (cfg.get("cloud.mode") or "").strip().lower()
    return bool(lighthouse_url) and mode in ("", "lighthouse")


async def handle_deck_cloud_enabled(request: "web.Request") -> "web.Response":
    """Flip cloud.enabled and start/stop the manager in-place.

    Body: ``{"enabled": true|false}``. The change is persisted to
    ``~/.navig/config.yaml`` so it survives gateway restarts.
    """
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
    if not isinstance(body, dict) or "enabled" not in body:
        return web.json_response({"ok": False, "error": "missing_enabled"}, status=400)
    desired = bool(body.get("enabled"))

    cfg = _config()
    cfg.set("cloud.enabled", desired, scope="global")
    cfg.save(scope="global")

    gw = _gateway_from_request(request)
    if gw is None:
        return web.json_response({"ok": True, "enabled": desired, "manager": "no_gateway"})

    cm = getattr(gw, "cloud_manager", None)

    if desired:
        if cm is not None and cm.status in ("online", "starting"):
            return web.json_response({"ok": True, "enabled": True, "manager": "already_running"})
        # Pre-check the relay gate so we return a clear 402 instead of
        # silently starting + then having _start_cloud_manager swallow it.
        # Direct mode (public_url) and Lighthouse bypass the gate — the same
        # exemption _start_cloud_manager applies. Runs BEFORE the stop below, so a
        # 402 never leaves an existing uplink stopped and not restarted.
        if not _relay_gate_exempt(cfg):
            try:
                from navig.license import current_status
                from navig.license.relay_gate import evaluate_relay_access
                decision = evaluate_relay_access(current_status())
                if not decision.allowed:
                    return web.json_response(
                        {
                            "ok": False,
                            "error": "relay_unavailable",
                            "relay_reason": decision.reason,
                            "relay_banner": decision.banner,
                        },
                        status=402,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("relay gate pre-check failed: %r; allowing", exc)
        # An existing manager in any OTHER state (error/off/stopping) still owns a
        # live uplink task + aiohttp session in lighthouse mode. _start_cloud_manager
        # REPLACES gw.cloud_manager with a fresh instance WITHOUT stopping the old one
        # (server.py:_start_cloud_manager), orphaning that task — it keeps reconnecting
        # forever. Stop it first, exactly like the restart handler does. Best-effort: a
        # stop failure must not block re-enabling.
        if cm is not None:
            try:
                await cm.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("cloud_manager.stop before restart failed: %r", exc)
        # Spawn one in-place. _start_cloud_manager re-reads config + handles errors.
        try:
            await gw._start_cloud_manager()
        except Exception as exc:  # noqa: BLE001
            return web.json_response(
                {"ok": False, "error": f"start_failed: {exc}"}, status=500
            )
        return web.json_response({"ok": True, "enabled": True, "manager": "started"})

    # disable
    if cm is None:
        return web.json_response({"ok": True, "enabled": False, "manager": "was_off"})
    try:
        await cm.stop()
    except Exception as exc:  # noqa: BLE001
        logger.warning("cloud_manager.stop failed: %r", exc)
    gw.cloud_manager = None
    return web.json_response({"ok": True, "enabled": False, "manager": "stopped"})


async def handle_deck_cloud_restart(request: "web.Request") -> "web.Response":
    """Restart the CloudManager in-place. Useful after rotating cloudflared_path."""
    gw = _gateway_from_request(request)
    if gw is None:
        return web.json_response({"ok": False, "error": "no_gateway"}, status=500)
    cm = getattr(gw, "cloud_manager", None)
    if cm is not None:
        try:
            await cm.stop()
        except Exception as exc:  # noqa: BLE001
            logger.debug("restart: stop raised %r", exc)
        gw.cloud_manager = None
    try:
        await gw._start_cloud_manager()
    except Exception as exc:  # noqa: BLE001
        return web.json_response({"ok": False, "error": f"start_failed: {exc}"}, status=500)
    new_cm = getattr(gw, "cloud_manager", None)
    return web.json_response({
        "ok": True,
        "status": (new_cm.status if new_cm else "off"),
        "tunnel_url": (new_cm.current_url if new_cm else None),
    })
