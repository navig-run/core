"""Windows context-menu MCP tools.

Five structured operations over :mod:`navig.contextmenu` — audit, plan, apply,
verify, rollback — plus a status read. They exist so an agent never has to compose
a registry-editing script for routine menu management:

* ``audit``/``plan`` are read-only and answer with the same data the CLI and the OS
  page use (one engine, three surfaces).
* ``apply``/``rollback`` mutate the registry. They are classified ``dangerous`` in
  :func:`register`, so the MCP server's approval gate holds them, and each one also
  refuses to run without an explicit ``confirm`` argument. Two locks, because a
  gate is only as good as every path that reaches the capability.
* ``verify`` re-reads the registry and reports mismatches; it never "fixes" them.

Nothing here accepts a raw registry path. A caller names a profile or an entry id
that the engine already discovered, and the engine decides which keys that means.
"""

from __future__ import annotations

import sys
from typing import Any

_TOOLS: dict[str, dict] = {
    "desktop_context_menu_audit": {
        "name": "desktop_context_menu_audit",
        "description": (
            "Read-only. Enumerate Windows Explorer context-menu registrations "
            "(files, folders, folder background, drives, navigation pane), with "
            "owner, handler type, enabled state, broken targets and duplicates. "
            "Returns the entries as a list. Changes nothing and never loads a shell "
            "extension. Use this first to see "
            "what is there; use desktop_context_menu_plan to preview a change."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "context": {
                    "type": "string",
                    "enum": ["files", "folders", "folder_background", "drives", "navigation_pane"],
                    "description": "Only report entries that apply to this context.",
                },
            },
            "required": [],
        },
    },
    "desktop_context_menu_plan": {
        "name": "desktop_context_menu_plan",
        "description": (
            "Read-only. Resolve a context-menu profile against this machine and "
            "return the exact registry edits it would make, the before/after diff, "
            "and every intent or item that could not be applied with the reason. "
            "Use before desktop_context_menu_apply, which makes exactly these edits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {
                    "type": "string",
                    "description": "Profile id: windows-default, developer-optimized, minimal, or a custom id.",
                    "default": "developer-optimized",
                },
            },
            "required": [],
        },
    },
    "desktop_context_menu_apply": {
        "name": "desktop_context_menu_apply",
        "description": (
            "DANGEROUS. Snapshot the affected registry values, apply the selected "
            "profile (or one entry change), verify it, and record a reversible "
            "transaction. Returns the transaction id and what changed. Requires "
            "confirm=true. Never uninstalls an application. "
            "Run desktop_context_menu_plan first; undo with desktop_context_menu_rollback."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {
                    "type": "string",
                    "default": "developer-optimized",
                    "description": "Profile id to apply.",
                },
                "entry": {
                    "type": "string",
                    "description": "Entry id or unique label fragment, to change a single command instead of a profile.",
                },
                "action": {
                    "type": "string",
                    "enum": ["hide", "show", "rename"],
                    "description": "With `entry`: the single change to make.",
                },
                "label": {
                    "type": "string",
                    "description": "With action=rename: the new display label.",
                },
                "confirm": {
                    "type": ["boolean", "string"],
                    "default": False,
                    "description": "Must be true. Confirms the operator reviewed the plan.",
                },
            },
            "required": ["confirm"],
        },
    },
    "desktop_context_menu_verify": {
        "name": "desktop_context_menu_verify",
        "description": (
            "Read-only. Re-read the registry and confirm a recorded transaction is "
            "still in place. Returns each mismatch; never repairs them. Use after "
            "desktop_context_menu_apply; desktop_context_menu_rollback undoes a transaction."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "transaction": {
                    "type": "string",
                    "description": "Transaction id; defaults to the latest applied one.",
                }
            },
            "required": [],
        },
    },
    "desktop_context_menu_rollback": {
        "name": "desktop_context_menu_rollback",
        "description": (
            "DANGEROUS. Restore the registry values a transaction replaced. Refuses "
            "when the registry changed since (drift) unless force=true. Returns the "
            "restored values. Requires "
            "confirm=true. Menu rollback never recovers a file deleted by a "
            "destructive command. Use desktop_context_menu_verify first to see drift."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "transaction": {
                    "type": "string",
                    "description": "Transaction id; defaults to the latest applied one.",
                },
                "confirm": {
                    "type": ["boolean", "string"],
                    "default": False,
                    "description": "Must be true.",
                },
                "force": {
                    "type": ["boolean", "string"],
                    "default": False,
                    "description": "Roll back even when the live registry drifted.",
                },
            },
            "required": ["confirm"],
        },
    },
    "desktop_context_menu_status": {
        "name": "desktop_context_menu_status",
        "description": (
            "Read-only. Where the manager keeps its backups, how many transactions "
            "exist, whether a rollback is available, and the current inventory counts. "
            "Returns these as one summary. Use desktop_context_menu_audit for the "
            "full entry list."
        ),
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
}


def register(server: Any) -> None:
    """Register the context-menu tools on *server*."""
    server.tools.update(_TOOLS)
    server._tool_handlers.update(
        {
            "desktop_context_menu_audit": _tool_audit,
            "desktop_context_menu_plan": _tool_plan,
            "desktop_context_menu_apply": _tool_apply,
            "desktop_context_menu_verify": _tool_verify,
            "desktop_context_menu_rollback": _tool_rollback,
            "desktop_context_menu_status": _tool_status,
        }
    )
    if not hasattr(server, "_tool_safety"):
        server._tool_safety = {}
    server._tool_safety.update(
        {
            # Mutating the shell's registry is a system-configuration change: the
            # gate must hold it on every surface, not just the CLI's --yes.
            "desktop_context_menu_apply": "dangerous",
            "desktop_context_menu_rollback": "dangerous",
            "desktop_context_menu_audit": "safe",
            "desktop_context_menu_plan": "safe",
            "desktop_context_menu_verify": "safe",
            "desktop_context_menu_status": "safe",
        }
    )


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _windows_only(tool_name: str) -> dict[str, Any] | None:
    if sys.platform != "win32":
        return {"error": "windows_only", "tool": tool_name, "platform": sys.platform}
    return None


def _coerce_bool(value: object, default: bool = False) -> bool:
    """Coerce an MCP boolean argument — see navig.mcp.tools._args.coerce_bool.

    Kept as a module-local name so call sites read unchanged; the truth table lives in
    one place (a hand-rolled copy here would disagree with every other tool about
    numbers and the string "0", which is exactly the drift `quality` gates on).
    """
    from navig.mcp.tools._args import coerce_bool

    return coerce_bool(value, default)


def _confirmed(arguments: dict[str, Any], tool_name: str) -> dict[str, Any] | None:
    """Refuse a mutating call the caller did not confirm.

    The MCP safety classification already holds these tools for human approval;
    this second check makes the requirement visible *in the tool contract*, so an
    agent that skips the confirmation gets a teachable error instead of a write.
    """
    if _coerce_bool(arguments.get("confirm"), False):
        return None
    return {
        "error": "confirmation_required",
        "tool": tool_name,
        "detail": (
            "call desktop_context_menu_plan, review the diff, then re-call with "
            "confirm=true"
        ),
    }


# ─── Handlers ────────────────────────────────────────────────────────────────


def _tool_audit(arguments: dict[str, Any]) -> dict[str, Any]:
    blocked = _windows_only("desktop_context_menu_audit")
    if blocked:
        return blocked
    from navig.contextmenu import audit
    from navig.contextmenu.model import Context

    inventory = audit()
    payload = inventory.to_dict()
    wanted = str(arguments.get("context") or "").strip()
    if wanted:
        try:
            context = Context(wanted)
        except ValueError:
            return {
                "error": "bad_context",
                "detail": f"unknown context {wanted!r}",
                "valid": [c.value for c in Context],
            }
        payload["entries"] = [
            e
            for e in payload["entries"]
            if e["context"] == context.value
            or context.value in (e.get("extra", {}).get("contexts") or [])
        ]
        payload["count"] = len(payload["entries"])
    return payload


def _tool_plan(arguments: dict[str, Any]) -> dict[str, Any]:
    blocked = _windows_only("desktop_context_menu_plan")
    if blocked:
        return blocked
    from navig.contextmenu import build_plan
    from navig.contextmenu.store import Store

    profile = str(arguments.get("profile") or "developer-optimized")
    try:
        plan = build_plan(profile, store=Store())
    except KeyError as exc:
        return {"error": "unknown_profile", "detail": str(exc)}
    return plan.to_dict(include_before=False)


def _tool_apply(arguments: dict[str, Any]) -> dict[str, Any]:
    blocked = _windows_only("desktop_context_menu_apply")
    if blocked:
        return blocked
    refused = _confirmed(arguments, "desktop_context_menu_apply")
    if refused:
        return refused

    from navig.contextmenu import apply, audit, build_plan
    from navig.contextmenu.inventory import find_entry as _find
    from navig.contextmenu.policy import Intent, Profile
    from navig.contextmenu.store import Store
    from navig.contextmenu.transaction import Refused

    store = Store()
    entry_selector = str(arguments.get("entry") or "").strip()
    try:
        if entry_selector:
            action = str(arguments.get("action") or "hide").lower()
            if action not in ("hide", "show", "rename"):
                return {"error": "bad_action", "valid": ["hide", "show", "rename"]}
            entry = _find(audit().entries, entry_selector)
            if entry is None:
                return {"error": "unknown_entry", "detail": f"no entry matches {entry_selector!r}"}
            profile = Profile(
                id=f"mcp-{action}",
                label=f"MCP {action}",
                description="Single-entry change requested over MCP.",
                intents=[
                    Intent(action, f"id:{entry.id}", label=str(arguments.get("label") or ""), exact=True)
                ],
                builtin=False,
            )
            plan = build_plan(profile, store=store)
        else:
            plan = build_plan(str(arguments.get("profile") or "developer-optimized"), store=store)
        result = apply(plan, store=store, confirm=True)
    except Refused as exc:
        return {"error": exc.code, "detail": str(exc)}
    except KeyError as exc:
        return {"error": "unknown_profile", "detail": str(exc)}
    return result.to_dict()


def _tool_verify(arguments: dict[str, Any]) -> dict[str, Any]:
    blocked = _windows_only("desktop_context_menu_verify")
    if blocked:
        return blocked
    from navig.contextmenu.store import Store
    from navig.contextmenu.transaction import Transaction, verify

    store = Store()
    tx_id = str(arguments.get("transaction") or "").strip()
    try:
        payload = store.load_transaction(tx_id) if tx_id else store.latest_transaction()
    except KeyError as exc:
        return {"error": "unknown_transaction", "detail": str(exc)}
    if payload is None:
        return {"ok": False, "error": "no_transaction", "detail": "nothing has been applied yet"}
    report = verify(Transaction.from_dict(payload))
    return {"transaction": payload["id"], "status": payload.get("status"), **report}


def _tool_rollback(arguments: dict[str, Any]) -> dict[str, Any]:
    blocked = _windows_only("desktop_context_menu_rollback")
    if blocked:
        return blocked
    refused = _confirmed(arguments, "desktop_context_menu_rollback")
    if refused:
        return refused

    from navig.contextmenu.store import Store
    from navig.contextmenu.transaction import Refused, rollback

    tx_id = str(arguments.get("transaction") or "").strip() or None
    force = _coerce_bool(arguments.get("force"), False)
    try:
        result = rollback(tx_id, store=Store(), force=force, confirm=True)
    except Refused as exc:
        return {"error": exc.code, "detail": str(exc)}
    except KeyError as exc:
        return {"error": "unknown_transaction", "detail": str(exc)}
    return result.to_dict()


def _tool_status(arguments: dict[str, Any]) -> dict[str, Any]:  # noqa: ARG001 — no args
    from navig.contextmenu.inventory import audit
    from navig.contextmenu.store import Store
    from navig.contextmenu.transaction import status

    payload: dict[str, Any] = {"manager": status(store=Store())}
    if sys.platform == "win32":
        payload["inventory"] = audit().stats
    else:
        payload["inventory"] = {"note": "inventory requires Windows"}
    return payload
