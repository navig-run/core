"""The dashboard endpoints: off the event loop, honest about errors, cheap to poll.

Both dashboards (desktop OS + Telegram Mini App) poll these. Each test pins one
behaviour that was wrong:

* ``/apps/goals`` walked every space and parsed every ROADMAP.md ON THE EVENT LOOP,
  with no error handling (an unreadable spaces dir was aiohttp's bare 500 page);
* ``/apps/health`` let a habit-schedule read failure escape as a bare 500;
* ``/apps/tasks`` reported a server failure as 400 and every habit streak as a
  literal 0 — "you broke your streak" on every habit, every day;
* ``/monitor`` collected services + ports on every 5s dashboard poll.
"""

from __future__ import annotations

import json
import threading
from datetime import date, timedelta

import pytest

pytest.importorskip("aiohttp")

pytestmark = pytest.mark.integration


class _Req:
    def __init__(self, query: dict | None = None) -> None:
        self.query = query or {}
        self.app: dict = {}


def _body(resp) -> dict:
    return json.loads(resp.body.decode())


# ── /apps/goals ───────────────────────────────────────────────────────────────


@pytest.fixture
def spaces(tmp_path, monkeypatch):
    from navig.gateway.deck.routes import apps as apps_mod

    root = tmp_path / "spaces"
    root.mkdir()
    monkeypatch.setattr(apps_mod, "_get_spaces_dir", lambda: root)
    monkeypatch.setattr(apps_mod, "_ROADMAP_CACHE", {})
    return root


def _roadmap(root, name: str, text: str):
    d = root / name
    d.mkdir(exist_ok=True)
    p = d / "ROADMAP.md"
    p.write_text(text, encoding="utf-8")
    return p


async def test_goals_scan_runs_off_the_event_loop(spaces, monkeypatch):
    from navig.gateway.deck.routes import apps as apps_mod

    _roadmap(spaces, "ship-it", "- [x] one\n- [ ] two\n")
    loop_thread = threading.get_ident()
    seen: list[int] = []
    real = apps_mod._collect_goals

    def spy(root):
        seen.append(threading.get_ident())
        return real(root)

    monkeypatch.setattr(apps_mod, "_collect_goals", spy)
    data = _body(await apps_mod.handle_deck_apps_goals(_Req()))["data"]

    assert seen and seen[0] != loop_thread
    assert data["goals"][0]["id"] == "ship-it"
    assert data["goals"][0]["progress_pct"] == 50


async def test_goals_reparses_a_roadmap_only_when_it_changes(spaces, monkeypatch):
    from navig.gateway.deck.routes import apps as apps_mod

    path = _roadmap(spaces, "a", "- [ ] one\n")
    calls: list[str] = []
    real = apps_mod._parse_roadmap_milestones

    def counting(p):
        calls.append(str(p))
        return real(p)

    monkeypatch.setattr(apps_mod, "_parse_roadmap_milestones", counting)
    await apps_mod.handle_deck_apps_goals(_Req())
    await apps_mod.handle_deck_apps_goals(_Req())
    assert len(calls) == 1, "an unchanged roadmap must come from the cache"

    path.write_text("- [x] one\n- [x] two\n", encoding="utf-8")
    data = _body(await apps_mod.handle_deck_apps_goals(_Req()))["data"]
    assert len(calls) == 2, "a changed roadmap must be re-parsed"
    assert data["goals"][0]["progress_pct"] == 100


async def test_goals_with_no_spaces_dir_is_an_empty_list(tmp_path, monkeypatch):
    from navig.gateway.deck.routes import apps as apps_mod

    monkeypatch.setattr(apps_mod, "_get_spaces_dir", lambda: tmp_path / "absent")
    body = _body(await apps_mod.handle_deck_apps_goals(_Req()))
    assert body == {"ok": True, "data": {"goals": []}}


async def test_goals_failure_is_a_json_500(spaces, monkeypatch):
    from navig.gateway.deck.routes import apps as apps_mod

    def boom(_root):
        raise PermissionError("denied")

    monkeypatch.setattr(apps_mod, "_collect_goals", boom)
    resp = await apps_mod.handle_deck_apps_goals(_Req())
    assert resp.status == 500
    assert _body(resp)["ok"] is False


# ── /apps/health ──────────────────────────────────────────────────────────────


async def test_health_habit_read_failure_is_a_json_500(monkeypatch):
    from navig.gateway.deck.routes import apps as apps_mod

    async def boom():
        raise OSError("locked")

    monkeypatch.setattr(apps_mod, "_async_load_cron_jobs", boom)
    resp = await apps_mod.handle_deck_apps_health(_Req())
    assert resp.status == 500
    assert "habits" in _body(resp)["error"].lower()


# ── /apps/tasks ───────────────────────────────────────────────────────────────


def _habit_job(key: str, last_run: str | None = None) -> dict:
    from navig.scheduler.habit_store import HABIT_NAME_PREFIX

    return {"id": f"j-{key}", "name": f"{HABIT_NAME_PREFIX}{key}", "command": "", "last_run": last_run}


@pytest.fixture
def tasks_env(monkeypatch):
    from navig.gateway.deck.routes import apps as apps_mod

    state: dict = {"jobs": [], "rows": []}

    async def _tasks():
        return []

    async def _jobs():
        return state["jobs"], 0

    monkeypatch.setattr(apps_mod, "_async_load_tasks", _tasks)
    monkeypatch.setattr(apps_mod, "_async_load_cron_jobs", _jobs)
    monkeypatch.setattr(apps_mod, "_read_habit_tracker_rows", lambda: state["rows"])
    monkeypatch.setattr(apps_mod, "_habit_labels_done_today", lambda _jobs, _today: state.get("done", set()))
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
    assert habits[0]["streak"] == 3


async def test_a_tick_today_extends_the_tracker_streak(tasks_env):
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
    assert habits[0]["streak"] == 2


async def test_no_history_is_null_not_zero(tasks_env):
    from navig.gateway.deck.routes import apps as apps_mod

    tasks_env["jobs"] = [_habit_job("read")]
    habits = _body(await apps_mod.handle_deck_apps_tasks_get(_Req()))["data"]["habits"]
    assert habits[0]["streak"] is None


async def test_unreadable_tracker_is_null_not_zero(tasks_env):
    from navig.gateway.deck.routes import apps as apps_mod

    tasks_env["jobs"] = [_habit_job("read")]
    tasks_env["rows"] = None
    habits = _body(await apps_mod.handle_deck_apps_tasks_get(_Req()))["data"]["habits"]
    assert habits[0]["streak"] is None


async def test_tasks_server_failure_is_500_not_400(monkeypatch):
    from navig.gateway.deck.routes import apps as apps_mod

    async def boom():
        raise OSError("locked")

    monkeypatch.setattr(apps_mod, "_async_load_tasks", boom)
    resp = await apps_mod.handle_deck_apps_tasks_get(_Req())
    assert resp.status == 500


# ── /monitor?scope=vitals ─────────────────────────────────────────────────────


async def test_vitals_scope_skips_services_and_ports(monkeypatch):
    from navig.commands import monitor
    from navig.gateway.deck.routes import monitor as mon_route

    def no(*_a, **_k):
        raise AssertionError("the dashboard poll must not enumerate services or ports")

    monkeypatch.setattr(monitor, "get_services_info", no)
    monkeypatch.setattr(monitor, "get_ports_info", no)
    monkeypatch.setattr(monitor, "get_system_disk", lambda: [{"mountpoint": "C:\\", "percent": 50.0}])
    monkeypatch.setattr(monitor, "get_memory_info", lambda: {"ram": {"percent": 40.0}})
    monkeypatch.setattr(monitor, "get_cpu_info", lambda: {"overall_percent": 10.0})
    monkeypatch.setattr(monitor, "get_uptime_info", lambda: {})
    monkeypatch.setattr(mon_route, "_cache", {})
    monkeypatch.setattr(mon_route, "_locks", {})

    data = _body(await mon_route.handle_deck_monitor_all(_Req({"scope": "vitals"})))["data"]
    assert data["cpu"]["overall_percent"] == 10.0
    assert data["memory"]["ram"]["percent"] == 40.0
    assert "services" not in data and "ports" not in data
