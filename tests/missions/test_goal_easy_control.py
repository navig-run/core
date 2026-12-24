"""A goal is named by its name, told what happened in one command, and reached from any machine.

The operator's own words (2026-12-19): reporting "I chose a school and enrolled" meant an
SSH to the Brain and `navig goal resume 43d2b3447157` — twelve hex characters — and there
was no command that carried the sentence at all; only the Telegram card's Answer button
did. On the linked workstation `navig goal list` read an empty local store and said there
were no goals.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

import pytest
from typer.testing import CliRunner

from navig.commands import goal as cli
from navig.missions import standing_goals as sg
from navig.store.board import BoardStore


@pytest.fixture
def board(tmp_path):
    return BoardStore(tmp_path / "board.db")


@pytest.fixture
def calls(monkeypatch):
    """No live cron store, no notifications."""
    rec: dict[str, list] = {"schedule": [], "unschedule": []}
    monkeypatch.setattr(sg, "unschedule", lambda gid: rec["unschedule"].append(gid) or 1)
    monkeypatch.setattr(
        sg, "schedule", lambda goal: rec["schedule"].append(goal["id"]) or {"id": "job_1", "next_run": "2026-12-26T10:00:00"}
    )
    monkeypatch.setattr(sg, "next_run_of", lambda gid: "2026-12-26T10:00:00")
    return rec


@pytest.fixture
def three(board):
    return {
        "licence": board.create_pursuit("Pass the driver licence", objective="pass it", every="0 10 * * 6"),
        "master": board.create_pursuit("Master mission - freedom", objective="be free", every="0 18 * * 0"),
        "human": board.create_pursuit("Human Connection Engine", objective="meet people", every="0 18 * * 0"),
    }


def _wait_on_operator(board, goal_id, report="**Needs you**\n- choose the route\n\n**Found**\n- nothing booked"):
    board._write(
        "UPDATE board_goal SET run_state = 'paused', cycles_run = 3, last_report = ? WHERE id = ?",
        (report, goal_id),
    )
    return board.get_goal(goal_id)


# ── a goal by its name ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("ref", "key"),
    [("licence", "licence"), ("DRIVER", "licence"), ("master mission", "master"), ("human", "human"),
     ("Human Connection Engine", "human")],
)
def test_a_goal_is_found_by_words_from_its_name(board, three, ref, key):
    goal, why = sg.find_goal(ref, board.list_pursuits())

    assert why == "" and goal["id"] == three[key]["id"]


def test_an_id_and_an_id_prefix_still_name_a_goal(board, three):
    goals = board.list_pursuits()

    assert sg.find_goal(three["master"]["id"], goals)[0]["id"] == three["master"]["id"]
    assert sg.find_goal(three["master"]["id"][:7], goals)[0]["id"] == three["master"]["id"]


def test_an_id_wins_over_a_name_that_contains_it(board):
    target = board.create_pursuit("backups", objective="o", every="every 1 hours")
    board.create_pursuit(f"mentions {target['id']} in its name", objective="o", every="every 1 hours")

    assert sg.find_goal(target["id"], board.list_pursuits())[0]["id"] == target["id"]


def test_an_ambiguous_or_unknown_name_says_so_and_picks_nothing(board, three):
    goals = board.list_pursuits()
    board.create_pursuit("Pass the boat licence", objective="o", every="every 1 hours")

    goal, why = sg.find_goal("licence", board.list_pursuits())
    assert goal is None and "matches 2 goals" in why and "driver" in why and "boat" in why
    assert sg.find_goal("nothing-like-this", goals) == (None, "no standing goal matches 'nothing-like-this'")
    assert sg.find_goal("  ", goals)[0] is None


# ── the overview a screen reads ──────────────────────────────────────────────


def test_the_overview_says_what_the_goal_is_waiting_for(board, three, calls):
    goal = _wait_on_operator(board, three["licence"]["id"])

    seen = sg.overview(goal)

    assert seen["state"] == "paused" and seen["waiting_on_you"] is True
    assert seen["needs_you"] == ["choose the route"]
    assert seen["summary"] == "Needs you: choose the route"
    # The overview gives an offset-aware moment (see standing_goals._with_offset): a
    # desktop in another timezone must not read this host's wall clock as its own.
    shown = datetime.fromisoformat(seen["next_run"])
    assert shown.utcoffset() is not None
    assert shown == datetime(2026, 12, 26, 10, 0).astimezone()
    assert seen["can_resume"] is True
    assert json.dumps(seen)  # plain data: it crosses the link as JSON


def test_the_overview_keeps_a_pending_answer_out_of_the_report(board, three, calls):
    goal = _wait_on_operator(board, three["licence"]["id"])
    sg.answer_goal(goal["id"], "candidat libre", store=board)

    seen = sg.overview(board.get_goal(goal["id"]))

    assert seen["pending_answers"] == ["candidat libre"]
    assert "candidat libre" not in seen["report"] and "choose the route" in seen["report"]


def test_an_active_goal_asks_nothing_and_a_half_sentence_is_not_a_report(board, three, calls):
    board._write("UPDATE board_goal SET last_report = ? WHERE id = ?", ("Let me check there:", three["master"]["id"]))

    seen = sg.overview(board.get_goal(three["master"]["id"]))

    assert seen["waiting_on_you"] is False and seen["needs_you"] == [] and seen["report"] == ""


# ── one action, every surface ────────────────────────────────────────────────


def test_an_answer_resumes_a_waiting_goal_and_starts_the_cycle_that_reads_it(board, three, calls):
    goal = _wait_on_operator(board, three["licence"]["id"])
    started = []

    changed, note = sg.act(goal["id"], "answer", text="enrolled at the school", store=board, start_cycle=started.append)

    assert note == "started" and changed["run_state"] == "active"
    assert [g["id"] for g in started] == [goal["id"]]
    assert "enrolled at the school" in board.get_goal(goal["id"])["last_report"]


def test_an_answer_with_no_daemon_to_run_in_is_kept_for_the_next_cycle(board, three, calls):
    goal = _wait_on_operator(board, three["licence"]["id"])

    changed, note = sg.act(goal["id"], "answer", text="enrolled", store=board)

    assert note == "saved" and changed["run_state"] == "active"


def test_an_empty_answer_changes_nothing(board, three, calls):
    goal = _wait_on_operator(board, three["licence"]["id"])

    assert sg.act(goal["id"], "answer", text="   ", store=board) == (None, "the answer is empty")
    assert board.get_goal(goal["id"])["run_state"] == "paused"


def test_run_is_refused_for_a_paused_goal_and_never_starts_two_cycles(board, three, calls):
    paused = _wait_on_operator(board, three["licence"]["id"])
    started = []

    assert sg.act(paused["id"], "run", store=board, start_cycle=started.append)[0] is None
    running = three["master"]["id"]
    board.claim_pursuit_cycle(running, now=sg._iso(sg.datetime.now(sg.UTC)), stale_before="1970-01-01T00:00:00.000000Z")
    assert sg.act(running, "run", store=board, start_cycle=started.append) == (None, "a cycle is already running")
    assert started == []
    ok, note = sg.act(three["human"]["id"], "run", store=board, start_cycle=started.append)
    assert note == "started" and [g["id"] for g in started] == [three["human"]["id"]]


def test_pause_resume_and_done_go_through_the_same_door(board, three, calls):
    gid = three["human"]["id"]

    assert sg.act(gid, "pause", store=board)[0]["run_state"] == "paused"
    assert sg.act(gid, "resume", store=board)[0]["run_state"] == "active"
    assert sg.act(gid, "done", store=board)[0]["run_state"] == "done"
    assert sg.act(gid, "delete", store=board)[0] is None


# ── the Brain's routes for a linked machine and NAVIG OS ─────────────────────


class _LinkRequest(dict):
    """`deck_brain_device` is what the deck auth sets for a linked machine."""

    def __init__(self, body, linked=True):
        super().__init__({"deck_brain_device": {"id": "neuron"}} if linked else {})
        self._body = body

    async def json(self):
        return self._body


@pytest.fixture
def routes(board, monkeypatch):
    from navig.gateway.deck.routes import brain_data

    monkeypatch.setattr("navig.store.board.get_board_store", lambda: board)
    monkeypatch.setattr(brain_data, "_authority_role", lambda: "")
    started: list[str] = []
    monkeypatch.setattr(brain_data, "_start_cycle_in_daemon", lambda goal: started.append(goal["id"]))
    brain_data.started = started
    return brain_data


async def _data(response):
    assert response.status == 200, response.body
    body = json.loads(response.body)
    assert body["ok"] is True
    return body["data"]


async def test_a_linked_machine_lists_the_brains_goals(routes, board, three, calls):
    _wait_on_operator(board, three["licence"]["id"])
    board.set_pursuit_state(three["human"]["id"], "done")

    listed = await _data(await routes.handle_standing_goal_list(_LinkRequest({})))
    everything = await _data(await routes.handle_standing_goal_list(_LinkRequest({"all": True})))

    by_title = {g["title"]: g for g in listed["goals"]}
    assert set(by_title) == {"Pass the driver licence", "Master mission - freedom"}
    assert by_title["Pass the driver licence"]["waiting_on_you"] is True
    assert len(everything["goals"]) == 3


async def test_a_linked_machine_answers_a_goal_by_name(routes, board, three, calls):
    _wait_on_operator(board, three["licence"]["id"])

    result = await _data(await routes.handle_standing_goal_act(
        _LinkRequest({"goal": "driver", "action": "answer", "text": "enrolled at the school"})
    ))

    assert result["done"] is True and result["note"] == "started"
    assert result["goal"]["state"] == "active" and result["goal"]["pending_answers"] == ["enrolled at the school"]
    # The start is handed to the event loop from a worker thread (`call_soon_threadsafe`), so
    # the response may arrive before that callback has run: wait for it, do not assert on the
    # same tick as the response (the sibling test below waits the same way).
    for _ in range(50):
        if routes.started:
            break
        await asyncio.sleep(0.02)
    assert routes.started == [three["licence"]["id"]]


async def test_an_answer_marked_later_is_kept_and_starts_no_cycle(routes, board, three, calls):
    _wait_on_operator(board, three["licence"]["id"])

    result = await _data(await routes.handle_standing_goal_act(
        _LinkRequest({"goal": "driver", "action": "answer", "text": "enrolled", "later": True})
    ))

    assert result["done"] is True and result["note"] == "saved"
    assert result["goal"]["state"] == "active" and routes.started == []


async def test_the_route_starts_the_cycle_on_the_event_loop_not_in_its_worker_thread(
    board, three, calls, monkeypatch
):
    """The real starter, unpatched: `spawn` needs the loop the worker thread does not have."""
    import asyncio
    import threading

    from navig.gateway.deck.routes import brain_data

    monkeypatch.setattr("navig.store.board.get_board_store", lambda: board)
    monkeypatch.setattr(brain_data, "_authority_role", lambda: "")
    ran: list[tuple[str, bool]] = []
    loop_thread = threading.get_ident()
    real_start = brain_data._start_cycle_in_daemon

    def start_and_note_thread(goal):
        ran.append(("scheduled", threading.get_ident() == loop_thread))
        real_start(goal)

    monkeypatch.setattr(brain_data, "_start_cycle_in_daemon", start_and_note_thread)
    monkeypatch.setattr(sg, "run_via_daemon", lambda goal: ran.append((goal["id"], True)) or "done")

    result = await _data(await brain_data.handle_standing_goal_act(
        _LinkRequest({"goal": "master", "action": "run"})
    ))
    for _ in range(50):  # the start is handed to the loop; let it and its thread run
        if len(ran) >= 2:
            break
        await asyncio.sleep(0.02)

    assert result["done"] is True and result["note"] == "started"
    assert ran == [("scheduled", True), (three["master"]["id"], True)]


async def test_a_refusal_or_an_unknown_goal_is_an_answer_not_a_404(routes, board, three, calls):
    unknown = await _data(await routes.handle_standing_goal_act(_LinkRequest({"goal": "nope", "action": "pause"})))
    assert unknown == {"done": False, "goal": None, "note": "no standing goal matches 'nope'"}

    refused = await _data(await routes.handle_standing_goal_act(_LinkRequest({"goal": "master", "action": "resume"})))
    assert refused["done"] is False and "not paused" in refused["note"]
    assert refused["goal"]["state"] == "active", "the caller still gets the goal as it is"

    history = await _data(await routes.handle_standing_goal_history(_LinkRequest({"goal": "nope"})))
    assert history["goal_id"] is None and history["cycles"] == []

    bad = await routes.handle_standing_goal_act(_LinkRequest({"goal": "master", "action": "delete"}))
    assert bad.status == 400


async def test_a_stranger_is_served_nothing(routes, board, three, calls):
    for handler, body in (
        (routes.handle_standing_goal_list, {}),
        (routes.handle_standing_goal_act, {"goal": "master", "action": "done"}),
        (routes.handle_standing_goal_history, {"goal": "master"}),
    ):
        assert (await handler(_LinkRequest(body, linked=False))).status == 403
    assert board.get_goal(three["master"]["id"])["run_state"] == "active"


async def test_a_machine_that_is_not_the_authority_refuses_to_answer(routes, board, three, calls, monkeypatch):
    monkeypatch.setattr(routes, "_authority_role", lambda: "client")

    response = await routes.handle_standing_goal_act(_LinkRequest({"goal": "master", "action": "done"}))

    assert response.status == 409 and board.get_goal(three["master"]["id"])["run_state"] == "active"


# ── the CLI, on the machine that holds the goals ─────────────────────────────


@pytest.fixture
def local_cli(board, calls, monkeypatch):
    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setattr(cli, "_brain_client", lambda: None)
    monkeypatch.setenv("COLUMNS", "200")
    return CliRunner().invoke


def test_cli_commands_take_a_word_from_the_name(local_cli, board, three):
    assert local_cli(cli.goal_app, ["pause", "human"]).exit_code == 0
    assert board.get_goal(three["human"]["id"])["run_state"] == "paused"
    assert local_cli(cli.goal_app, ["resume", "human"]).exit_code == 0
    assert local_cli(cli.goal_app, ["done", "connection"]).exit_code == 0
    assert board.get_goal(three["human"]["id"])["run_state"] == "done"
    unknown = local_cli(cli.goal_app, ["pause", "nothing-like-this"])
    assert unknown.exit_code == 1 and "no standing goal matches" in unknown.output


def test_cli_answer_keeps_the_sentence_and_resumes_the_goal(local_cli, board, three):
    _wait_on_operator(board, three["licence"]["id"])

    out = local_cli(cli.goal_app, ["answer", "licence", "enrolled at the school on rue X", "--later"])

    assert out.exit_code == 0 and "Told" in out.output
    after = board.get_goal(three["licence"]["id"])
    assert after["run_state"] == "active" and "enrolled at the school on rue X" in after["last_report"]


def test_cli_answer_runs_the_cycle_that_reads_it(local_cli, board, three, monkeypatch):
    _wait_on_operator(board, three["licence"]["id"])
    ran: list[str] = []
    monkeypatch.setattr(cli, "goal_run", lambda ref: ran.append(ref))

    assert local_cli(cli.goal_app, ["answer", "licence", "enrolled"]).exit_code == 0
    assert ran == [three["licence"]["id"]]


def test_cli_list_shows_what_to_type_for_a_goal_that_waits(local_cli, board, three):
    board.create_pursuit("Pass the boat licence", objective="o", every="every 1 hours")

    assert cli._short_name(three["licence"], board.list_pursuits()) == "driver"
    assert cli._short_name(three["human"], board.list_pursuits()) == "human"


# ── the CLI on a linked machine: the goals are on the Brain ──────────────────


class _Brain:
    """Stands in for the BrainClient; records what crossed the link."""

    def __init__(self, goals):
        self.goals, self.acts, self.later = goals, [], []

    def standing_goals(self, *, include_finished=False):
        return self.goals

    def standing_goal_act(self, goal_ref, action, *, text="", later=False):
        self.acts.append((goal_ref, action, text))
        self.later.append(later)
        goal = next(g for g in self.goals if g["id"] == goal_ref)
        if action == "resume" and goal["state"] == "active":
            return {"done": False, "goal": goal, "note": "goal is active, not paused"}
        started = action == "run" or (action == "answer" and not later)
        return {"done": True, "goal": {**goal, "state": "active", "next_run": "2026-12-26T10:00:00"},
                "note": "started" if started else ("saved" if action == "answer" else "")}

    def standing_goal_history(self, goal_ref, *, limit=20):
        return {"goal_id": goal_ref, "cycles": [
            {"cycle": 9, "status": "succeeded", "verdict": "blocked", "started_at": "2026-12-19T09:00:00",
             "receipt_id": "0ea6c035", "report": "**Needs you**\n- choose the route", "error": ""},
        ]}


@pytest.fixture
def linked(tmp_path, monkeypatch):
    """This machine holds no goals; its Brain holds two."""
    empty = BoardStore(tmp_path / "empty.db")
    brain = _Brain([
        {"id": "43d2b3447157", "title": "Pass the driver licence", "objective": "pass it", "state": "paused",
         "waiting_on_you": True, "needs_you": ["choose the route"], "report": "**Needs you**\n- choose the route",
         "pending_answers": [], "last_error": "", "every": "0 10 * * 6", "cycles_run": 9, "max_cycles": 200,
         "next_run": "2026-12-26T10:00:00", "can_resume": True},
        {"id": "68c6eb49da5d", "title": "Master mission", "objective": "be free", "state": "active",
         "waiting_on_you": False, "needs_you": [], "report": "", "pending_answers": [], "last_error": "",
         "every": "0 18 * * 0", "cycles_run": 6, "max_cycles": 200, "next_run": "2026-12-20T18:00:00",
         "can_resume": False},
    ])
    monkeypatch.setattr(cli, "_store", lambda: empty)
    monkeypatch.setattr(cli, "_brain_client", lambda: brain)
    monkeypatch.setenv("COLUMNS", "200")
    return brain, CliRunner().invoke


def test_a_linked_machine_lists_its_brains_goals_instead_of_saying_there_are_none(linked):
    _brain, run = linked

    out = run(cli.goal_app, ["list"]).output

    assert "Pass the driver licence" in out and "Master mission" in out
    assert "on your Brain" in out and "reminds 2026-12-26 10:00" in out
    assert 'navig goal answer pass "what you did"' in out


def test_a_linked_machine_tells_a_brain_goal_what_happened(linked):
    brain, run = linked

    out = run(cli.goal_app, ["answer", "licence", "enrolled at the school"])

    assert out.exit_code == 0 and "working on it now" in out.output
    assert brain.acts == [("43d2b3447157", "answer", "enrolled at the school")]


def test_later_reaches_the_brain_so_no_cycle_is_started_there(linked):
    brain, run = linked

    out = run(cli.goal_app, ["answer", "licence", "enrolled", "--later"])

    assert out.exit_code == 0 and brain.later == [True]
    assert "kept for its next cycle" in out.output and "working on it now" not in out.output


def test_a_linked_machine_resumes_pauses_finishes_runs_and_reads_history(linked):
    brain, run = linked

    assert run(cli.goal_app, ["resume", "driver"]).exit_code == 0
    assert run(cli.goal_app, ["pause", "master"]).exit_code == 0
    assert run(cli.goal_app, ["run", "master"]).exit_code == 0
    assert run(cli.goal_app, ["done", "master"]).exit_code == 0
    assert [a[1] for a in brain.acts] == ["resume", "pause", "run", "done"]
    history = run(cli.goal_app, ["history", "driver"]).output
    assert "Needs you: choose the route" in history
    shown = run(cli.goal_app, ["show", "driver"]).output
    assert "waiting on you" in shown and "choose the route" in shown and "your Brain" in shown


def test_the_brains_refusal_is_reported_and_exits_1(linked):
    _brain, run = linked

    out = run(cli.goal_app, ["resume", "master"])

    assert out.exit_code == 1 and "not paused" in out.output


def test_a_command_that_only_works_where_the_goal_runs_says_so(linked):
    _brain, run = linked

    out = run(cli.goal_app, ["grant", "driver", "workspace"])

    assert out.exit_code == 1 and "runs on your Brain" in out.output


# ── a linked machine that still stores goals of its own ──────────────────────────────
# Measured 2026-12-20 on the operator's workstation: three goals created there two days
# before the Brain moved to another machine were still in its store — paused, 0 cycles,
# never run. `navig goal list` showed THEM, and "master" named the dead copy.


@pytest.fixture
def linked_with_copies(linked, tmp_path, monkeypatch):
    brain, run = linked
    stale = BoardStore(tmp_path / "stale.db")
    copies = {
        "master": stale.create_pursuit("Master mission", objective="be free", every="0 18 * * 0"),
        "estate": stale.create_pursuit("Estate consolidation", objective="tidy", every="1d"),
    }
    for copy in copies.values():
        stale.set_pursuit_state(copy["id"], "paused")
    monkeypatch.setattr(cli, "_store", lambda: stale)
    return brain, run, stale, copies


def test_a_linked_machine_lists_the_brains_goals_even_when_it_stores_its_own(linked_with_copies):
    _brain, run, _stale, copies = linked_with_copies

    out = run(cli.goal_app, ["list"]).output

    assert "Pass the driver licence" in out and "on your Brain" in out and "9/200" in out
    assert "Estate consolidation" not in out  # the stored copies are not the list
    assert "2 older goals stored on this machine never run here" in out
    assert copies["master"]["id"] in out and copies["estate"]["id"] in out


def test_a_name_means_the_brains_goal_not_the_copy_stored_here(linked_with_copies):
    brain, run, stale, _copies = linked_with_copies
    before = stale.list_pursuits()

    out = run(cli.goal_app, ["answer", "master", "I did the thing"])

    assert out.exit_code == 0, out.output
    assert brain.acts == [("68c6eb49da5d", "answer", "I did the thing")]
    assert stale.list_pursuits() == before  # the copy stored here is untouched


def test_a_full_id_still_reaches_the_goal_stored_here(linked_with_copies):
    brain, run, _stale, copies = linked_with_copies

    out = run(cli.goal_app, ["show", copies["master"]["id"]])

    assert out.exit_code == 0 and "be free" in out.output and brain.acts == []


def test_a_name_only_this_machine_knows_still_finds_its_goal(linked_with_copies):
    _brain, run, _stale, _copies = linked_with_copies

    out = run(cli.goal_app, ["show", "estate"])

    assert out.exit_code == 0 and "Estate consolidation" in out.output


def test_a_name_two_brain_goals_share_is_not_settled_by_a_local_copy(linked_with_copies):
    brain, run, _stale, _copies = linked_with_copies
    brain.goals.append({**brain.goals[1], "id": "aaaaaaaaaaaa", "title": "Master plan"})

    out = run(cli.goal_app, ["show", "master"])

    assert out.exit_code == 1 and "matches 2 goals" in out.output


def test_an_unlinked_machine_never_asks_a_brain(local_cli, board, three):
    out = local_cli(cli.goal_app, ["list"]).output

    assert "Pass the driver licence" in out and "on your Brain" not in out and "never run here" not in out
