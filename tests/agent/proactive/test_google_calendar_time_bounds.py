"""GoogleCalendar.list_events sends RFC 3339 bounds for tz-aware datetimes.

`navig calendar list` passes `datetime.now().astimezone()`; `isoformat() + "Z"` on an
aware value produced `2026-07-25T18:32:57+02:00Z`, which the Calendar API rejects.
"""

from __future__ import annotations

import importlib
import sys
from datetime import datetime, timedelta, timezone
from types import ModuleType

import pytest

from tests.fixtures.module_eviction import evicted_modules


@pytest.fixture
def google_calendar(monkeypatch):
    # google.auth & co. are not navig dependencies; stub them so the module imports.
    stubs = {
        "google": ModuleType("google"),
        "google.auth": ModuleType("google.auth"),
        "google.auth.transport": ModuleType("google.auth.transport"),
        "google.auth.transport.requests": ModuleType("google.auth.transport.requests"),
        "google_auth_oauthlib": ModuleType("google_auth_oauthlib"),
        "google_auth_oauthlib.flow": ModuleType("google_auth_oauthlib.flow"),
        "googleapiclient": ModuleType("googleapiclient"),
        "googleapiclient.discovery": ModuleType("googleapiclient.discovery"),
    }
    stubs["google.auth.transport.requests"].Request = object
    stubs["google_auth_oauthlib.flow"].InstalledAppFlow = object
    stubs["googleapiclient.discovery"].build = lambda *a, **k: None
    for name, mod in stubs.items():
        monkeypatch.setitem(sys.modules, name, mod)
    import navig.agent.proactive as package

    # Stub the parent attribute ONLY when the eviction tracks the module entry: when the
    # module is absent, evicted_modules' finally drops the attribute its re-import bound
    # inside the block, and a raising=False stub of an attribute that was never there
    # undoes as a delattr of nothing — AttributeError at teardown whenever any earlier
    # file imported this package before these stubs existed (the package's own
    # `from .google_calendar import` fails on the missing google deps and never binds).
    if "navig.agent.proactive.google_calendar" in sys.modules:
        monkeypatch.setattr(package, "google_calendar", None, raising=False)
    # evicted_modules, not a raw delitem: the module imported inside the eviction
    # must be purged with it (tests/quality/test_sys_modules_eviction.py).
    with evicted_modules(monkeypatch, ("navig.agent.proactive.google_calendar",)):
        yield importlib.import_module("navig.agent.proactive.google_calendar")


class _Service:
    def __init__(self):
        self.kwargs: dict = {}

    def events(self):
        return self

    def list(self, **kwargs):
        self.kwargs = kwargs
        return self

    def execute(self):
        return {"items": []}


async def test_aware_bounds_are_sent_as_utc_rfc3339(google_calendar):
    cal = google_calendar.GoogleCalendar.__new__(google_calendar.GoogleCalendar)
    cal.service = _Service()
    plus_two = timezone(timedelta(hours=2))
    start = datetime(2026, 7, 25, 18, 32, 57, tzinfo=plus_two)

    await cal.list_events(start, start + timedelta(hours=1))

    assert cal.service.kwargs["timeMin"] == "2026-07-25T16:32:57Z"
    assert cal.service.kwargs["timeMax"] == "2026-07-25T17:32:57Z"


async def test_naive_bounds_keep_their_z_suffix(google_calendar):
    cal = google_calendar.GoogleCalendar.__new__(google_calendar.GoogleCalendar)
    cal.service = _Service()
    start = datetime(2026, 7, 25, 18, 0, 0)

    await cal.list_events(start, start + timedelta(hours=1))

    assert cal.service.kwargs["timeMin"] == "2026-07-25T18:00:00Z"
