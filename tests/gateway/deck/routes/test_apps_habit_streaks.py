"""`/apps/tasks` habit streaks come from `habits.csv`, never a literal zero.

The old handler answered `"streak": 0` for every habit — "you broke your streak"
on every habit, every day — because the cron job only keeps `last_run`. The space's
tracker is the history, so the streak is counted from it, and a habit with no
history answers `null`: "not measured" and "you did zero" are different claims.

A server failure also used to answer 400; the request was fine, so it is a 500.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

pytestmark = pytest.mark.integration


class _Req:
    def __init__(self, query: dict | None = None) -> None:
        self.query = query or {}
        self.app: dict = {}


def _body(resp) -> dict:
    return json.loads(resp.body.decode())


def _habit_job(key: str, last_run: str | None = None) -> dict:
    from navig.scheduler.habit_store import HABIT_NAME_PREFIX

    return {"id": f"j-{key}", "name": f"{HABIT_NAME_PREFIX}{key}", "command": "", "last_run": last_run}


@pytest.fixture
def tasks_env(monkeypatch):
    from navig.gateway.deck.routes import apps as apps_mod

    # "done" = today's RECORDS; stubbed so no test reads the operator's habits.csv.
    state: dict = {"jobs": [], "rows": [], "done": set()}

    async def _tasks():
        return []

    async def _jobs():
        return state["jobs"], 0

    monkeypatch.setattr(apps_mod, "_async_load_tasks", _tasks)
    monkeypatch.setattr(apps_mod, "_async_load_cron_jobs", _jobs)
    monkeypatch.setattr(apps_mod, "_read_habit_tracker_rows", lambda: state["rows"])
    monkeypatch.setattr(apps_mod, "_habit_labels_done_today", lambda _jobs, _today: state["done"])
    return state


async def test_streak_is_counted_from_the_tracker(tasks_env):
    from navig.gateway.deck.routes import apps as apps_mod

    today = date.today()
    tasks_env["jobs"] = [_habit_job("wake")]
    tasks_env["rows"] = [
        {"date": (today - timedelta(days=n)).isoformat(), "habit": "wake", "completed": "yes"}
        for n in (1, 2, 3)
    ]
    habits = _body(await apps_mod.handle_deck_apps_tasks_get(_Req()))["data"]["habits"]
    assert habits[0]["streak"] == 3, "three consecutive days before today is a 3-day streak"


async def test_a_record_today_extends_the_tracker_streak(tasks_env):
    """Today's done record (a deck tick writes one) counts with yesterday's."""
    from navig.gateway.deck.routes import apps as apps_mod

    today = date.today()
    tasks_env["jobs"] = [_habit_job("wake", last_run=f"{today.isoformat()}T07:00:00")]
    tasks_env["rows"] = [
        {"date": (today - timedelta(days=1)).isoformat(), "habit": "wake", "completed": "yes"}
    ]
    tasks_env["done"] = {"wake"}
    habits = _body(await apps_mod.handle_deck_apps_tasks_get(_Req()))["data"]["habits"]
    assert habits[0]["completed_today"] is True
    assert habits[0]["streak"] == 2, "today's record + yesterday's"


async def test_a_reminder_that_fired_is_not_a_habit_done(tasks_env):
    """2026-12-13: Life read 5/12 done while Health read 0/12 the same morning.

    The scheduler stamps last_run when a habit's REMINDER fires, so counting
    last_run ticked every habit whose ping had gone out, done or not.
    """
    from navig.gateway.deck.routes import apps as apps_mod

    today = date.today()
    tasks_env["jobs"] = [_habit_job("wake", last_run=f"{today.isoformat()}T07:00:00")]
    habits = _body(await apps_mod.handle_deck_apps_tasks_get(_Req()))["data"]["habits"]
    assert habits[0]["completed_today"] is False


async def test_no_history_is_null_not_zero(tasks_env):
    from navig.gateway.deck.routes import apps as apps_mod

    tasks_env["jobs"] = [_habit_job("read")]
    habits = _body(await apps_mod.handle_deck_apps_tasks_get(_Req()))["data"]["habits"]
    assert habits[0]["streak"] is None, "no history is 'not measured', not 'you did zero'"


async def test_a_habit_with_no_message_is_titled_by_its_english_word(tasks_env, monkeypatch):
    """2026-12-12: the dashboard's Recent wins read `wake`, `spark_am`, `spark_pm`.

    A habit job whose command carries no embedded message fell back to its raw
    tracker key. It now takes the key's ENGLISH word even when the brain's global
    language is Russian (NAVIG OS ships no Russian), and keeps the raw key.
    """
    from navig.core import i18n
    from navig.gateway.deck.routes import apps as apps_mod

    monkeypatch.setattr(i18n, "current_language", lambda: "ru")
    tasks_env["jobs"] = [_habit_job("wake"), _habit_job("spark_am"), _habit_job("my_own_habit")]
    habits = _body(await apps_mod.handle_deck_apps_tasks_get(_Req()))["data"]["habits"]
    assert [(h["title"], h["key"]) for h in habits] == [
        ("Wake", "wake"), ("Morning spark", "spark_am"), ("my_own_habit", "my_own_habit")]


async def test_unreadable_tracker_is_null_not_zero(tasks_env):
    from navig.gateway.deck.routes import apps as apps_mod

    tasks_env["jobs"] = [_habit_job("read")]
    tasks_env["rows"] = None
    habits = _body(await apps_mod.handle_deck_apps_tasks_get(_Req()))["data"]["habits"]
    assert habits[0]["streak"] is None


async def test_a_server_failure_is_500_not_400(monkeypatch):
    from navig.gateway.deck.routes import apps as apps_mod

    async def boom():
        raise OSError("tasks store locked")

    monkeypatch.setattr(apps_mod, "_async_load_tasks", boom)
    resp = await apps_mod.handle_deck_apps_tasks_get(_Req())
    assert resp.status == 500, "the request was well-formed; the server failed"


async def test_a_habit_carries_its_short_name_beside_the_reminder_sentence(tasks_env):
    """2026-12-13: Life listed habits by their reminder SENTENCE.

    A job whose command embeds a message titled the row with the whole ping
    ("Out of the house, 30 minutes — now, while the day is still yours…"), while
    its neighbours read "Wake". `title` keeps the sentence for existing clients;
    `name` is the short word, null when the key has none.
    """
    import base64

    from navig.gateway.deck.routes import apps as apps_mod

    sentence = "Out of the house, 30 minutes."
    job = _habit_job("out_weekend")
    job["command"] = "navig:habit:" + base64.b64encode(sentence.encode()).decode()
    tasks_env["jobs"] = [job, _habit_job("my_own_habit")]
    habits = _body(await apps_mod.handle_deck_apps_tasks_get(_Req()))["data"]["habits"]
    assert [(h["title"], h["name"]) for h in habits] == [
        (sentence, "Weekend walk"), ("my_own_habit", None)]
