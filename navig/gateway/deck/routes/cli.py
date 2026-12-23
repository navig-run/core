"""navig CLI console for the Deck API.

Powers the deck's game-style console: a command catalog for autocomplete, and a
streaming command runner that executes the navig CLI faithfully.

    GET  /api/deck/cli/commands   → command catalog (groups + flat + byPath)
    POST /api/deck/cli/exec       → run a navig command, stream output (SSE)

Safety: only commands whose first token is ``navig`` run. Classification and
approval go through the ONE composite authorization path — ``action_for_shell``
maps the command to a policy slug, then ``gateway.policy_check`` runs
policy → cooldown → ApprovalManager (fail-closed) → audit, with a server-derived
``deck_actor`` identity (never a client-settable header). ``never`` commands are
blocked up front with an explicit message, and a child spawned from here runs
with ``NAVIG_NONINTERACTIVE=1`` so a confirmation prompt in the child fails
closed instead of hanging on stdin nobody can answer.

Registered in ``navig/gateway/deck/__init__.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import sys

from navig.core.aio_subprocess import STREAM_LIMIT, kill_process_tree

try:
    from aiohttp import web
except ImportError:
    web = None

logger = logging.getLogger(__name__)

# Output caps — protect the deck and the daemon from a runaway command.
_MAX_LINES = 5000
_MAX_BYTES = 2 * 1024 * 1024
_DEFAULT_TIMEOUT = 120
_MAX_TIMEOUT = 600
_WAITING_PING_SECS = 15  # keep the stream warm while parked on approval

_schema_cache: dict | None = None


def _ok(data: object, status: int = 200) -> "web.Response":
    return web.json_response({"ok": True, "data": data}, status=status)


def _err(msg: str, status: int = 500) -> "web.Response":
    return web.json_response({"ok": False, "error": msg}, status=status)


def _gateway(request: "web.Request"):
    return request.app.get("gateway") if hasattr(request, "app") else None


# ── Command catalog ──────────────────────────────────────────


def _build_catalog() -> dict:
    """Reshape get_schema() into {groups, flat, byPath}. Never raises."""
    try:
        from navig.cli.registry import get_schema

        schema = get_schema()
    except Exception:
        logger.debug("cli schema load failed", exc_info=True)
        return {"groups": [], "flat": [], "byPath": {}}

    by_path: dict[str, dict] = {}
    for cmd in schema.get("commands", []) or []:
        if not isinstance(cmd, dict):
            continue
        path = str(cmd.get("path", "")).strip()
        if not path:
            continue
        by_path[path] = {
            "examples": cmd.get("examples", []) or [],
            "tags": cmd.get("tags", []) or [],
        }

    return {
        "groups": schema.get("groups", []) or [],
        "flat": schema.get("flat_commands", []) or [],
        "byPath": by_path,
    }


async def handle_deck_cli_commands(request: "web.Request") -> "web.Response":
    """Return the navig command catalog (process-cached; static per daemon run)."""
    global _schema_cache
    if _schema_cache is None or request.rel_url.query.get("fresh") == "1":
        _schema_cache = _build_catalog()
    return _ok(_schema_cache)


# ── Command execution (streaming) ────────────────────────────


async def handle_deck_cli_exec(request: "web.Request") -> "web.Response":
    """Run a navig command and stream output as an event-stream.

    Frames (one JSON object per `data:` line):
        {"type":"status","stage":...}
        {"type":"out","line":...}  {"type":"err","line":...}
        {"type":"exit","code":...}
    """
    from navig.gateway.middleware import cors_headers_for
    from navig.platform import paths

    try:
        body = await request.json()
    except Exception:
        body = {}
    command = str(body.get("command", "")).strip()
    try:
        timeout = int(body.get("timeout") or _DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = _DEFAULT_TIMEOUT
    timeout = max(1, min(timeout, _MAX_TIMEOUT))

    resp = web.StreamResponse(
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **cors_headers_for(request),
        }
    )
    await resp.prepare(request)

    async def send(obj: dict) -> bool:
        try:
            await resp.write(f"data: {json.dumps(obj)}\n\n".encode())
            return True
        except Exception:
            return False

    # ── Parse + guard ────────────────────────────────────────
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        await send({"type": "err", "line": f"parse error: {exc}"})
        await send({"type": "exit", "code": -2})
        return resp
    if not argv:
        await send({"type": "exit", "code": -2})
        return resp
    if argv[0] != "navig":
        await send({"type": "err", "line": "Only `navig …` commands are allowed in this console."})
        await send({"type": "exit", "code": -2})
        return resp

    sub = " ".join(argv[1:]).strip()
    gw = _gateway(request)

    # ── Classify + ONE approval path (policy_check: the composite) ──
    from navig.gateway.deck.routes._enforce import action_for_shell, deck_actor

    await send({"type": "status", "stage": "classifying"})
    slug, level = action_for_shell(sub, "cli.exec", gw=gw)
    if level == "never":
        # Explicit fast block for a clear message, before any policy machinery runs.
        await send({"type": "err", "line": f"Blocked: '{command}' is a never-allow command."})
        await send({"type": "exit", "code": -2})
        return resp

    checker = getattr(gw, "policy_check", None) if gw is not None else None
    if checker is None:
        # No policy, no approval manager, no audit — fail closed, do not spawn.
        await send({"type": "err", "line": "authorization unavailable (gateway not wired)"})
        await send({"type": "exit", "code": -2})
        return resp

    # Server-derived identity — the client-settable X-Actor header is never consulted.
    actor = deck_actor(request)
    if level == "dangerous":
        await send({"type": "status", "stage": "pending_approval", "level": level, "command": command})

    # One approval wait: policy → cooldown → approval manager (fail-closed) → audit.
    # Keep the stream warm with a status ping while the decision pends elsewhere.
    # policy_check writes the audit record itself — never double-audit here.
    check_task = asyncio.ensure_future(checker(slug, actor, raw_input=sub))
    while True:
        try:
            block = await asyncio.wait_for(asyncio.shield(check_task), timeout=_WAITING_PING_SECS)
            break
        except asyncio.TimeoutError:
            if not await send({"type": "status", "stage": "waiting", "level": level}):
                check_task.cancel()
                return resp

    if block is not None:
        # A 403/429 Response from policy_check — translate it into SSE frames.
        try:
            payload = json.loads(block.body) if block.body else {}
        except Exception:
            payload = {}
        await send({"type": "err", "line": str(payload.get("error") or "authorization denied")})
        await send({"type": "exit", "code": -2})
        return resp

    # ── Spawn + stream ───────────────────────────────────────
    env = {**os.environ, "NO_COLOR": "1", "NAVIG_NONINTERACTIVE": "1", "PYTHONUNBUFFERED": "1"}
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "navig", *argv[1:],
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(paths.config_dir()),
            env=env,
            # Without this the pipes keep asyncio's 64 KiB line limit, and ONE long line
            # (any `navig … --json` payload) makes readline() raise instead of returning —
            # killing the pump mid-command. _MAX_BYTES below is the real output cap.
            limit=STREAM_LIMIT,
        )
    except Exception as exc:
        await send({"type": "err", "line": f"failed to launch: {exc}"})
        await send({"type": "exit", "code": -3})
        return resp

    await send({"type": "status", "stage": "running", "pid": proc.pid})

    counters = {"lines": 0, "bytes": 0, "stop": False}

    async def pump(stream, kind: str) -> None:
        while not counters["stop"]:
            raw = await stream.readline()
            if not raw:
                break
            counters["lines"] += 1
            # Cap BEFORE sending: one line can be up to STREAM_LIMIT (8 MiB), so a
            # post-send check let a single long line through whole.
            remaining = max(_MAX_BYTES - counters["bytes"], 0)
            over = len(raw) > remaining
            if over:
                raw = raw[:remaining]
            counters["bytes"] += len(raw)
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if not await send({"type": kind, "line": line}):
                counters["stop"] = True
                break
            if over or counters["lines"] >= _MAX_LINES or counters["bytes"] >= _MAX_BYTES:
                counters["stop"] = True
                await send({"type": "status", "stage": "truncated"})
                break

    code = 0
    try:
        await asyncio.wait_for(
            asyncio.gather(pump(proc.stdout, "out"), pump(proc.stderr, "err")),
            timeout=timeout,
        )
        if counters["stop"]:
            # A bare proc.kill() signals only `python -m navig`; a command that shelled out
            # (ssh, pg_dump, mysqldump…) would leave its grandchildren running against live
            # infra. kill_process_tree kills the tree AND reaps.
            await kill_process_tree(proc)
            code = proc.returncode if proc.returncode is not None else -1
        else:
            code = await proc.wait()
    except asyncio.TimeoutError:
        await kill_process_tree(proc)
        await send({"type": "err", "line": f"timed out after {timeout}s — killed."})
        code = -1
    except Exception as exc:
        # Any other stream failure (a decode error, a pump crash) left the child RUNNING
        # and unreaped — this path used to neither kill nor wait, so every such error
        # orphaned a navig subprocess for the life of the daemon.
        logger.debug("cli exec stream error", exc_info=True)
        await kill_process_tree(proc)
        await send({"type": "err", "line": f"stream error: {exc}"})
        code = -3

    await send({"type": "exit", "code": code})
    return resp
