"""Deck endpoints for the Windows context-menu manager.

These are the routes the NAVIG OS page calls; they render, they do not decide.
Every validation lives in :mod:`navig.contextmenu`, so the page, the CLI and the MCP
tools share one policy and one transaction log.

::

    GET  /api/deck/contextmenu/inventory?context=files
    GET  /api/deck/contextmenu/profiles
    GET  /api/deck/contextmenu/status
    GET  /api/deck/contextmenu/history?limit=20
    POST /api/deck/contextmenu/plan        {"profile": "..."} | {"entry": "...", "action": "hide"}
    POST /api/deck/contextmenu/apply       {"profile"|"entry", "confirm": true}
    POST /api/deck/contextmenu/verify      {"transaction": "..."}
    POST /api/deck/contextmenu/rollback    {"transaction": "...", "confirm": true}

Mutating routes require ``"confirm": true`` in the body *and* a local request. The
deck's auth middleware already guards the whole app, but a browser that holds a
valid key is not the same thing as an operator sitting at this machine — and this
capability writes the shell's registry. Remote callers get an explicit refusal,
not a silent no-op.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

try:
    from aiohttp import web
except ImportError:  # pragma: no cover
    web = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _err(message: str, status: int = 500, *, code: str = "error") -> "web.Response":
    return web.json_response({"ok": False, "error": message, "code": code}, status=status)


def register_contextmenu_routes(app: "web.Application") -> None:
    """Mount the context-menu routes on *app* (no-op without aiohttp)."""
    if web is None:  # pragma: no cover — aiohttp is a hard dep of the gateway
        return
    app.router.add_get("/api/deck/contextmenu/inventory", handle_contextmenu_inventory)
    app.router.add_get("/api/deck/contextmenu/profiles", handle_contextmenu_profiles)
    app.router.add_get("/api/deck/contextmenu/status", handle_contextmenu_status)
    app.router.add_get("/api/deck/contextmenu/history", handle_contextmenu_history)
    app.router.add_post("/api/deck/contextmenu/plan", handle_contextmenu_plan)
    app.router.add_post("/api/deck/contextmenu/apply", handle_contextmenu_apply)
    app.router.add_post("/api/deck/contextmenu/verify", handle_contextmenu_verify)
    app.router.add_post("/api/deck/contextmenu/rollback", handle_contextmenu_rollback)
    app.router.add_post("/api/deck/contextmenu/switch", handle_contextmenu_switch)


# ─── Guards ──────────────────────────────────────────────────────────────────


def _require_windows() -> "web.Response | None":
    if sys.platform != "win32":
        return _err(
            "context menus are a Windows capability; this brain runs on "
            f"{sys.platform}",
            status=400,
            code="windows_only",
        )
    return None


def _is_local(request: "web.Request") -> bool:
    """Loopback-only check for the mutating routes.

    Behind a reverse proxy ``remote`` is the proxy's address, so a proxied request
    is treated as remote — failing closed is the only safe default for a route that
    edits the host registry.
    """
    remote = (request.remote or "").strip()
    return remote in {"127.0.0.1", "::1", "localhost", ""} or remote.startswith("127.")


def _confirm_required(request: "web.Request") -> "web.Response | None":
    if not _is_local(request):
        return _err(
            "registry changes must come from this machine; remote callers may read "
            "and plan, not apply",
            status=403,
            code="local_only",
        )
    return None


async def _body(request: "web.Request") -> tuple[dict[str, Any] | None, "web.Response | None"]:
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return None, _err("invalid JSON body", status=400, code="bad_request")
    if not isinstance(payload, dict):
        return None, _err("body must be a JSON object", status=400, code="bad_request")
    return payload, None


# ─── Read-only handlers ──────────────────────────────────────────────────────


async def handle_contextmenu_inventory(request: "web.Request") -> "web.Response":
    blocked = _require_windows()
    if blocked:
        return blocked
    try:
        from navig.contextmenu import audit  # noqa: PLC0415
        from navig.contextmenu.model import Context  # noqa: PLC0415

        payload = audit().to_dict()
        wanted = (request.query.get("context") or "").strip()
        if wanted:
            try:
                context = Context(wanted)
            except ValueError:
                return _err(
                    f"unknown context {wanted!r}",
                    status=400,
                    code="bad_context",
                )
            payload["entries"] = [
                entry
                for entry in payload["entries"]
                if entry["context"] == context.value
                or context.value in (entry.get("extra", {}).get("contexts") or [])
            ]
        payload["ok"] = True
        payload["count"] = len(payload["entries"])
        return web.json_response(payload)
    except Exception as exc:  # noqa: BLE001
        logger.exception("contextmenu inventory failed")
        return _err(str(exc))


async def handle_contextmenu_profiles(request: "web.Request") -> "web.Response":  # noqa: ARG001
    from navig.contextmenu.policy import BUILTIN_PROFILES  # noqa: PLC0415
    from navig.contextmenu.store import Store  # noqa: PLC0415

    profiles = [p.to_dict() for p in BUILTIN_PROFILES.values()]
    profiles += [p.to_dict() for p in Store().load_custom_profiles()]
    return web.json_response({"ok": True, "profiles": profiles})


async def handle_contextmenu_status(request: "web.Request") -> "web.Response":  # noqa: ARG001
    from navig.contextmenu.store import Store  # noqa: PLC0415
    from navig.contextmenu.transaction import status  # noqa: PLC0415

    return web.json_response({"ok": True, **status(store=Store())})


async def handle_contextmenu_history(request: "web.Request") -> "web.Response":
    from navig.contextmenu.store import Store  # noqa: PLC0415
    from navig.contextmenu.transaction import history  # noqa: PLC0415

    try:
        limit = max(1, min(int(request.query.get("limit", "20")), 100))
    except ValueError:
        limit = 20
    return web.json_response({"ok": True, "transactions": history(store=Store(), limit=limit)})


# ─── Planning ────────────────────────────────────────────────────────────────


def _profile_for(payload: dict[str, Any]) -> Any:
    """Build the profile to plan: a named one, or one ad-hoc entry change."""
    from navig.contextmenu import audit  # noqa: PLC0415
    from navig.contextmenu.inventory import find_entry  # noqa: PLC0415
    from navig.contextmenu.policy import Intent, Profile  # noqa: PLC0415

    entry_selector = str(payload.get("entry") or "").strip()
    if not entry_selector:
        return str(payload.get("profile") or "developer-optimized")
    action = str(payload.get("action") or "hide").lower()
    if action not in ("hide", "show", "rename"):
        raise ValueError(f"unknown action {action!r}")
    entry = find_entry(audit().entries, entry_selector)
    if entry is None:
        raise LookupError(f"no entry matches {entry_selector!r}")
    return Profile(
        id=f"deck-{action}",
        label=f"{action.title()} one command",
        description="Single-entry change requested from NAVIG OS.",
        intents=[
            Intent(action, f"id:{entry.id}", label=str(payload.get("label") or ""), exact=True)
        ],
        builtin=False,
    )


async def handle_contextmenu_plan(request: "web.Request") -> "web.Response":
    blocked = _require_windows()
    if blocked:
        return blocked
    payload, error = await _body(request)
    if error:
        return error
    try:
        from navig.contextmenu import build_plan  # noqa: PLC0415
        from navig.contextmenu.store import Store  # noqa: PLC0415

        plan = build_plan(_profile_for(payload), store=Store())
    except KeyError as exc:  # before LookupError: KeyError IS a LookupError
        return _err(str(exc), status=404, code="unknown_profile")
    except LookupError as exc:
        return _err(str(exc), status=404, code="unknown_entry")
    except ValueError as exc:
        return _err(str(exc), status=400, code="bad_request")
    body = plan.to_dict(include_before=False)
    body["ok"] = True
    return web.json_response(body)


async def handle_contextmenu_apply(request: "web.Request") -> "web.Response":
    blocked = _require_windows()
    if blocked:
        return blocked
    guard = _confirm_required(request)
    if guard:
        return guard
    payload, error = await _body(request)
    if error:
        return error
    if payload.get("confirm") is not True:
        return _err(
            "apply requires \"confirm\": true after reviewing the plan",
            status=400,
            code="confirmation_required",
        )
    try:
        from navig.contextmenu import apply, build_plan  # noqa: PLC0415
        from navig.contextmenu.store import Store  # noqa: PLC0415
        from navig.contextmenu.transaction import Refused  # noqa: PLC0415

        store = Store()
        plan = build_plan(_profile_for(payload), store=store)
        result = apply(plan, store=store, confirm=True)
    except Refused as exc:
        return _err(str(exc), status=409, code=exc.code)
    except KeyError as exc:  # before LookupError: KeyError IS a LookupError
        return _err(str(exc), status=404, code="unknown_profile")
    except LookupError as exc:
        return _err(str(exc), status=404, code="unknown_entry")
    except ValueError as exc:
        return _err(str(exc), status=400, code="bad_request")
    return web.json_response({"ok": True, **result.to_dict()})


async def handle_contextmenu_verify(request: "web.Request") -> "web.Response":
    blocked = _require_windows()
    if blocked:
        return blocked
    payload, error = await _body(request)
    if error:
        return error
    from navig.contextmenu.store import Store  # noqa: PLC0415
    from navig.contextmenu.transaction import Transaction, verify  # noqa: PLC0415

    store = Store()
    tx_id = str(payload.get("transaction") or "").strip()
    try:
        record = store.load_transaction(tx_id) if tx_id else store.latest_transaction()
    except KeyError as exc:
        return _err(str(exc), status=404, code="unknown_transaction")
    if record is None:
        return _err("nothing has been applied yet", status=404, code="no_transaction")
    return web.json_response(
        {"ok": True, "transaction": record["id"], **verify(Transaction.from_dict(record))}
    )


async def handle_contextmenu_rollback(request: "web.Request") -> "web.Response":
    blocked = _require_windows()
    if blocked:
        return blocked
    guard = _confirm_required(request)
    if guard:
        return guard
    payload, error = await _body(request)
    if error:
        return error
    if payload.get("confirm") is not True:
        return _err(
            "rollback requires \"confirm\": true", status=400, code="confirmation_required"
        )
    from navig.contextmenu.store import Store  # noqa: PLC0415
    from navig.contextmenu.transaction import Refused, rollback  # noqa: PLC0415

    try:
        result = rollback(
            str(payload.get("transaction") or "").strip() or None,
            store=Store(),
            force=bool(payload.get("force")),
            confirm=True,
        )
    except Refused as exc:
        return _err(str(exc), status=409, code=exc.code)
    except KeyError as exc:
        return _err(str(exc), status=404, code="unknown_transaction")
    return web.json_response({"ok": True, **result.to_dict()})


async def handle_contextmenu_switch(request: "web.Request") -> "web.Response":
    """Show or hide the whole `NAVIG Tools` submenu — the one on/off switch.

    Same contract as every other mutation here: Windows only, local caller only,
    `"confirm": true`, and the change is a journaled transaction like any other.
    """
    blocked = _require_windows()
    if blocked:
        return blocked
    guard = _confirm_required(request)
    if guard:
        return guard
    payload, error = await _body(request)
    if error:
        return error
    if payload.get("confirm") is not True:
        return _err(
            'switching the menu requires "confirm": true',
            status=400,
            code="confirmation_required",
        )
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        return _err('"enabled" must be true or false', status=400, code="bad_request")
    try:
        from navig.contextmenu.registry import default_backend  # noqa: PLC0415
        from navig.contextmenu.store import Store  # noqa: PLC0415
        from navig.contextmenu.toolkit import switch_edits  # noqa: PLC0415
        from navig.contextmenu.transaction import (  # noqa: PLC0415
            apply,
            build_edit_plan,
        )

        backend = default_backend()
        edits = switch_edits(enabled=enabled, backend=backend)
        if not edits:
            return web.json_response({"ok": True, "changed": 0, "enabled": enabled})
        store = Store()
        plan = build_edit_plan(
            edits,
            profile=f"submenu-{'enable' if enabled else 'disable'}",
            backend=backend,
        )
        result = apply(plan, backend=backend, store=store, confirm=True)
    except ValueError as exc:
        return _err(str(exc), status=400, code="bad_request")
    return web.json_response(
        {"ok": True, "changed": result.applied, "enabled": enabled, **result.to_dict()}
    )