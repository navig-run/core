"""Calendar and email alerts read in the operator's language.

``ProactiveEngine`` pushed "Coming up at 10:30: …" and "New email from …" in
English whatever ``user.language`` said.
"""

from __future__ import annotations

import pytest

from navig.agent.proactive import engine
from navig.core import i18n

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("lang", "soon", "mail"),
    [
        ("en", "Coming up at 10:30: Standup", "New email from Anna"),
        ("ru", "Скоро, в 10:30: Standup", "Новое письмо от Anna"),
        ("fr", "Bientôt, à 10:30 : Standup", "Nouvel e-mail de Anna"),
    ],
)
def test_alert_titles_follow_the_language(lang, soon, mail, monkeypatch) -> None:
    monkeypatch.setattr(i18n, "current_language", lambda: lang)
    assert engine._t("proactive.calendar_soon", "x", time="10:30", title="Standup") == soon
    assert engine._t("proactive.email_new", "x", sender="Anna") == mail


def test_a_missing_key_falls_back_to_the_english_line() -> None:
    assert engine._t("proactive.never_written", "Coming up") == "Coming up"


def test_the_engine_sends_through_the_keys() -> None:
    """The helper is only worth something if the alert calls use it."""
    source = __import__("inspect").getsource(engine)
    assert '"proactive.calendar_soon"' in source and '"proactive.email_new"' in source
