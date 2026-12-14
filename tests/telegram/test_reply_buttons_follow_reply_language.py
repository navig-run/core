"""The buttons under an AI reply speak the reply's language — French included.

They used to be chosen by a Cyrillic test: Russian or English. A French operator
reading a French answer got "🔍 Explain" / "📖 Go Deeper" under it.
"""

from __future__ import annotations

import pytest

from navig.core import i18n
from navig.gateway.channels import telegram_keyboards as kb

pytestmark = pytest.mark.unit

FR = "Voici comment configurer le serveur : ouvre d'abord le port 22, puis redémarre le service."
RU = "Вот как настроить сервер: сначала открой порт 22, затем перезапусти службу."
EN = "Here is how to configure the server: open port 22 first, then restart the service."


@pytest.mark.parametrize(("text", "lang"), [(FR, "fr"), (RU, "ru"), (EN, "en")])
def test_the_reply_language_is_detected(text: str, lang: str) -> None:
    assert kb._reply_language(text) == lang


def test_a_french_reply_under_an_english_setting_still_gets_french(monkeypatch) -> None:
    monkeypatch.setattr(i18n, "current_language", lambda: "en")
    assert kb._reply_language(FR) == "fr"


def test_an_undetectable_reply_follows_the_operator(monkeypatch) -> None:
    monkeypatch.setattr(i18n, "current_language", lambda: "fr")
    assert kb._reply_language("```\nls -la\n```") == "fr"


def test_a_russian_operator_gets_english_under_a_latin_reply(monkeypatch) -> None:
    """A Latin-script reply was not written in Russian, whatever the setting."""
    monkeypatch.setattr(i18n, "current_language", lambda: "ru")
    assert kb._reply_language("```\nls -la\n```") == "en"


def _labels(rows: list[list[dict[str, str]]]) -> list[str]:
    return [button["text"] for row in rows for button in row]


@pytest.mark.parametrize(
    ("text", "deeper"),
    [(FR, "Approfondir"), (RU, "Глубже"), (EN, "Go Deeper")],
)
def test_the_expand_row_is_written_in_the_reply_language(text: str, deeper: str) -> None:
    builder = kb.ResponseKeyboardBuilder()
    rows = builder._build_expand_rows("h1", "q", text, kb.ContentCategory.INFORMATIONAL)
    assert any(deeper in label for label in _labels(rows)), _labels(rows)


def test_the_approval_row_is_written_in_the_reply_language() -> None:
    builder = kb.ResponseKeyboardBuilder()
    rows = builder._build_action_rows("h2", "q", FR, kb.ContentCategory.INFORMATIONAL)
    assert _labels(rows) == ["✅ Valider", "🔀 Autre option", "❌ Annuler"]
