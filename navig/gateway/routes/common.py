"""Shared helpers for gateway route modules."""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aiohttp import web


def _get_web():
    """Return the aiohttp.web module, raising RuntimeError when unavailable."""
    try:
        from aiohttp import web as _web  # noqa: PLC0415

        return _web
    except ImportError as exc:
        raise RuntimeError("aiohttp is required for gateway routes (pip install aiohttp)") from exc


def envelope_ok(data: Any | None = None) -> dict[str, Any]:
    return {"ok": True, "data": data, "error": None}


def envelope_error(
    message: str,
    *,
    code: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "data": None,
        "error": message,
        "error_code": code,
    }
    if details:
        payload["details"] = details
    return payload


def json_ok(data: Any | None = None, *, status: int = 200) -> web.Response:
    return _get_web().json_response(envelope_ok(data), status=status)


def json_error_response(
    message: str,
    *,
    status: int,
    code: str,
    details: dict[str, Any] | None = None,
) -> web.Response:
    return _get_web().json_response(
        envelope_error(message, code=code, details=details), status=status
    )


def gateway_mesh_token(gateway: Any) -> str | None:
    """The fleet-shared peer secret this install accepts from LAN mesh peers.

    Read at request time from the gateway's config manager: `_ensure_mesh_token`
    mints AFTER `GatewayConfig` is constructed and swaps the `gateway:` dict, so
    `config.raw_gateway_cfg` can be stale for a first-boot mint. The raw section
    is the fallback for gateway objects that carry only that (stubs/tests).
    Non-string / empty values are treated as "absent" — never guessed at.
    """
    cm = getattr(gateway, "config_manager", None)
    raw = getattr(cm, "global_config", None)
    if isinstance(raw, dict):
        section = raw.get("gateway", {})
        if isinstance(section, dict):
            tok = section.get("mesh_token")
            if isinstance(tok, str) and tok:
                return tok
    raw_cfg = getattr(getattr(gateway, "config", None), "raw_gateway_cfg", None)
    if isinstance(raw_cfg, dict):
        tok = raw_cfg.get("mesh_token")
        if isinstance(tok, str) and tok:
            return tok
    return None


#: Request key under which a node credential's node_id is recorded by
#: :func:`require_bearer_auth`. Runtime mission routes read it through
#: :func:`node_principal` so a node can only act on its own queue.
NODE_PRINCIPAL_KEY = "navig.node_principal"


def node_tokens(gateway: Any) -> dict[str, str]:
    """node_id -> bearer token from ``gateway.auth.node_tokens``.

    A node credential exists so a worker machine can claim and complete *its own*
    missions without holding the installation-wide operator token. Read at request
    time, from the live config manager first — the same boot-order reason as
    :func:`gateway_mesh_token`. Malformed entries (non-string id or token, empty
    values) are ignored rather than guessed at.
    """
    cm = getattr(gateway, "config_manager", None)
    sources: list[Any] = [
        getattr(cm, "global_config", None),
        getattr(getattr(gateway, "config", None), "raw_gateway_cfg", None),
    ]
    for raw in sources:
        if not isinstance(raw, dict):
            continue
        section = raw.get("gateway") if isinstance(raw.get("gateway"), dict) else raw
        auth = section.get("auth") if isinstance(section, dict) else None
        tokens = auth.get("node_tokens") if isinstance(auth, dict) else None
        if not isinstance(tokens, dict):
            continue
        return {
            node_id: token
            for node_id, token in tokens.items()
            if isinstance(node_id, str) and node_id and isinstance(token, str) and token
        }
    return {}


def node_principal(request: Any) -> str | None:
    """The node_id this request authenticated as, or ``None`` for the operator token."""
    try:
        value = request.get(NODE_PRINCIPAL_KEY)
    except (AttributeError, TypeError):
        return None
    return value if isinstance(value, str) and value else None


def require_bearer_auth(
    request: web.Request,
    gateway: Any,
    allow_anonymous: bool = False,
    extra_tokens: tuple[str | None, ...] = (),
    allow_node_credentials: bool = False,
) -> web.Response | None:
    """Return 401/503 response when no accepted credential is presented.

    Args:
        allow_anonymous: If True, permit unauthenticated requests when no token
            is configured (used for local-only endpoints like the Rust bridge).
        extra_tokens: Additional accepted bearer secrets, each compared in
            constant time alongside the admin token. Exactly TWO routes pass
            the fleet-shared ``gateway.mesh_token`` here: the peer-forward
            target (`POST /llm/chat`) and `POST /mesh/ping` (the join flow's
            authenticated ping-back). Every other guarded route leaves this
            empty — the mesh secret must never unlock an admin-only endpoint. ``None``/empty entries are ignored;
            if NO credential is configured at all (no admin token and no
            extras) the request still fails closed with 503, exactly as
            before (Gate 0).
        allow_node_credentials: Also accept a per-node token from
            ``gateway.auth.node_tokens``. Only the runtime mission routes opt in;
            every admin route stays operator-only. On a match the node_id is
            stored on the request under :data:`NODE_PRINCIPAL_KEY`.
    """
    token = getattr(getattr(gateway, "config", None), "auth_token", None)
    accepted: list[str] = []
    if token:
        accepted.append(str(token))
    for extra in extra_tokens:
        if isinstance(extra, str) and extra:
            accepted.append(extra)
    nodes = node_tokens(gateway) if allow_node_credentials else {}

    if not accepted and not nodes:
        if allow_anonymous:
            return None  # local-only endpoints (e.g. the Rust bridge) opt in explicitly
        # The gateway mints and persists a token at startup (`server._ensure_auth_token`),
        # so a missing token is a FAILED MINT, not a first-boot choice. Fail closed with
        # an actionable error: previously this returned None, opening every guarded route
        # to anonymous callers whenever the mint broke.
        return json_error_response(
            "The gateway has no auth token — refusing to serve authenticated routes. "
            "Restart the gateway (`navig gateway restart`) and check `navig doctor` "
            "for the failed token mint.",
            status=503,
            code="auth_not_configured",
        )

    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        if allow_anonymous:
            return None  # Allow through without token if endpoint permits it
        return json_error_response(
            "Missing bearer token. The gateway's token is in your config — read it with "
            "`navig config get gateway.auth.token` and send it as "
            "`Authorization: Bearer <token>`. (The NAVIG CLI does this for you.)",
            status=401,
            code="unauthorized",
        )

    provided = header[len("Bearer ") :].strip()
    if not provided:
        return json_error_response("Invalid bearer token", status=401, code="unauthorized")
    for candidate in accepted:
        if hmac.compare_digest(provided, candidate):
            return None
    for node_id, candidate in nodes.items():
        if hmac.compare_digest(provided, candidate):
            request[NODE_PRINCIPAL_KEY] = node_id
            return None
    return json_error_response("Invalid bearer token", status=401, code="unauthorized")


def require_local_or_bearer(request: web.Request, gateway: Any) -> web.Response | None:
    """None for this machine's own client or a holder of the gateway token; else 401/503.

    For gateway-level routes that a page served from this port calls without a token
    (`/memory/review` and its data routes). "Without a token on 127.0.0.1" was written as
    "without a token": the listener is not always loopback-only, so every machine that
    could reach the port could read and rewrite what the agent knows about the operator.

    Local means the deck's local-desktop rule (:func:`is_trusted_local_caller`): a
    loopback socket, no relayed or tunneled traffic, and a browser Origin that is this
    machine's own UI — never a website's forged cross-origin request.
    """
    from navig.gateway.deck.auth import is_trusted_local_caller  # noqa: PLC0415

    if is_trusted_local_caller(request):
        return None
    return require_bearer_auth(request, gateway)
