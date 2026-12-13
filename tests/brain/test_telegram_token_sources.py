"""A Telegram token held only in the vault or in ``.env`` still counts as configured.

``navig brain telegram`` and the capability probe read ``telegram.bot_token`` from the
config and ``TELEGRAM_BOT_TOKEN`` from the environment, while the channel itself resolves
the token through ``navig.messaging.secrets`` (vault, ``.env``, config). A token stored
with ``navig vault set telegram/token`` therefore ran the bot while the status view said
no token was configured.
"""

from __future__ import annotations

import pytest

from navig.brain import capabilities

_FAKE = "123456:not-a-real-token-for-tests"


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("NAVIG_TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setattr(capabilities, "_config", lambda: {})
    return tmp_path


def test_no_token_anywhere_is_reported_as_missing(isolated, monkeypatch) -> None:
    monkeypatch.setattr(capabilities, "resolved_telegram_token", lambda: "")
    report = capabilities.LocalCapabilityProbe(config_dir=isolated).telegram()
    assert report.verified is False
    assert report.evidence == {"token_configured": False}


def test_a_token_only_the_resolver_finds_is_not_reported_as_missing(isolated, monkeypatch) -> None:
    monkeypatch.setattr(capabilities, "resolved_telegram_token", lambda: _FAKE)
    report = capabilities.LocalCapabilityProbe(config_dir=isolated).telegram()
    assert report.evidence.get("token_configured") is True


def test_the_helper_reads_the_env_file(isolated) -> None:
    (isolated / ".env").write_text(f"TELEGRAM_BOT_TOKEN={_FAKE}\n", encoding="utf-8")
    assert capabilities.resolved_telegram_token() == _FAKE


def test_a_broken_resolver_reads_as_no_token(isolated, monkeypatch) -> None:
    import navig.messaging.secrets as secrets

    def boom() -> str:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(secrets, "resolve_telegram_bot_token", boom)
    assert capabilities.resolved_telegram_token() == ""
