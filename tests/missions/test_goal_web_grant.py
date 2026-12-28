"""The ``web`` grant, and a goal that keeps working when one question is open."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from navig.contracts.mission import Mission
from navig.contracts.store import RuntimeStore
from navig.missions import standing_goals as sg
from navig.missions.executor import MissionExecutor
from navig.tools import approval as ap


@pytest.fixture
def grant(tmp_path, monkeypatch):
    spaces, workspace, goal = (tmp_path / n for n in ("spaces", "workspace", "goal"))
    for folder in (spaces, workspace, goal):
        folder.mkdir()
    monkeypatch.setattr("navig.platform.paths.spaces_dir", lambda: spaces)
    monkeypatch.setattr("navig.platform.paths.workspace_dir", lambda: workspace)
    return ap.MissionGrant(mission_id="m1", goal_id="g1", web_access=True, workspace=str(goal),
                           write_tools=frozenset({"wiki_write"}))


async def _call(grant, tool, **params):
    with ap.mission_grant(grant):
        return await ap.gate_agent_tool_call(tool, parameters=params)


async def test_a_web_goal_has_no_shell_and_writes_no_files(grant):
    for command in ("ls", "cat /etc/passwd", "rm -rf /"):
        assert "no shell" in await _call(grant, "bash_exec", command=command)
    assert await _call(grant, "write_file", path="x", content="y") is not None
    assert await _call(grant, "browser_tool", command="snapshot") is None
    assert await _call(grant, "wiki_write", title="x") is None
    assert "bash_exec" not in {t for name in sg.GRANT_TOOLSETS["web"] for t in _tools(name)}


def _tools(name):
    from navig.agent.toolsets import TOOLSETS

    return TOOLSETS.get(name) or []


async def test_a_web_goal_reads_only_the_operators_records_and_never_a_secret(grant, tmp_path):
    assert await _call(grant, "read_file", path=str(tmp_path / "spaces" / "a" / "plan.md")) is None
    assert await _call(grant, "read_file", path="notes.md") is None
    for path in (str(tmp_path / "config.yaml"), "../outside.txt", str(tmp_path / "spaces" / "a" / ".env"),
                 ".browser/Default/Cookies", str(tmp_path / "spaces" / "a" / "server.key")):
        assert await _call(grant, "read_file", path=path) is not None, path


def test_only_a_goal_can_carry_the_grant(tmp_path):
    ex = MissionExecutor(SimpleNamespace(config_manager=SimpleNamespace(global_config={})),
                         store=RuntimeStore(store_dir=tmp_path / "rt"))
    meta = {"web_access": True}
    assert ex._web_access_for(Mission(title="t", capability="goal", metadata=meta))
    assert not ex._web_access_for(Mission(title="t", capability="heartbeat", metadata=meta))
    assert ex._max_iterations_for(Mission(title="t", capability="goal", metadata=meta)) == 30


GOAL = {"id": "g1", "title": "T", "objective": "O", "max_cycles": 10, "cycles_run": 1, "grant_scope": "web"}


def test_one_open_question_does_not_stop_the_goal_but_two_in_a_row_do():
    assert sg.next_state(GOAL, succeeded=True, done=False, blocked=True) == ("active", sg.BLOCKED_ONCE_WHY)
    assert sg.next_state(GOAL, succeeded=True, done=False, blocked=True, was_blocked=True) == ("paused", sg.BLOCKED_WHY)
    last = {**GOAL, "cycles_run": 9}
    assert sg.next_state(last, succeeded=True, done=False, blocked=True)[0] == "paused"


def test_was_blocked_reads_the_last_cycle_and_an_answer_clears_it(monkeypatch):
    monkeypatch.setattr(sg, "history", lambda *a, **k: [{"verdict": "blocked"}])
    assert sg._was_blocked(GOAL)
    assert not sg._was_blocked({**GOAL, "last_report": f"x\n\n{sg.ANSWER_HEADING}\nyes"})


@pytest.mark.parametrize(
    ("text", "past"),
    [
        ("- Go to the meetup on 15 December", True), ("- Répondre avant le 15 décembre", True),
        ("- Встреча 15 декабря", True), ("- Meetup 2026-12-15", True), ("- Meetup le 15/12", True),
        ("- Meetup on 3 January", False), ("- No weight since 18 October", False),
        ("- It costs 12.50 €", False), ("- Choose a school", False),
    ],
)
def test_an_offer_whose_day_is_over_is_noticed(text, past):
    goal = {"last_run_at": "2026-12-13T10:00:00Z", "last_report": f"**Needs you**\n{text}\n\n**Found**\n- 14 December"}
    now = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
    assert sg.names_a_past_date(goal, now=now) is past


def test_the_prompt_says_today_keeps_moving_and_carries_one_agent_task(monkeypatch):
    navig_tasks = pytest.importorskip("navig_tasks.store")
    tasks = [
        {"id": "t-1", "title": "First", "owner": "agent"}, {"id": "t-2", "title": "Second", "owner": "agent"},
        {"id": "t-3", "title": "Mine", "owner": "me"}, {"id": "t-4", "title": "Camp", "owner": "agent", "campaign_id": "c"},
    ]
    monkeypatch.setattr(navig_tasks, "get_store", lambda: SimpleNamespace(list_tasks=lambda **k: tasks))
    monkeypatch.setattr("navig.config.get", lambda key, default=None: "g1" if key == sg.AGENT_TASKS_GOAL_KEY else default)
    first, second = sg.build_prompt(GOAL, 2), sg.build_prompt(GOAL, 3, was_blocked=True)
    assert f"{datetime.now():%Y-%m-%d}" in first
    assert "t-1" in first and "t-2" not in first and "t-2" in second and "t-1" not in second
    assert "t-3" not in first + second and "t-4" not in first + second
    assert "Do not repeat the question" in second and "Do not repeat the question" not in first
    assert "t-1" not in sg.build_prompt({**GOAL, "id": "g2"}, 2)
