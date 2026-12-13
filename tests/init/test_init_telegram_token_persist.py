"""`navig init` must not claim a Telegram token was saved when no store took it."""

from __future__ import annotations

import pytest

from navig.commands import init as init_mod

pytestmark = pytest.mark.integration


def _fail(*_args, **_kwargs):
    raise OSError("store unavailable")


@pytest.fixture
def _restored_token_env(monkeypatch):
    # The function exports the token into os.environ; registering the keys with
    # monkeypatch first makes it restore them afterwards.
    monkeypatch.setenv("NAVIG_TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")


def _break_every_store(monkeypatch, navig_dir) -> None:
    monkeypatch.setattr("navig.vault.core.get_vault", _fail)
    monkeypatch.setattr("navig.config.get_config_manager", _fail)
    # A directory where the .env file belongs makes that store fail on its own, while
    # the marker file stays writable. That is the case that used to report success.
    (navig_dir / ".env").mkdir()


def test_persist_reports_failure_when_every_store_fails(
    monkeypatch, tmp_path, _restored_token_env
):
    _break_every_store(monkeypatch, tmp_path)

    assert init_mod._persist_telegram_bootstrap_token("123:token", navig_dir=tmp_path) is False
    # The marker means "a token is stored"; with nothing stored it must not exist.
    assert not (tmp_path / ".telegram_configured").exists()


def test_persist_reports_success_and_marks_when_a_store_takes_the_token(
    monkeypatch, tmp_path, _restored_token_env
):
    monkeypatch.setattr("navig.vault.core.get_vault", _fail)
    monkeypatch.setattr("navig.config.get_config_manager", _fail)

    assert init_mod._persist_telegram_bootstrap_token("123:token", navig_dir=tmp_path) is True
    assert "NAVIG_TELEGRAM_BOT_TOKEN=123:token" in (tmp_path / ".env").read_text(encoding="utf-8")
    assert (tmp_path / ".telegram_configured").exists()


def test_handoff_warns_instead_of_claiming_saved(monkeypatch, _restored_token_env):
    messages: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "navig.messaging.secrets.resolve_telegram_bot_token", lambda _cfg=None: ""
    )
    monkeypatch.setattr(init_mod.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("typer.prompt", lambda *a, **k: "123:token")
    monkeypatch.setattr(init_mod, "_persist_telegram_bootstrap_token", lambda *a, **k: False)
    monkeypatch.setattr(init_mod, "_auto_start_chat_runtime", lambda: False)
    monkeypatch.setattr(init_mod, "write_chat_onboarding_handoff_state", lambda **k: None)
    monkeypatch.setattr(
        init_mod, "mark_chat_onboarding_step_completed", lambda *a, **k: True
    )
    monkeypatch.setattr(init_mod.ch, "success", lambda m, *a, **k: messages.append(("success", m)))
    monkeypatch.setattr(init_mod.ch, "warning", lambda m, *a, **k: messages.append(("warning", m)))

    init_mod.run_chat_first_handoff(profile="quickstart", dry_run=False, quiet=False)

    assert ("success", "Telegram token saved") not in messages
    assert any(kind == "warning" and "could not be saved" in msg for kind, msg in messages)
