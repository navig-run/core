"""The daily tip reads in the operator's language, and its card still splits it.

The tip came from an English feature registry ("💡 **Server Monitoring**: Real-time
health dashboard… Try: `navig host monitor show`") whatever ``user.language`` said;
the card's own "Try" line was localized, but the tip above it was not.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig.agent.proactive import capability_promo as cp
from navig.core import i18n
from navig.telegram import notice_cards

pytestmark = pytest.mark.unit

LOCALES = Path(i18n.__file__).resolve().parent.parent / "locales"


def _feature(key: str) -> cp.FeatureInfo:
    return next(f for f in cp.FEATURE_REGISTRY if f.key == key)


def _message(lang: str, monkeypatch) -> str:
    monkeypatch.setattr(i18n, "current_language", lambda: lang)
    promoter = cp.CapabilityPromoter.__new__(cp.CapabilityPromoter)
    return promoter._build_promotion_message(_feature("host_monitor"))


def test_a_russian_operator_reads_a_russian_tip(monkeypatch) -> None:
    msg = _message("ru", monkeypatch)
    assert "Мониторинг серверов" in msg and "Попробуй:" in msg
    assert "Server Monitoring" not in msg and "Try:" not in msg


def test_the_english_tip_is_unchanged(monkeypatch) -> None:
    msg = _message("en", monkeypatch)
    assert msg.startswith("💡 **Server Monitoring**: Real-time health dashboard")
    assert msg.endswith("Try: `navig host monitor show`")


@pytest.mark.parametrize("lang", ["en", "ru", "fr"])
def test_the_card_pulls_the_example_out_in_every_language(lang: str, monkeypatch) -> None:
    body, command = notice_cards._split_try(_message(lang, monkeypatch))
    assert command == "navig host monitor show"
    assert "navig host monitor show" not in body


def test_every_feature_has_its_translations() -> None:
    """A feature added to the registry without locale entries would silently
    read in English again."""
    for lang in ("en", "ru", "fr"):
        catalog = json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))
        for feature in cp.FEATURE_REGISTRY:
            for part in ("name", "description"):
                assert f"promo.{feature.key}.{part}" in catalog, (lang, feature.key, part)
