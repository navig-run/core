"""Dismissing an ask must reach the open Inbox.

`replace_pending_by_source` (a card's ask dismissed, a RUN re-triggered) dropped
the request silently: the gateway pushes `requests_update` only through the
registry's `on_request` listeners, so an open Asks tab kept a stale ask whose
answer then 404'd.
"""

from __future__ import annotations

from navig.requests import registry as registry_mod
from navig.requests.registry import RequestRegistry


async def test_replacing_a_pending_ask_notifies_the_listeners(monkeypatch):
    monkeypatch.setattr(registry_mod, "_auto_dispatch_enabled", lambda: False)
    reg = RequestRegistry()
    seen: list[tuple[str, str]] = []
    reg.on_request(lambda req: seen.append((req.id, req.status)))

    rid = await reg.create(title="Run card?", source="card:X")
    seen.clear()

    assert await reg.replace_pending_by_source("card:X") == 1

    assert seen == [(rid, "replaced")], "the dismissal never reached the UI"
    assert reg.get(rid) is None


async def test_nothing_to_replace_notifies_nobody(monkeypatch):
    monkeypatch.setattr(registry_mod, "_auto_dispatch_enabled", lambda: False)
    reg = RequestRegistry()
    seen: list = []
    reg.on_request(seen.append)

    assert await reg.replace_pending_by_source("card:none") == 0
    assert seen == []
