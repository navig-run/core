"""The motivational lines the bot sends, editable from NAVIG OS.

    GET  /api/deck/habits/lines   {enabled, version, custom, groups: [{id, lines}]}
    POST /api/deck/habits/lines   {enabled?} and/or {groups: {id: [line]}, version}

The lines stay in the space's own ``sparks.txt``; its comments survive an edit.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from aiohttp import web

from navig.gateway.deck.routes.brain_data import _body, _err, _ok


def _file() -> Path:
    """The file the bot's last line came from, else the one beside the check-in tracker."""
    from navig.gateway.deck.routes.journal_entry import _tracker
    from navig.spaces import habit_tracker, sparks

    try:
        from navig.messaging.notify_operator import resolve_operator_chat_id

        chat = resolve_operator_chat_id()
    except Exception:  # noqa: BLE001 — no chat is a normal state
        chat = None
    known = habit_tracker.spark_file(int(chat)) if chat else None
    return known or _tracker().parent / sparks.SPARKS_FILE


def _state() -> dict[str, Any]:
    from navig.spaces import sparks

    return {"enabled": sparks.enabled(), **sparks.editor_state(_file())}


def _save(body: dict[str, Any]) -> dict[str, Any]:
    from navig.spaces import sparks

    groups, enabled = body.get("groups"), body.get("enabled")
    if groups is None and enabled is None:
        raise ValueError("nothing to change")
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    if groups is not None:
        if not isinstance(groups, dict) or not all(
            isinstance(v, list) and all(isinstance(ln, str) for ln in v) for v in groups.values()
        ):
            raise ValueError("groups must map a name to a list of lines")
        sparks.save_groups(_file(), groups, version=str(body.get("version") or ""))
    if enabled is not None:
        from navig.config import get_config_manager

        get_config_manager().set_global("habits.sparks.enabled", enabled)
    return _state()


async def handle_spark_lines_get(request: web.Request) -> web.Response:
    try:
        return _ok(await asyncio.to_thread(_state))
    except (OSError, ValueError) as exc:
        return _err(f"could not read the lines: {exc}", 500, code="unreadable")


async def handle_spark_lines_save(request: web.Request) -> web.Response:
    from navig.spaces.sparks import EditConflict

    body = await _body(request)
    try:
        return _ok(await asyncio.to_thread(_save, body))
    except EditConflict as exc:
        return _err(str(exc), 409, code="conflict")
    except ValueError as exc:
        return _err(str(exc), 400, code="invalid")
    except OSError as exc:
        return _err(f"could not save the lines: {exc}", 500, code="failed")
