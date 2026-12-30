"""A proactive tip is a message, never an "Approval Required" prompt.

Seen in the operator's chat: a tip about server monitoring and a "shall I run a
health check?" question both arrived as approval requests with the agent's prompt
and a JSON context inside, because each suggestion was submitted as a mission.
"""

from __future__ import annotations

from types import SimpleNamespace

from navig.agent.proactive.engagement import EngagementConfig
from navig.gateway.notifications import TelegramNotifier
from navig.gateway.server import NavigGateway


class _Missions:
    def __init__(self) -> None:
        self.submitted: list = []

    async def submit(self, mission):
        self.submitted.append(mission)
        return mission


def _gateway(monkeypatch, *, notifier: bool = True):
    monkeypatch.setattr("navig.telegram.daily_once.daily_once", lambda _key: True)
    sent: list = []
    n = TelegramNotifier(SimpleNamespace(), 900000001)

    async def _send(notification):
        sent.append(notification)
        return True

    n.send = _send
    gw = SimpleNamespace(
        channels={"telegram": SimpleNamespace(_notifier=n if notifier else None)},
        mission_executor=_Missions(),
        _missions_autonomous_enabled=lambda: True,
    )
    return gw, sent


def _event(action: str, message: str, **context):
    return SimpleNamespace(action=action, messages=[message], context=context)


async def test_a_tip_is_sent_as_the_tip_card_and_raises_no_mission(monkeypatch) -> None:
    gw, sent = _gateway(monkeypatch)

    await NavigGateway._on_proactive_suggestion(
        gw, _event("capability_promo", "Try the monitor", feature="host_monitor", priority=5)
    )

    assert gw.mission_executor.submitted == []
    assert len(sent) == 1
    assert sent[0].card is not None, "the tip lost its card"
    assert sent[0].metadata["feature"] == "host_monitor"
    assert "priority" not in sent[0].metadata


async def test_a_tip_already_sent_today_is_not_repeated(monkeypatch) -> None:
    gw, sent = _gateway(monkeypatch)
    monkeypatch.setattr("navig.telegram.daily_once.daily_once", lambda _key: False)

    await NavigGateway._on_proactive_suggestion(gw, _event("capability_promo", "Try it"))

    assert sent == []


async def test_without_a_telegram_notifier_nothing_is_asked(monkeypatch) -> None:
    gw, sent = _gateway(monkeypatch, notifier=False)

    await NavigGateway._on_proactive_suggestion(gw, _event("checkin", "All good?"))

    assert sent == [] and gw.mission_executor.submitted == []


def test_the_health_check_question_is_off_by_default() -> None:
    assert EngagementConfig().idle_nudge_probability == 0.0
