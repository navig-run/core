"""The standing-goal card: a cycle report laid out with the goal's controls.

Pins what the plain-text digest got wrong (a report cut mid-word, nothing to press)
and what makes the buttons safe: every press reads the goal from the store, runs the
same functions the CLI runs, and redraws the card with the buttons that fit the new
state.
"""

from __future__ import annotations

import pytest

from navig.missions import standing_goals as sg
from navig.store.board import BoardStore
from navig.telegram import cards, goal_cards
from navig.telegram.card_doc import CLASSIC_LIMIT, RICH_LIMIT, utf16_len

#: The report the operator received on 2026-11-09, as the model wrote it. It reached
#: Telegram as one block ending "• **Proje".
CYCLE_3 = """Cycle 3 report

Read-only. Nothing written. Nothing changed.

Checked: Task list, wiki, memory, human-space habits/health, project trees, Store plans, revenue paths, goal hierarchy.

**Found (new vs cycle 2)**

- **Task list now visible.** 8 open tasks (all inbox, no dates):
- 4 x human-space ops (barbershop, phone battery, weight log, habits log)
- 2 x SCHEMA (tests, polish)
- 1 x Grabnite (healer agent)
- 1 x Store (screensaver revival)
- **Wiki still empty.** No goal hierarchy. No single-writer declaration. No revenue plan.
- **Memory still empty.** No durable facts about health baseline, revenue target, or decision log.
- **Health data stale.** Last weight: 123 kg (25 Oct, 14 days ago). Habits last filled August.

**Needs you**

- Resolve the conflict: SCHEMA polish runs until 1 Jan 2027, the goal says freeze unshipped projects.
- Point to the Store listing URL and the Pro purchase flow <on E: or V:>.
"""


@pytest.fixture
def board(tmp_path, monkeypatch):
    store = BoardStore(tmp_path / "board.db")
    monkeypatch.setattr(goal_cards, "_store", lambda: store)
    monkeypatch.setattr(goal_cards, "_next_run", lambda goal: None)
    return store


@pytest.fixture
def cron(monkeypatch):
    rec: dict[str, list] = {"unschedule": [], "schedule": []}
    # Goals made by _goal() count as scheduled, as they are after `navig goal add`.
    unscheduled: set[str] = set()

    def fake_unschedule(gid):
        rec["unschedule"].append(gid)
        had = gid not in unscheduled
        unscheduled.add(gid)
        return int(had)

    def fake_schedule(goal):
        rec["schedule"].append(goal["id"])
        unscheduled.discard(goal["id"])
        return {"id": "j", "next_run": "2026-12-06T18:00:00"}

    monkeypatch.setattr(sg, "unschedule", fake_unschedule)
    monkeypatch.setattr(sg, "schedule", fake_schedule)
    return rec


def _goal(board, **kw):
    kw.setdefault("objective", "make verified revenue real")
    kw.setdefault("every", "0 18 * * 0")
    kw.setdefault("max_cycles", 200)
    return board.create_pursuit(kw.pop("title", "Master mission"), **kw)


def _press(name: str, goal_id: str) -> cards.Action:
    return cards.Action(prefix=goal_cards.PREFIX, action=name, key=goal_id, chat_id=1, message_id=2)


def _buttons(keyboard) -> dict[str, str]:
    return {b["text"]: b["callback_data"] for row in keyboard for b in row}


# ── reading the report ───────────────────────────────────────────────────────


def test_the_report_is_read_as_headed_sections():
    sections = goal_cards.parse_report(CYCLE_3)
    titles = [s.title for s in sections]

    assert titles == ["", "Checked", "Found (new vs cycle 2)", "Needs you"]
    assert sections[0].lines == [("p", "Read-only. Nothing written. Nothing changed.")]
    found = sections[2]
    assert len([kind for kind, _ in found.lines if kind == "li"]) == 8
    assert sections[1].lines == [
        ("p", "Task list, wiki, memory, human-space habits/health, project trees, Store plans, revenue paths, goal hierarchy.")
    ]


def test_a_report_with_no_structure_is_still_a_card(board):
    goal = _goal(board)
    card, keyboard = goal_cards.digest(
        goal, cycle=1, state="active", why="continuing", report="Disk at 41%, nothing to do.", receipt_id=None
    )
    assert "Disk at 41%, nothing to do." in card.classic_html()
    assert keyboard


# ── the card ─────────────────────────────────────────────────────────────────


LONG_ASKS = """Enough data for the report. Writing.

**Needs you**
- **Freeze SCHEMA or keep polishing it?** The goal says one thing, `CURRENT_PHASE.md` another. Keep it.
- **How much do you weigh today?** The last entry is 63 days old.
- **Which driving school?** Two are left.
- **Keep the old task list?** Eight are overdue.

**Found**
- wiki is empty
"""


def test_the_card_is_three_short_questions_and_not_the_report(board):
    goal = _goal(board)
    card, keyboard = goal_cards.digest(
        goal, cycle=7, state="paused", why=sg.REMINDER_WHY, report=LONG_ASKS, receipt_id="0a5b18a1-cfe7"
    )
    html = card.classic_html()

    assert "Freeze SCHEMA or keep polishing it?" in html and "Which driving school?" in html
    assert "Keep the old task list?" not in html and "1 more — Full report" in html
    for noise in ("CURRENT_PHASE", "Enough data", "wiki is empty", "0a5b18a1", "navig goal show", "cycle was spent"):
        assert noise not in html
    assert "still waiting for your answer" in html
    assert "💬 Answer" in _buttons(keyboard) and "Full report" in _buttons(keyboard)


async def test_answering_shows_every_question_in_full(board):
    goal = _goal(board)
    board.finish_pursuit_cycle(
        goal["id"], succeeded=True, report=LONG_ASKS, receipt_id=None,
        run_state="paused", finished_at="2026-12-20T17:00:00.000000Z",
    )
    prompt = await goal_cards.handle(_press("answer", goal["id"]))

    assert "Keep the old task list?" in prompt.body and "The last entry is 63 days old." in prompt.body
    assert "wiki is empty" not in prompt.body


def test_the_card_puts_what_needs_the_operator_first_and_never_cuts_a_word(board):
    goal = _goal(board)
    card, _ = goal_cards.digest(
        goal, cycle=3, state="active", why="continuing", report=CYCLE_3, receipt_id="c3d76148-1131-46b0"
    )
    html = card.classic_html()
    assert "Found (new vs cycle 2)" not in html and "cycle 3/200 · continuing" in html

    full = goal_cards._build(
        goal, cycle=3, state="active", report=CYCLE_3, receipt_id="c3d76148-1131-46b0", full=True
    )[0].classic_html()
    assert full.index("Needs you") < full.index("Found (new vs cycle 2)")
    assert "receipt c3d76148" in full
    # Model markdown became markup, and the report's own "<" cannot open a tag.
    assert "<b>Task list now visible.</b>" in full and "**" not in full + html
    assert "Cycle 3 report" not in full  # the meta line already says which cycle
    assert "&lt;on E: or V:&gt;" in html
    # Every line that is shown is shown whole.
    assert "Resolve the conflict: SCHEMA polish runs until 1 Jan 2027, the goal says freeze unshipped projects." in html


def test_a_long_report_fits_both_transports_and_says_what_it_left_out(board):
    goal = _goal(board)
    long_report = "**Found**\n" + "\n".join(f"- finding number {n} " + "word " * 30 for n in range(60))
    card, keyboard = goal_cards.digest(
        goal, cycle=4, state="active", why="continuing", report=long_report, receipt_id="r"
    )

    assert utf16_len(card.classic_html()) <= CLASSIC_LIMIT
    assert len(card.rich_html()) <= RICH_LIMIT
    assert "more lines — Full report" in card.classic_html()
    assert "(cut" not in card.classic_html()  # the summary is short by design, not truncated
    assert "Full report" in _buttons(keyboard)


def test_every_button_is_a_valid_goal_callback(board):
    goal = _goal(board)
    _, keyboard = goal_cards.digest(
        goal, cycle=1, state="active", why="continuing", report="x", receipt_id=None
    )
    buttons = _buttons(keyboard)

    assert list(buttons) == ["▶ Run now", "⏸ Pause", "✓ Mark done", "Full report", "Close"]
    for data in buttons.values():
        assert len(data.encode("utf-8")) <= 64
        assert cards.parse(data) is not None and cards.parse(data)[0] == "goal"
        assert cards.parse(data)[2] == goal["id"]
    assert cards.parse(buttons["Full report"])[1] == "full"


def test_a_finished_goal_offers_no_controls(board):
    goal = _goal(board)
    _, keyboard = goal_cards.digest(
        goal, cycle=9, state="done", why="the objective is met", report="x", receipt_id=None
    )
    assert list(_buttons(keyboard)) == ["Full report", "Close"]


def test_a_failed_cycle_shows_the_error_above_the_last_good_report(board):
    goal = {**_goal(board), "last_report": "**Found**\n- backups at 41%"}
    card, _ = goal_cards.digest(
        goal, cycle=4, state="active",
        why="this cycle failed (1 of 3 in a row); retrying next cycle",
        report="cycle failed: turn_limit", receipt_id=None, succeeded=False,
    )
    html = card.classic_html()

    assert "The latest cycle did not finish: cycle failed: turn_limit" in html
    assert html.index("did not finish") < html.index("Last good report") < html.index("backups at 41%")
    assert "This cycle failed (1 of 3 in a row)" in html


def test_the_handler_is_registered_for_the_gateway_process():
    assert goal_cards.PREFIX in cards.registered()


# ── presses ──────────────────────────────────────────────────────────────────


async def test_pause_then_resume_redraws_the_card_with_the_right_controls(board, cron):
    goal = _goal(board)

    screen = await goal_cards.handle(_press("pause", goal["id"]))
    assert board.get_goal(goal["id"])["run_state"] == "paused"
    assert cron["unschedule"] == [goal["id"]]
    assert "Paused" in screen.body
    labels = list(_buttons(cards.render(screen, cards.Context("goal", goal["id"]))[1]))
    assert labels == ["▶ Resume", "✓ Mark done", "Full report", "Close"]

    screen = await goal_cards.handle(_press("resume", goal["id"]))
    assert board.get_goal(goal["id"])["run_state"] == "active"
    assert cron["schedule"] == [goal["id"]]
    assert "Resumed — next cycle Sun 6 Dec 18:00" in screen.body


async def test_a_second_pause_changes_nothing_and_says_why(board, cron):
    goal = _goal(board)
    await goal_cards.handle(_press("pause", goal["id"]))

    screen = await goal_cards.handle(_press("pause", goal["id"]))

    assert "Not paused: goal is already paused" in screen.body
    assert board.get_goal(goal["id"])["run_state"] == "paused"


async def test_mark_done_ends_the_goal_and_removes_its_schedule(board, cron):
    goal = _goal(board)

    screen = await goal_cards.handle(_press("done", goal["id"]))

    assert board.get_goal(goal["id"])["run_state"] == "done"
    assert cron["unschedule"] == [goal["id"]]
    assert "Marked done" in screen.body
    assert screen.rows == ()


async def test_full_report_opens_the_whole_stored_report_and_back_returns(board):
    goal = _goal(board)
    long_report = "**Found**\n" + "\n".join(f"- finding number {n}" for n in range(40))
    board.finish_pursuit_cycle(
        goal["id"], succeeded=True, report=long_report, receipt_id="r1", run_state="active",
        finished_at="2026-11-09T17:00:00.000000Z",
    )

    full = await goal_cards.handle(_press("full", goal["id"]))
    assert full.kind == cards.DETAIL
    assert "finding number 39" in full.body and "more line" not in full.body

    back = await goal_cards.handle(_press("back", goal["id"]))
    assert back.kind == cards.SUMMARY
    assert "finding number 39" not in back.body and "more lines — Full report" in back.body


async def test_run_now_starts_one_cycle_in_the_background(board, monkeypatch):
    import asyncio

    goal = _goal(board)
    ran: list[str] = []
    monkeypatch.setattr(sg, "run_via_daemon", lambda g: ran.append(g["id"]) or "cycle 1: active")

    screen = await goal_cards.handle(_press("run", goal["id"]))
    for _ in range(50):
        if ran:
            break
        await asyncio.sleep(0.02)

    assert ran == [goal["id"]]
    assert "Cycle started" in screen.body


async def test_run_now_refuses_a_paused_goal(board, cron, monkeypatch):
    goal = _goal(board)
    board.set_pursuit_state(goal["id"], "paused")
    ran: list[str] = []
    monkeypatch.setattr(sg, "run_via_daemon", lambda g: ran.append(g["id"]))

    screen = await goal_cards.handle(_press("run", goal["id"]))

    assert ran == [] and "Not started: the goal is paused" in screen.body


async def test_a_press_on_a_removed_goal_says_so(board):
    goal = _goal(board)
    board.delete_goal(goal["id"])

    screen = await goal_cards.handle(_press("pause", goal["id"]))

    assert screen.kind == cards.RESULT and "no longer exists" in screen.title


async def test_a_board_lane_that_is_not_a_standing_goal_cannot_be_driven(board, cron):
    lane = board.create_goal("Just a lane")

    screen = await goal_cards.handle(_press("done", lane["id"]))

    assert screen.kind == cards.RESULT
    assert cron["unschedule"] == []


# ── next run, resume after failures, a running cycle, what stays in the chat ──


def test_the_card_says_when_the_next_cycle_is(board):
    goal = _goal(board)

    card, _ = goal_cards.digest(
        goal, cycle=1, state="active", why="continuing", report="**Found**\n- x", receipt_id=None,
        next_run="2026-12-06T18:00:00",
    )

    assert "next Sun 6 Dec 18:00" in card.classic_html()
    without, _ = goal_cards.digest(goal, cycle=1, state="active", why="continuing", report="x", receipt_id=None)
    assert "schedule 0 18 * * 0" in without.classic_html()


def test_a_goal_stopped_by_failures_offers_resume_until_its_cycles_are_used(board):
    goal = {**_goal(board), "cycles_run": 3}

    _, keyboard = goal_cards.digest(
        goal, cycle=3, state="stopped", why="3 cycles in a row failed", report="turn_limit",
        receipt_id=None, succeeded=False,
    )
    assert any("Resume" in label for label in _buttons(keyboard))

    spent = {**goal, "cycles_run": 200}
    _, keyboard = goal_cards.digest(
        spent, cycle=200, state="stopped", why="reached its 200-cycle limit", report="x", receipt_id=None
    )
    assert not any("Resume" in label for label in _buttons(keyboard))


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ("**Needs you**\n- create the ANTS account", True),
        ("Needs you:\n- nothing", False),
        ("**Needs you**\nNone.", False),
        ("**Found**\n- the operator has 3 tasks", False),
        ("**Actions taken**\n- read the wiki", False),
        ("## Action required\n- renew the domain", True),
        ("just prose", False),
    ],
)
def test_needs_operator_reads_the_section_not_the_words(report, expected):
    assert goal_cards.needs_operator(report) is expected


async def test_run_now_says_when_a_cycle_is_already_running(board, monkeypatch):
    from datetime import UTC, datetime

    goal = _goal(board)
    now = datetime.now(UTC)
    assert board.claim_pursuit_cycle(goal["id"], now=sg._iso(now), stale_before=sg._iso(now - sg.CLAIM_STALE_AFTER))
    ran: list[str] = []
    monkeypatch.setattr(sg, "run_via_daemon", lambda g: ran.append(g["id"]))

    screen = await goal_cards.handle(_press("run", goal["id"]))

    assert "already running" in screen.body and ran == []


async def test_resume_restarts_a_goal_stopped_by_failures(board, cron):
    goal = _goal(board)
    for _ in range(3):
        board.finish_pursuit_cycle(
            goal["id"], succeeded=False, report="turn_limit", receipt_id=None,
            run_state="stopped", finished_at="2026-12-01T18:00:00.000000Z",
        )

    screen = await goal_cards.handle(_press("resume", goal["id"]))

    after = board.get_goal(goal["id"])
    assert after["run_state"] == "active" and after["fail_streak"] == 0
    assert "Resumed — next cycle Sun 6 Dec 18:00" in screen.body
    assert cron["schedule"] == [goal["id"]]


# ── answering a goal that waits on you (2026-12-13) ─────────────────────────
#
# The operator pressed Resume, then Run now: the cycle ran, asked the same question
# under "Needs you", and paused again — a loop with no exit but a terminal. Answer
# makes the next message the goal's input and runs a cycle with it.


def _blocked(board):
    goal = _goal(board)
    board.finish_pursuit_cycle(
        goal["id"], succeeded=True, report=CYCLE_3, receipt_id=None,
        run_state="paused", finished_at="2026-12-13T17:00:00.000000Z",
    )
    return board.get_goal(goal["id"])


def _labels(screen) -> list[str]:
    _, keyboard = cards.render(screen, cards.Context(goal_cards.PREFIX, "g"))
    return [b["text"] for row in keyboard for b in row]


async def test_a_goal_waiting_on_you_offers_answer_and_one_paused_by_hand_does_not(board, cron):
    waiting = _blocked(board)
    assert _labels(goal_cards._screen_now(waiting))[:3] == ["💬 Answer", "▶ Resume", "✓ Mark done"]

    by_hand = _goal(board, title="Quiet one")
    await goal_cards.handle(_press("pause", by_hand["id"]))
    assert "💬 Answer" not in _labels(goal_cards._screen_now(board.get_goal(by_hand["id"])))


async def test_answer_takes_the_next_message_resumes_the_goal_and_runs_a_cycle(board, cron, monkeypatch):
    import asyncio

    goal = _blocked(board)
    ran: list[str] = []
    monkeypatch.setattr(sg, "run_via_daemon", lambda g: ran.append(g["id"]) or "cycle 2: active")

    prompt = await goal_cards.handle(_press("answer", goal["id"]))
    assert "Type your answer" in prompt.body
    assert _labels(prompt) == ["✕ Cancel", "Full report", "Close"]
    assert cards.has_pending_reply(1, None)

    # The real path: the channel hands the next plain message to the card framework.
    consumed = await cards.consume_reply(None, {
        "chat": {"id": 1}, "text": "Tuesday's language exchange — I'm going.",
    })
    for _ in range(50):
        if ran:
            break
        await asyncio.sleep(0.02)

    after = board.get_goal(goal["id"])
    assert consumed and ran == [goal["id"]]
    assert after["run_state"] == "active" and cron["schedule"] == [goal["id"]]
    report, answers = sg.split_answers(after["last_report"])
    assert answers == ["Tuesday's language exchange — I'm going."]
    assert report.startswith("Cycle 3 report") or "Needs you" in report

    text = sg.build_prompt(after, 2)
    assert "The operator has ANSWERED" in text and "I'm going" in text
    assert text.count(sg.ANSWER_HEADING) == 0, "the answer must not be presented as part of the old report"


async def test_an_answer_that_arrives_while_a_cycle_runs_survives_that_cycle(board):
    goal = _blocked(board)
    before = board.get_goal(goal["id"])
    board.append_pursuit_answer(goal["id"], f"\n\n{sg.ANSWER_HEADING}\nPick Tuesday.")

    assert sg._answers_since(board, goal["id"], before) == ["Pick Tuesday."]
    assert sg._answers_since(board, goal["id"], board.get_goal(goal["id"])) == []


async def test_run_now_writes_how_the_cycle_ended_back_onto_the_card_it_was_pressed_on(board, monkeypatch):
    import asyncio

    goal = _goal(board)
    monkeypatch.setattr(sg, "run_via_daemon", lambda g: "cycle 1: continuing")
    edits: list[tuple] = []

    async def fake_update(chat_id, message_id, screen, context, *, channel=None):
        edits.append((chat_id, message_id, screen.body))
        return True

    monkeypatch.setattr(cards, "update_card", fake_update)

    await goal_cards.handle(_press("run", goal["id"]))
    for _ in range(50):
        if edits:
            break
        await asyncio.sleep(0.02)

    assert edits and edits[0][:2] == (1, 2)
    assert "finished" in edits[0][2] and "new card below" in edits[0][2]


async def test_run_now_says_so_on_the_card_when_no_daemon_ran_it(board, monkeypatch):
    import asyncio

    goal = _goal(board)
    monkeypatch.setattr(sg, "run_via_daemon", lambda g: None)
    edits: list[str] = []

    async def fake_update(chat_id, message_id, screen, context, *, channel=None):
        edits.append(screen.body)
        return True

    monkeypatch.setattr(cards, "update_card", fake_update)
    await goal_cards.handle(_press("run", goal["id"]))
    for _ in range(50):
        if edits:
            break
        await asyncio.sleep(0.02)

    assert edits and "no running NAVIG daemon" in edits[0]


def test_every_press_is_acknowledged_at_once():
    entry = cards._REGISTRY[goal_cards.PREFIX]
    assert cards._ack_text(entry, "run") == "▶ Starting a cycle…"
    assert cards._ack_text(entry, "answer")
    assert cards._ack_text(entry, "full") == ""


# ── the operator's language ──────────────────────────────────────────────────


@pytest.fixture
def russian(monkeypatch):
    from navig.core import i18n

    monkeypatch.setattr(i18n, "current_language", lambda: "ru")


def test_the_card_speaks_the_operators_language(board, russian):
    goal = _blocked(board)
    card, keyboard = goal_cards.digest(
        goal, cycle=7, state="paused", why=sg.BLOCKED_WHY, report=CYCLE_3,
        receipt_id="91c0c6d7-7146", next_run="2026-12-20T18:00:00",
    )
    labels = [b["text"] for row in keyboard for b in row]
    assert labels == ["💬 Ответить", "▶ Продолжить", "✓ Готово", "Полный отчёт", "Закрыть"]

    screen = goal_cards._screen_now(goal)
    assert "цикл 1/200" in screen.body and "на паузе" in screen.body
    assert "Нужно от тебя" in screen.body and "Найдено" not in screen.body.split("Нужно от тебя")[0]
    assert "только чтение" in goal_cards._screen_now(goal, full=True).body

    rich = card.rich_html()
    assert "нужен твой ответ" in rich and "напомнит вс 20 дек 18:00" in rich
    assert "квитанция" not in rich  # on the full report, not on the card


def test_the_framework_close_and_back_buttons_follow_the_language(russian):
    summary = cards.Screen(title="t", kind=cards.SUMMARY, open_label="x")
    detail = cards.Screen(title="t", kind=cards.DETAIL)
    assert [b.text for b in cards._nav_buttons(summary)][-1] == "Закрыть"
    assert [b.text for b in cards._nav_buttons(detail)] == ["Назад", "Закрыть"]


def test_a_translated_needs_you_heading_is_still_read_as_one():
    assert goal_cards.needs_operator("**Нужно от тебя**\n- Выбери одно событие на эту неделю")
    assert not goal_cards.needs_operator("**Нужно от тебя**\n- ничего")


def test_the_cycle_prompt_asks_for_the_report_in_the_operators_language(board, monkeypatch):
    from navig.core import language

    monkeypatch.setattr(language, "resolve_language", lambda override="": "Russian")
    text = sg.build_prompt(_goal(board), 1)
    assert "Write the report in Russian." in text
    assert "exactly as written, in English" in text and "STATUS: DONE" in text


def test_a_stored_lead_in_never_tops_the_card(board):
    from navig.telegram import goal_cards

    goal = board.create_pursuit("permis", objective="pass the licence", every="every 1 hours")
    card, _ = goal_cards.digest(
        goal, cycle=1, state="paused", why="waiting on you",
        report="Now updating the cycle status:\n\n**Needs you**\n- choose the route", receipt_id=None,
    )

    assert "Now updating the cycle status" not in repr(card) and "choose the route" in repr(card)
