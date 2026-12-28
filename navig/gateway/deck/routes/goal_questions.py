"""What the goals ask the operator, and the answer, for the Telegram Mini App.

    GET  /api/deck/goals/questions          {goals: [{id, title, waiting, questions}]}
    POST /api/deck/goals/{goal_id}/answer   {text}

``/api/deck/brain/data/standing-goal/*`` serves linked machines and the local desktop only,
so the Deck on a phone could not see that a goal was waiting. These two routes carry just
that: no report, no pause, no run, no change of what a goal may do. The answer goes through
the same code as the Telegram card's Answer button.
"""

from __future__ import annotations

from typing import Any

from aiohttp import web

from navig.gateway.deck.routes import brain_data

#: More than this on a phone is a wall of text; the rest stays in the full report.
MAX_QUESTIONS = 3


def _questions() -> dict[str, Any]:
    from navig.missions import standing_goals as sg
    from navig.store.board import get_board_store

    out = []
    for goal in get_board_store().list_pursuits():
        if goal.get("run_state") != "active" and not sg.can_resume(goal):
            continue
        seen = sg.overview(goal)
        # Answered already: the next cycle reads it, nothing is asked until then.
        if seen["pending_answers"] or not (seen["waiting_on_you"] or seen["needs_you"]):
            continue
        out.append({
            "id": seen["id"],
            "title": seen["title"],
            "waiting": seen["waiting_on_you"],
            "questions": seen["needs_you"][:MAX_QUESTIONS],
            "asked_at": seen["last_run_at"],
        })
    return {"goals": out}


def _not_here() -> web.Response | None:
    """A client machine has no goals of its own: its Brain answers instead."""
    role = brain_data._authority_role()
    if role and role not in brain_data.SINGLETON_ROLES:
        return brain_data._err("goals live on the Brain", 409, code="not_authority")
    return None


async def handle_goal_questions(request: web.Request) -> web.Response:
    if (elsewhere := _not_here()) is not None:
        return elsewhere
    return await brain_data._run(_questions)


async def handle_goal_answer(request: web.Request) -> web.Response:
    if (elsewhere := _not_here()) is not None:
        return elsewhere
    body = await brain_data._body(request)
    text = str(body.get("text") or "").strip()
    if not text:
        return brain_data._err("the answer is empty", 400, code="invalid")
    return await brain_data.apply_goal_action(
        {"goal": request.match_info["goal_id"], "action": "answer", "text": text}
    )
