"""The deck inbox must show and answer approvals that outlived a daemon restart.

After a restart the ApprovalManager's in-memory view is empty, while the journal and
resume record on disk still hold the ask — and ``ApprovalManager.respond`` resolves a late
answer from them. The deck used to read only the in-memory view, so the ask vanished from
the inbox and answering it directly returned 404.
"""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from navig.approval import journal, resume
from navig.gateway.deck.routes import requests as deck_requests


class EmptyAfterRestartManager:
    """The manager as it is right after a restart: nothing pending in memory."""

    def __init__(self) -> None:
        self.responded: list[tuple[str, bool]] = []

    def get_pending(self) -> list:
        return []

    def get_request(self, _request_id: str):
        return None

    async def respond(self, request_id: str, approved: bool, reason: str | None = None) -> bool:
        self.responded.append((request_id, approved))
        return False  # no live waiter — the late-answer path ran


@pytest.fixture()
def durable_store(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "_store_path", lambda: tmp_path / "pending.json")
    monkeypatch.setattr(resume, "_store_path", lambda: tmp_path / "resumable.json")
    journal.record_pending("req-1", command="deploy prod", channel="telegram", user_id="7", level="dangerous")
    resume.record("req-1", session_key="s", channel="telegram", user_id="7", tool_name="deploy")
    return tmp_path


async def _client(am) -> TestClient:
    app = web.Application()
    app["gateway"] = type("GW", (), {"approval_manager": am, "request_registry": None})()
    app.router.add_get("/api/deck/requests", deck_requests.handle_deck_requests_list)
    app.router.add_post("/api/deck/requests/{request_id}/respond", deck_requests.handle_deck_requests_respond)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def test_a_durable_approval_is_listed_after_a_restart(durable_store) -> None:
    client = await _client(EmptyAfterRestartManager())
    try:
        res = await client.get("/api/deck/requests")
        data = (await res.json())["data"]["requests"]
        assert [r["id"] for r in data] == ["req-1"]
        assert data[0]["kind"] == "approval" and data[0]["body"] == "deploy prod"
    finally:
        await client.close()


async def test_answering_a_durable_approval_reaches_the_manager(durable_store) -> None:
    am = EmptyAfterRestartManager()
    client = await _client(am)
    try:
        res = await client.post("/api/deck/requests/req-1/respond", json={"choice": "approve"})
        assert res.status == 200
        assert am.responded == [("req-1", True)]
        assert journal.list_pending() == {}, "an answered ask leaves the inbox"
    finally:
        await client.close()


async def test_an_unknown_id_is_still_not_found(durable_store) -> None:
    am = EmptyAfterRestartManager()
    client = await _client(am)
    try:
        res = await client.post("/api/deck/requests/nope/respond", json={"choice": "approve"})
        assert res.status == 404
        assert am.responded == []
    finally:
        await client.close()
