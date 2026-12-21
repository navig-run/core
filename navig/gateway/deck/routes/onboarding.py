"""Guided setup — the one journey every surface walks (OS, Deck, Orb, phone, CLI).

    GET  /api/deck/onboarding                       the journey: stages judged from evidence
    POST /api/deck/onboarding/answer                {stage, value?} | {stage, skip: true}
    POST /api/deck/onboarding/reopen                run setup again (keeps every answer)
    POST /api/deck/onboarding/complete              finish — refused (409) until ready
    GET  /api/deck/onboarding/templates             business templates + availability counts
    GET  /api/deck/onboarding/plan?template=…       one template judged item by item. Runs nothing.
    POST /api/deck/onboarding/plan/apply            {items?: [...], retry_failed?: bool}
    POST /api/deck/onboarding/profile/interpret     {text} → a PROPOSED profile (503 → use the form)
    GET  /api/deck/onboarding/first-success         what the first task will be (title, kind)
    POST /api/deck/onboarding/first-success         {title?} — create it, then read it back

Pairing a phone is the existing ``POST /api/deck/os/pair`` (local-only, one-time code);
this journey only reads the paired-device count as evidence.

Every route is OPERATOR-ONLY (the planner's rule): setup configures the install. All
blocking work runs in the executor. Envelope ``{"ok": true, "data": …}`` /
``{"ok": false, "error": …}``. Errors never carry a stack trace.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aiohttp import web

logger = logging.getLogger(__name__)


def _ok(data: Any, status: int = 200) -> "web.Response":
    from aiohttp import web

    return web.json_response({"ok": True, "data": data}, status=status)


def _err(msg: str, status: int = 400, **extra: Any) -> "web.Response":
    from aiohttp import web

    return web.json_response({"ok": False, "error": msg, **extra}, status=status)


async def _run(fn, *args, **kwargs):  # noqa: ANN001, ANN202
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))


async def _json(request: "web.Request") -> dict[str, Any] | None:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — malformed JSON is a 400
        return None
    return body if isinstance(body, dict) else None


def _probe(request: "web.Request"):  # noqa: ANN202
    from navig.onboarding.plan import Probe  # noqa: PLC0415

    gateway = request.app.get("gateway") if hasattr(request.app, "get") else None
    return Probe(gateway)


def _guard(handler):  # noqa: ANN001, ANN202
    """Operator check, and one place that maps the journey's errors to HTTP."""

    async def wrapped(request: "web.Request") -> "web.Response":
        from navig.core.json_io import JsonReadError  # noqa: PLC0415
        from navig.gateway.deck.routes.planner import _is_operator  # noqa: PLC0415
        from navig.onboarding.journey import JourneyError  # noqa: PLC0415
        from navig.onboarding.plan import PlanError  # noqa: PLC0415

        if not _is_operator(request):
            return _err("forbidden", 403)
        try:
            return await handler(request)
        except (JourneyError, PlanError) as exc:
            return _err(str(exc), 400)
        except JsonReadError:
            logger.warning("onboarding: journey record unreadable", exc_info=True)
            return _err("the setup record could not be read; nothing was changed", 503,
                        reason="record_unreadable")
        except Exception:  # noqa: BLE001 — never a raw trace to the client
            logger.exception("onboarding route failed")
            return _err("setup could not finish this step", 500, reason="internal")

    return wrapped


@_guard
async def handle_get(request: "web.Request") -> "web.Response":
    from navig.onboarding import journey  # noqa: PLC0415

    return _ok(await _run(journey.snapshot))


@_guard
async def handle_answer(request: "web.Request") -> "web.Response":
    from navig.onboarding import journey  # noqa: PLC0415

    body = await _json(request)
    if body is None or not isinstance(body.get("stage"), str):
        return _err("send {stage, value} or {stage, skip: true}")
    await _run(journey.answer, body["stage"], body.get("value"), skip=bool(body.get("skip")))
    return _ok(await _run(journey.snapshot))


@_guard
async def handle_reopen(request: "web.Request") -> "web.Response":
    from navig.onboarding import journey  # noqa: PLC0415

    await _run(journey.reopen)
    return _ok(await _run(journey.snapshot))


@_guard
async def handle_complete(request: "web.Request") -> "web.Response":
    from navig.onboarding import journey  # noqa: PLC0415

    try:
        return _ok(await _run(journey.complete))
    except journey.JourneyError as exc:
        return _err(str(exc), 409, reason="not_ready")


@_guard
async def handle_templates(request: "web.Request") -> "web.Response":
    from navig.onboarding import plan, templates  # noqa: PLC0415

    data = await _run(plan.list_templates, probe=_probe(request))
    profile = (await _run(_load_profile)) or {}
    data["suggested"] = templates.suggest(profile.get("industry", ""), profile.get("goals"))
    return _ok(data)


def _load_profile() -> dict[str, Any]:
    from navig.onboarding import journey  # noqa: PLC0415

    return journey.load().get("profile") or {}


@_guard
async def handle_plan(request: "web.Request") -> "web.Response":
    from navig.onboarding import plan  # noqa: PLC0415

    tid = request.query.get("template", "")
    if not tid:
        from navig.onboarding import journey  # noqa: PLC0415

        tid = ((await _run(journey.load)).get("template") or {}).get("id") or ""
    if not tid:
        return _err("which template? pass ?template=…")
    return _ok(await _run(plan.preview, tid, probe=_probe(request)))


@_guard
async def handle_apply(request: "web.Request") -> "web.Response":
    from navig.onboarding import plan  # noqa: PLC0415

    body = await _json(request) or {}
    items = body.get("items")
    if items is not None and (not isinstance(items, list) or not all(isinstance(i, str) for i in items)):
        return _err("items must be a list of item ids")
    report = await _run(plan.apply, items=items, retry_failed_only=bool(body.get("retry_failed")),
                        probe=_probe(request))
    return _ok(report)


@_guard
async def handle_interpret(request: "web.Request") -> "web.Response":
    from navig.agent import business_profile  # noqa: PLC0415
    from navig.onboarding import templates  # noqa: PLC0415

    body = await _json(request)
    if body is None or not isinstance(body.get("text"), str):
        return _err("send {text}")
    try:
        out = await _run(business_profile.interpret, body["text"])
    except ValueError as exc:
        return _err(str(exc), 400)
    except business_profile.ProfileUnavailable as exc:
        return _err(str(exc), 503, reason="ai_unavailable", fallback="form")
    prof = out["profile"]
    out["suggested_template"] = templates.suggest(prof.get("industry", ""), prof.get("goals"))
    return _ok(out)


@_guard
async def handle_first_success_get(request: "web.Request") -> "web.Response":
    from navig.onboarding import journey, plan  # noqa: PLC0415

    rec = await _run(journey.load)
    spec = plan.first_success_spec(rec)
    return _ok({"spec": spec, "current": rec.get("first_success")})


@_guard
async def handle_first_success(request: "web.Request") -> "web.Response":
    from navig.onboarding import plan  # noqa: PLC0415

    body = await _json(request) or {}
    title = body.get("title")
    if title is not None and not isinstance(title, str):
        return _err("title must be text")
    return _ok(await _run(plan.run_first_success, title=title))


def register(app: "web.Application") -> None:
    app.router.add_get("/api/deck/onboarding", handle_get)
    app.router.add_post("/api/deck/onboarding/answer", handle_answer)
    app.router.add_post("/api/deck/onboarding/reopen", handle_reopen)
    app.router.add_post("/api/deck/onboarding/complete", handle_complete)
    app.router.add_get("/api/deck/onboarding/templates", handle_templates)
    app.router.add_get("/api/deck/onboarding/plan", handle_plan)
    app.router.add_post("/api/deck/onboarding/plan/apply", handle_apply)
    app.router.add_post("/api/deck/onboarding/profile/interpret", handle_interpret)
    app.router.add_get("/api/deck/onboarding/first-success", handle_first_success_get)
    app.router.add_post("/api/deck/onboarding/first-success", handle_first_success)
