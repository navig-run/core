"""The Deck shows what a goal asks and takes the answer; NAVIG OS edits the bot's lines."""

from __future__ import annotations

import json

import pytest

from navig.gateway.deck.routes import brain_data, goal_questions, spark_lines
from navig.missions import standing_goals as sg
from navig.spaces import habit_tracker, sparks
from navig.store.board import BoardStore

OWN = """# How this works
# Comments stay.

# recover
Old recover line.

# mine
A line in my own group.

# focus
Keep this one.
"""


class _Request:
    def __init__(self, body=None, **match):
        self._body, self.match_info = body, match

    async def json(self):
        return self._body


async def _read(response, status=200):
    body = json.loads(response.body)
    assert response.status == status, body
    return body["data"] if status == 200 else body


# ── goals ────────────────────────────────────────────────────────────────────


@pytest.fixture
def board(tmp_path, monkeypatch):
    store = BoardStore(tmp_path / "board.db")
    monkeypatch.setattr("navig.store.board.get_board_store", lambda: store)
    monkeypatch.setattr(brain_data, "_authority_role", lambda: "brain")
    monkeypatch.setattr(brain_data, "_start_cycle_in_daemon", lambda goal: None)
    monkeypatch.setattr(sg, "schedule", lambda goal: {"id": "job", "next_run": "2027-01-02T10:00:00"})
    monkeypatch.setattr(sg, "unschedule", lambda gid: 1)
    monkeypatch.setattr(sg, "next_run_of", lambda gid: None)
    return store


def _report(store, title, report, state="paused"):
    goal = store.create_pursuit(title, objective="x", every="1d")
    store._write("UPDATE board_goal SET run_state = ?, cycles_run = 3, last_report = ? WHERE id = ?",
                 (state, report, goal["id"]))
    return goal["id"]


async def test_the_deck_sees_only_the_goals_that_ask_something(board):
    asks = "**Needs you**\n- one?\n- two?\n- three?\n- four?\n\n**Found**\n- private detail"
    waiting = _report(board, "Licence", asks)
    optional = _report(board, "Freedom", "**Needs you**\n- which day?", state="active")
    _report(board, "Quiet", "**Found**\n- nothing to ask", state="active")

    goals = {g["id"]: g for g in (await _read(await goal_questions.handle_goal_questions(_Request())))["goals"]}

    assert set(goals) == {waiting, optional}
    assert goals[waiting]["waiting"] and not goals[optional]["waiting"]
    assert goals[waiting]["questions"] == ["one?", "two?", "three?"]
    assert "private detail" not in json.dumps(goals)


async def test_a_goal_that_needs_nothing_is_not_asked_about(board):
    _report(board, "Calm", "**Needs you**\n- None", state="active")
    mixed = _report(board, "Mixed", "**Needs you**\n- Nothing\n- which day?", state="active")

    goals = (await _read(await goal_questions.handle_goal_questions(_Request())))["goals"]

    assert [(g["id"], g["questions"]) for g in goals] == [(mixed, ["which day?"])]


async def test_an_answer_resumes_the_goal_and_the_question_is_gone(board):
    goal = _report(board, "Licence", "**Needs you**\n- which school?")

    result = await _read(await goal_questions.handle_goal_answer(_Request({"text": " Rennes "}, goal_id=goal)))

    assert result["done"] and result["goal"]["state"] == "active"
    assert result["goal"]["pending_answers"] == ["Rennes"]
    assert (await _read(await goal_questions.handle_goal_questions(_Request())))["goals"] == []


async def test_the_deck_route_can_only_answer(board):
    goal = _report(board, "Licence", "**Needs you**\n- which school?")
    body = {"action": "done", "text": "ok"}
    await _read(await goal_questions.handle_goal_answer(_Request(body, goal_id=goal)))
    assert board.get_goal(goal)["run_state"] == "active"
    await _read(await goal_questions.handle_goal_answer(_Request({"text": " "}, goal_id=goal)), 400)


async def test_a_client_machine_answers_for_no_goal(board, monkeypatch):
    monkeypatch.setattr(brain_data, "_authority_role", lambda: "client")
    await _read(await goal_questions.handle_goal_questions(_Request()), 409)
    await _read(await goal_questions.handle_goal_answer(_Request({"text": "x"}, goal_id="g")), 409)


# ── lines ────────────────────────────────────────────────────────────────────


@pytest.fixture
def lines(tmp_path, monkeypatch):
    path = tmp_path / "space" / "sparks.txt"
    path.parent.mkdir()
    path.write_text(OWN, encoding="utf-8")
    config: dict = {}
    manager = type("C", (), {"get": lambda self, k, d=None: config.get(k, d),
                             "set_global": lambda self, k, v: config.__setitem__(k, v)})()
    monkeypatch.setattr("navig.config.get_config_manager", lambda: manager)
    monkeypatch.setattr(spark_lines, "_file", lambda: path)
    return path


async def test_an_edit_changes_only_its_group_and_keeps_the_comments(lines):
    state = await _read(await spark_lines.handle_spark_lines_get(_Request()))
    assert state["enabled"] and state["custom"]
    assert {g["id"]: g["lines"] for g in state["groups"]}["mine"] == ["A line in my own group."]

    edit = {"version": state["version"],
            "groups": {"recover": ["Новая строка.", "  # Second  one ", "", "Новая строка."], "walk": ["Go out."]}}
    after = await _read(await spark_lines.handle_spark_lines_save(_Request(edit)))

    text = lines.read_text(encoding="utf-8")
    assert text.startswith("# How this works\n# Comments stay.\n")
    pool = sparks.parse(text)
    assert pool == {"recover": ("Новая строка.", "Second one"), "mine": ("A line in my own group.",),
                    "focus": ("Keep this one.",), "walk": ("Go out.",)}
    assert after["version"] != state["version"]


async def test_saving_what_was_read_changes_no_line(lines):
    before = sparks.parse(OWN)
    for _ in range(2):
        state = sparks.editor_state(lines)
        sparks.save_groups(lines, {g["id"]: g["lines"] for g in state["groups"]}, version=state["version"])
        assert sparks.parse(lines.read_text(encoding="utf-8")) == before


async def test_a_stale_or_empty_edit_never_reaches_the_file(lines):
    version = sparks.editor_state(lines)["version"]
    everything = {g["id"]: [] for g in sparks.editor_state(lines)["groups"]}
    await _read(await spark_lines.handle_spark_lines_save(_Request({"groups": everything, "version": version})), 400)
    await _read(await spark_lines.handle_spark_lines_save(
        _Request({"groups": {"a\nb": ["x"]}, "version": version})), 400)
    assert lines.read_text(encoding="utf-8") == OWN

    lines.write_text(OWN + "Added by hand.\n", encoding="utf-8")
    await _read(await spark_lines.handle_spark_lines_save(
        _Request({"groups": {"focus": ["x"]}, "version": version})), 409)
    assert "Added by hand." in lines.read_text(encoding="utf-8")


async def test_an_unreadable_file_is_an_error_not_the_built_in_lines(lines):
    lines.write_bytes(b"\xff\xfe\xff not utf-8")
    await _read(await spark_lines.handle_spark_lines_get(_Request()), 500)


async def test_without_a_file_the_built_in_lines_are_offered_and_saved_whole(lines):
    lines.unlink()
    state = sparks.editor_state(lines)
    assert state["version"] == "" and not state["custom"]
    sparks.save_groups(lines, {g["id"]: g["lines"] for g in state["groups"]}, version="")
    assert sparks.parse(lines.read_text(encoding="utf-8")) == sparks.BUILTIN


async def test_the_switch_turns_the_lines_off(lines):
    state = await _read(await spark_lines.handle_spark_lines_save(_Request({"enabled": False})))
    assert state["enabled"] is False and not sparks.enabled()
    assert lines.read_text(encoding="utf-8") == OWN
    await _read(await spark_lines.handle_spark_lines_save(_Request({"enabled": "no"})), 400)


def test_the_editor_opens_the_file_the_bot_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(habit_tracker, "_targets_file", lambda: tmp_path / "state.json")
    monkeypatch.setattr("navig.messaging.notify_operator.resolve_operator_chat_id", lambda: 7)
    monkeypatch.setattr("navig.gateway.deck.routes.journal_entry._tracker", lambda: tmp_path / "a" / "habits.csv")
    assert spark_lines._file() == tmp_path / "a" / "sparks.txt"
    habit_tracker.remember_spark(7, "k", tmp_path / "b" / "sparks.txt")
    assert spark_lines._file() == (tmp_path / "b" / "sparks.txt").resolve()


def test_two_editors_saving_at_once_cannot_lose_a_change(tmp_path, monkeypatch):
    """Both read the same version; one is stored and the other is told, never both stored."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "sparks.txt"
    path.write_text(OWN, encoding="utf-8")
    version = str(sparks.editor_state(path)["version"])
    both_have_read = threading.Barrier(2)
    real = sparks._read_file

    def slow_read(p):
        text = real(p)
        try:
            both_have_read.wait(timeout=0.5)
        except threading.BrokenBarrierError:
            pass  # the other editor is waiting for the lock, as it should
        return text

    monkeypatch.setattr(sparks, "_read_file", slow_read)

    def save(group):
        try:
            sparks.save_groups(path, {group: [f"new {group}"]}, version=version)
            return "saved"
        except sparks.EditConflict:
            return "conflict"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(save, ["recover", "focus"])) == ["conflict", "saved"]
