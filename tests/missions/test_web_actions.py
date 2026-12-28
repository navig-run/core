"""Last clicks waiting for the operator: asked once, pressed once, only as approved."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from navig.agent.tools.browser_gate import LastClick
from navig.missions import web_actions as wa


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    path = tmp_path / "approvals" / "web_actions.json"
    monkeypatch.setattr(wa, "_path", lambda: path)
    return path


def click(fingerprint="f1", **kw):
    return LastClick(kind="pay", site="shop.example", url="https://shop.example/", label="Payer",
                     amount="49,90 €", fields=(("Name", "A"),), fingerprint=fingerprint, **kw)


def test_the_same_click_is_asked_once():
    row, new = wa.request("g1", click())
    again, second = wa.request("g1", click())
    assert (new, second, again["id"]) == (True, False, row["id"])
    assert len(wa.uncarded("g1")) == 1
    wa.mark_carded(row["id"])
    assert wa.uncarded("g1") == []


def test_an_approval_works_once_and_only_for_its_click_and_goal():
    row, _ = wa.request("g1", click())
    assert wa.take_approved("g1", "f1") is None, "asked is not approved"
    wa.decide(row["id"], True)
    assert wa.take_approved("g1", "changed") is None
    assert wa.take_approved("g2", "f1") is None
    assert wa.take_approved("g1", "f1")["id"] == row["id"]
    assert wa.take_approved("g1", "f1") is None


def test_a_declined_click_is_remembered_and_never_asked_again():
    row, _ = wa.request("g1", click())
    wa.decide(row["id"], False)
    again, new = wa.request("g1", click())
    assert not new and again["state"] == wa.DECLINED
    assert wa.decide(row["id"], True) == (None, "declined")


def test_an_approval_lapses(monkeypatch):
    row, _ = wa.request("g1", click())
    wa.decide(row["id"], True)
    later = time.time() + wa.APPROVED_FOR_S + 5
    monkeypatch.setattr(wa.time, "time", lambda: later)
    assert wa.take_approved("g1", "f1") is None


def test_the_prompt_names_what_is_approved_waiting_and_declined():
    ids = [wa.request("g1", click(f))[0]["id"] for f in ("a", "b", "c")]
    wa.decide(ids[0], True)
    wa.decide(ids[2], False)
    text = wa.prompt_paragraph("g1")
    assert "APPROVED" in text and "Name: 'A'" in text
    assert "WAIT" in text and "DECLINED" in text
    assert wa.prompt_paragraph("other") == ""


async def test_the_card_goes_out_once_and_approve_starts_a_cycle(monkeypatch):
    from navig.telegram import web_cards
    from navig.telegram.cards import Action

    row, _ = wa.request("g1", click())
    sent, outcome = [], {"value": "failed"}

    async def dispatch(type_key, title, body="", **kw):
        sent.append((type_key, body, kw["keyboard"]))
        return {"telegram": {"outcome": outcome["value"]}}

    monkeypatch.setattr("navig.notify.router.dispatch", dispatch)
    goal = {"id": "g1", "title": "Licence"}
    assert await web_cards.send_waiting(None, goal) == 0, "a card that did not arrive asked nobody"
    outcome["value"] = "accepted"
    assert await web_cards.send_waiting(None, goal) == 1
    assert await web_cards.send_waiting(None, goal) == 0
    kind, body, keyboard = sent[-1]
    assert kind == "approval" and "shop.example" in body and "49,90 €" in body and "Name: A" in body
    assert [b.get("callback_data") for b in keyboard[0]] == [f"cd:web:yes:{row['id']}", f"cd:web:no:{row['id']}"]

    started = []
    monkeypatch.setattr(web_cards, "_start", lambda goal_id, action: bool(started.append(goal_id)) or True)
    await web_cards.handle(Action("web", "yes", row["id"]))
    assert started == ["g1"] and wa.get(row["id"])["state"] == wa.APPROVED
    await web_cards.handle(Action("web", "yes", row["id"]))
    assert started == ["g1"], "a second press does nothing"


def test_a_click_that_cannot_be_saved_is_not_reported_as_asked(monkeypatch):
    monkeypatch.setattr(wa, "_save", lambda data: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        wa.request("g1", SimpleNamespace(**click().__dict__))
