"""Daemon lifecycle and formation endpoints."""

import asyncio
import re
import subprocess
import sys

from navig.core.background import spawn
from navig.debug_logger import get_debug_logger
from navig.gateway.routes.common import (
    json_error_response,
    json_ok,
    require_bearer_auth,
)

logger = get_debug_logger()


def register(app, gateway):
    app.router.add_get("/api/daemon/status", _daemon_status(gateway))
    app.router.add_post("/api/daemon/start", _daemon_start(gateway))
    app.router.add_post("/api/daemon/stop", _daemon_stop(gateway))
    app.router.add_post("/api/daemon/restart", _daemon_restart(gateway))
    app.router.add_post("/api/formation/start", _formation_start(gateway))


async def _run_service_action(action: str, *, timeout_seconds: float = 30.0) -> tuple[bool, str, str]:
    """Run `navig service <action>` and normalize outcome for API responses."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "navig",
        "service",
        action,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        process.kill()
        return (False, f"Timed out while executing `navig service {action}`", "timeout")

    output = (stdout.decode("utf-8", errors="ignore") + "\n" + stderr.decode("utf-8", errors="ignore")).strip()
    lowered = output.lower()

    if action == "start":
        if "already running" in lowered:
            return (True, "Daemon already running", "noop_already_running")
        if process.returncode == 0:
            return (True, "Daemon started", "started")
        return (False, output or "Failed to start daemon", "start_failed")

    if action == "stop":
        if "is not running" in lowered or "already stopped" in lowered:
            return (True, "Daemon already stopped", "noop_already_stopped")
        if process.returncode == 0:
            return (True, "Daemon stopped", "stopped")
        return (False, output or "Failed to stop daemon", "stop_failed")

    if action == "restart":
        if process.returncode == 0:
            return (True, "Daemon restarted", "restarted")
        return (False, output or "Failed to restart daemon", "restart_failed")

    return (False, f"Unsupported action: {action}", "unsupported_action")


def _run_restart_task() -> tuple[bool, str]:
    """`schtasks /run` the on-demand restart task (Windows). Seam for tests."""
    from navig.daemon.service_manager import task_scheduler_run_restart

    return task_scheduler_run_restart()


def _daemon_start(gw):
    async def h(request):
        auth = require_bearer_auth(request, gw)
        if auth is not None:
            return auth

        actor = request.headers.get("X-Actor", request.remote or "unknown")
        block = await gw.policy_check("system.start", actor)
        if block is not None:
            return block

        logger.info("Daemon start requested via /api/daemon/start by actor=%s", actor)
        ok, message, result_code = await _run_service_action("start")
        if ok:
            resp = json_ok({"ok": True, "status": "started", "message": message, "result_code": result_code})
        else:
            resp = json_error_response(
                "Failed to start daemon",
                status=500,
                code="daemon_start_failed",
                details={"message": message, "result_code": result_code},
            )
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp

    return h


def _engine_facts() -> dict:
    """What a manager surface needs to show and control the engine.

    Additive to the original status body. Every field is best-effort and ``None``
    means "could not tell" — never a guessed healthy value.
    """
    facts: dict = {
        "version": None,
        "uptimeSeconds": None,
        "supervisesBot": None,
        "supervisesGateway": None,
        "serviceInstalled": None,
        "restartAvailable": None,
        "platform": sys.platform,
    }
    try:
        from navig import __version__

        facts["version"] = __version__
    except Exception:  # noqa: BLE001
        pass
    try:
        from navig.daemon.supervisor import NavigDaemon

        pid = NavigDaemon.read_pid()
        if pid:
            import time

            import psutil

            facts["uptimeSeconds"] = max(0, int(time.time() - psutil.Process(pid).create_time()))
    except Exception:  # noqa: BLE001
        pass
    try:
        from navig.daemon import launch

        facts["supervisesBot"] = launch.supervisor_runs_the_bot() is not None
        facts["supervisesGateway"] = launch.supervisor_runs_the_gateway() is not None
        facts["serviceInstalled"] = launch.service_is_installed()
    except Exception:  # noqa: BLE001
        pass
    if sys.platform == "win32":
        try:
            from navig.daemon.service_manager import task_scheduler_restart_task_installed

            facts["restartAvailable"] = task_scheduler_restart_task_installed()
        except Exception:  # noqa: BLE001
            pass
    else:
        facts["restartAvailable"] = True
    return facts


def _daemon_status(gw):
    async def h(request):
        daemon_status_value = "UNKNOWN"
        try:
            from navig.daemon.supervisor import NavigDaemon

            daemon_status_value = "UP" if NavigDaemon.is_running() else "DOWN"
        except Exception:  # noqa: BLE001
            daemon_status_value = "UNKNOWN"

        # 1. Active formation
        active_formation = None
        try:
            from navig.formations.registry import get_registry

            formation = get_registry().get_active()
            if formation:
                active_formation = formation.name
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        # 2. Active Nodes
        nodes = []
        try:
            # list_peers() lives on NodeRegistry, NOT on MeshDiscovery — calling it on the
            # discovery object raised AttributeError, which the `except Exception: pass`
            # below swallowed, so this endpoint reported `nodes: []` on EVERY call no
            # matter how many peers were online. server.py keeps the registry alongside
            # the discovery loop as `_mesh_registry`.
            registry = getattr(gw, "_mesh_registry", None)
            if registry is not None:
                for p in registry.list_peers():
                    nodes.append(
                        {
                            "id": p.node_id,
                            "name": p.hostname,
                            "state": "active" if p.health == "online" else "idle",
                        }
                    )
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        engine = await asyncio.to_thread(_engine_facts)

        # To ensure we have CORS enabled for Deck / Bridge if they hit it directly from browser
        resp = json_ok(
            {
                "daemonStatus": daemon_status_value,
                "activeFormation": active_formation,
                "nodes": nodes,
                **engine,
            }
        )
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp

    return h


def _daemon_stop(gw):
    async def h(request):
        auth = require_bearer_auth(request, gw)
        if auth is not None:
            return auth

        actor = request.headers.get("X-Actor", request.remote or "unknown")
        block = await gw.policy_check("system.stop", actor)
        if block is not None:
            return block

        logger.info("Daemon stop requested via /api/daemon/stop by actor=%s", actor)
        resp = json_ok(
            {
                "ok": True,
                "status": "stopping",
                "message": "Daemon stop initiated",
                "result_code": "stopping",
            }
        )
        resp.headers["Access-Control-Allow-Origin"] = "*"

        async def _d():
            await asyncio.sleep(0.25)
            subprocess.Popen(
                [sys.executable, "-m", "navig", "service", "stop"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        spawn(_d())
        return resp

    return h


_RESTART_TASK_REMEDY = (
    "Register it once with `navig service install`, or restart from a "
    "terminal: `navig service restart`"
)


def _discard_cause(cause: str) -> None:
    """Withdraw the restart intent of a handoff that was refused."""
    try:
        from navig.daemon.restart_cause import discard

        discard(cause)
    except Exception:  # noqa: BLE001 — a breadcrumb must never change the reply
        logger.debug("restart cause not discarded", exc_info=True)


async def request_daemon_restart(cause: str, *, actor: str = "unknown") -> dict:
    """Restart the daemon the one safe way — shared by every surface.

    The deck route, the Telegram ``/restart`` command and NAVIG OS all land here,
    so none of them can drift into spawning ``navig service restart`` from inside
    the daemon's own tree (on Windows that restarter dies mid-stop — measured —
    leaving the daemon dead and autostart off).

    Returns ``{ok, status, message, result_code, http_status}``; never raises.
    """
    # This process is about to be killed, so its own log line is lost to the
    # next boot. Leave the cause where the next supervisor will read it.
    try:
        from navig.daemon.restart_cause import record as _record_cause

        _record_cause(cause, actor=actor)
    except Exception:  # noqa: BLE001 — a breadcrumb must never block the restart
        logger.debug("restart cause not recorded", exc_info=True)

    if sys.platform == "win32":
        # The restart must run from outside the tree; on Windows that is the
        # on-demand scheduled task, whose parent is the Task Scheduler service.
        ok, message = await asyncio.to_thread(_run_restart_task)
        if ok:
            return {
                "ok": True,
                "status": "restarting",
                "message": "Restart handed to the scheduled task; the daemon will be replaced in a few seconds",
                "result_code": "restart_requested_via_task",
                "http_status": 200,
            }
        # Refuse rather than half-do it: killing the daemon from in here leaves
        # nothing to bring it back.
        _discard_cause(cause)
        return {
            "ok": False,
            "status": "refused",
            "message": f"the on-demand restart task is not available ({message}). {_RESTART_TASK_REMEDY}",
            "result_code": "restart_task_unavailable",
            "http_status": 409,
        }
    ok, message, result_code = await _run_service_action("restart")
    if not ok:
        _discard_cause(cause)
    return {
        "ok": ok,
        "status": "restarted" if ok else "failed",
        "message": message,
        "result_code": result_code,
        "http_status": 200 if ok else 500,
    }


def _daemon_restart(gw):
    async def h(request):
        auth = require_bearer_auth(request, gw)
        if auth is not None:
            return auth

        actor = request.headers.get("X-Actor", request.remote or "unknown")
        block = await gw.policy_check("system.restart", actor)
        if block is not None:
            return block

        logger.info("Daemon restart requested via /api/daemon/restart by actor=%s", actor)
        out = await request_daemon_restart("api /api/daemon/restart", actor=actor)
        if out["ok"]:
            resp = json_ok(
                {
                    "ok": True,
                    "status": out["status"],
                    "message": out["message"],
                    "result_code": out["result_code"],
                }
            )
        elif out["http_status"] == 409:
            resp = json_error_response(
                "Cannot restart the daemon from inside its own process tree",
                status=409,
                code="daemon_restart_needs_task",
                details={"message": out["message"], "result_code": out["result_code"]},
            )
        else:
            resp = json_error_response(
                "Failed to restart daemon",
                status=500,
                code="daemon_restart_failed",
                details={"message": out["message"], "result_code": out["result_code"]},
            )
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp

    return h


def _formation_start(gw):
    async def h(request):
        auth = require_bearer_auth(request, gw)
        if auth is not None:
            return auth

        actor = request.headers.get("X-Actor", request.remote or "unknown")
        block = await gw.policy_check("formation.start", actor)
        if block is not None:
            return block

        logger.info("Formation start requested via /api/formation/start by actor=%s", actor)
        try:
            data = await request.json()
        except Exception:
            data = {}

        formation_name = data.get("formation", "app_project")

        # The name flows to a CLI subprocess arg; constrain it to a safe slug so a
        # request can't smuggle path traversal (../) or other surprises into the
        # CLI's formation lookup. Endpoint is already bearer-authed + localhost.
        if not isinstance(formation_name, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", formation_name):
            resp = json_error_response(
                "Invalid formation name", status=400, details={"formation": "must match [A-Za-z0-9._-]{1,64}"}
            )
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp

        try:
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "navig",
                    "formation",
                    "start",
                    formation_name,
                ]
            )
            resp = json_ok({"status": "starting", "formation": formation_name})
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp
        except Exception as e:
            resp = json_error_response(
                "Failed to start formation", status=500, details={"error": str(e)}
            )
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp

    return h
