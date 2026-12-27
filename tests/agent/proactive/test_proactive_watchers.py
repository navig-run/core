"""The proactive engine as the single owner of a registered watcher's cadence.

A capability that keeps its own notion of "due" (the Calendar plugin's imported agenda)
registers one tick here rather than running a loop of its own. These pin what that seam
promises: a locally imported calendar is a real source with no Google account and no
mailbox; a source added after boot starts the engine without a restart; switching
``proactive.enabled`` off stops deliveries within a cycle; and an all-day entry from a live
feed is never announced as a meeting at 00:00.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from navig.agent.proactive import engine as engine_mod
from navig.agent.proactive.alert_ledger import AlertLedger
from navig.agent.proactive.engine import ProactiveEngine
from navig.agent.proactive.providers import CalendarEvent


@pytest.fixture(autouse=True)
def _clean_watchers(monkeypatch):
    monkeypatch.setattr(engine_mod, "_WATCHERS", {})
    monkeypatch.setattr(engine_mod, "_proactive_enabled", lambda: True)


@pytest.fixture
def sent(monkeypatch):
    out: list[tuple] = []

    async def fake_dispatch(type_key, title, body="", **kw):
        out.append((type_key, title, body))
        return {}

    monkeypatch.setattr("navig.notify.router.dispatch", fake_dispatch)
    return out


def _engine(tmp_path, events=()):
    eng = ProactiveEngine()
    eng.trigger_manager = SimpleNamespace(process_event=lambda e: None)
    eng._ledger = AlertLedger(tmp_path / "alerted.json")
    if events:
        eng.set_calendar_provider(SimpleNamespace(list_events=_async_return(list(events))))
    return eng


def _async_return(value):
    async def call(*_args, **_kwargs):
        return value

    return call


def _ticker():
    calls = []

    async def tick():
        calls.append(datetime.now())

    return tick, calls


async def test_a_registered_watcher_ticks_on_every_engine_cycle(tmp_path, sent):
    tick, calls = _ticker()
    engine_mod.register_watcher("calendar", tick, has_work=lambda: True)
    eng = _engine(tmp_path)

    await eng.run_checks(None)
    await eng.run_checks(None)

    assert len(calls) == 2
    assert eng.provider_status["watcher:calendar"] == "ok"
    assert engine_mod.watchers() == ["calendar"]


async def test_a_local_calendar_alone_is_a_real_source_no_google_no_mailbox(tmp_path):
    eng = _engine(tmp_path)
    assert eng.has_real_provider() is False  # only the mocks: nothing to watch

    tick, _ = _ticker()
    state = {"calendars": 0}
    engine_mod.register_watcher("calendar", tick, has_work=lambda: state["calendars"] > 0)
    assert eng.has_real_provider() is False  # registered, but still empty

    state["calendars"] = 1  # the first import
    assert eng.has_real_provider() is True

    state["calendars"] = 0  # the last calendar was removed
    assert eng.has_real_provider() is False


async def test_the_first_source_added_after_boot_starts_the_engine_without_a_restart(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    started = asyncio.Event()

    async def fake_start():
        eng.running = True
        started.set()

    monkeypatch.setattr(eng, "start", fake_start)
    monkeypatch.setattr(engine_mod, "get_proactive_engine", lambda: eng)
    tick, _ = _ticker()
    state = {"calendars": 0}
    engine_mod.register_watcher("calendar", tick, has_work=lambda: state["calendars"] > 0)

    assert engine_mod.ensure_running() is False  # boot: nothing to watch
    state["calendars"] = 1
    assert engine_mod.ensure_running() is True
    await asyncio.wait_for(started.wait(), 2)
    assert engine_mod.ensure_running() is True  # already running: no second loop


async def test_switching_proactive_off_stops_watchers_within_a_cycle_and_back_on_resumes(tmp_path, monkeypatch, sent):
    tick, calls = _ticker()
    engine_mod.register_watcher("calendar", tick, has_work=lambda: True)
    eng = _engine(tmp_path)
    enabled = {"on": True}
    monkeypatch.setattr(engine_mod, "_proactive_enabled", lambda: enabled["on"])

    await eng.run_checks(None)
    enabled["on"] = False
    await eng.run_checks(None)
    assert len(calls) == 1 and eng.provider_status["watcher:calendar"] == "off"
    assert engine_mod.ensure_running() is False

    enabled["on"] = True
    await eng.run_checks(None)
    assert len(calls) == 2 and eng.provider_status["watcher:calendar"] == "ok"


async def test_a_failing_watcher_is_its_own_status_line_not_the_whole_cycle(tmp_path, sent):
    async def broken():
        raise RuntimeError("calendar store is locked")

    tick, calls = _ticker()
    engine_mod.register_watcher("broken", broken)
    engine_mod.register_watcher("calendar", tick)
    eng = _engine(tmp_path)

    await eng.run_checks(None)

    assert eng.provider_status["watcher:broken"] == "error: calendar store is locked"
    assert eng.provider_status["watcher:calendar"] == "ok" and len(calls) == 1
    assert eng.last_check_status == "success"


def test_a_watcher_needs_a_name_and_a_tick():
    with pytest.raises(ValueError):
        engine_mod.register_watcher("", lambda: None)
    with pytest.raises(ValueError):
        engine_mod.register_watcher("calendar", None)
    tick, _ = _ticker()
    engine_mod.register_watcher("calendar", tick)
    engine_mod.unregister_watcher("calendar")
    assert engine_mod.watchers() == []


async def test_an_all_day_entry_from_a_live_feed_is_not_announced_as_a_midnight_meeting(tmp_path, sent):
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    plan = CalendarEvent(id="d1", title="Plan the week", start=midnight, end=midnight + timedelta(days=1))
    plan.all_day = True  # set by the provider from VALUE=DATE, at the parser
    meeting = CalendarEvent(id="m1", title="Deploy window", start=midnight, end=midnight + timedelta(minutes=30))
    eng = _engine(tmp_path, events=[plan, meeting])

    await eng.run_checks(None)

    titles = [title for _type, title, _body in sent]
    assert len(titles) == 1 and "Deploy window" in titles[0]  # the real 00:00 meeting still alerts
    assert not any("Plan the week" in t for t in titles)


def test_the_documented_setup_reaches_the_engine(monkeypatch):
    """`navig proactive setup --calendar ics` writes ``proactive.calendar``; the engine read
    only the legacy top-level ``calendar`` key, so that feed never reached it."""
    pytest.importorskip("navig_calendar.ics")
    config = {"proactive": {"calendar": {"enabled": "true", "provider": "ics", "url": "https://cal.example/feed.ics"}}}
    eng = ProactiveEngine()
    eng.trigger_manager = SimpleNamespace(process_event=lambda e: None)
    monkeypatch.setattr(
        "navig.config.get_config_manager", lambda: SimpleNamespace(global_config=config)
    )

    eng.init_providers()

    assert type(eng.calendar).__name__ == "ICSCalendarProvider"
    assert eng.calendar.url == "https://cal.example/feed.ics"
    assert eng.has_real_provider() is True


def test_a_disabled_proactive_calendar_node_is_ignored(monkeypatch):
    config = {"proactive": {"calendar": {"enabled": "false", "provider": "ics", "url": "https://cal.example/feed.ics"}}}
    eng = ProactiveEngine()
    eng.trigger_manager = SimpleNamespace(process_event=lambda e: None)
    monkeypatch.setattr(
        "navig.config.get_config_manager", lambda: SimpleNamespace(global_config=config)
    )

    eng.init_providers()

    assert type(eng.calendar).__name__ == "MockCalendar"
