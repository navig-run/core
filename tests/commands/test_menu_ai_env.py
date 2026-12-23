"""`navig menu` hands the engine a provider key that onboarding stored in the vault.

Onboarding's AI-provider step writes `<provider>/api_key` into the vault, which
auth-profiles never sees — so a lookup through `AuthProfileManager` alone left the menu's
AI features without a key on the normal setup path.
"""

from __future__ import annotations

import pytest

from navig.commands import menu


@pytest.fixture(autouse=True)
def _no_env_keys(monkeypatch):
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "NAVIG_MENU_AI_KEY", "NAVIG_MENU_AI_PROVIDER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        "navig.providers.auth.AuthProfileManager.__init__", lambda self, *a, **k: None
    )
    monkeypatch.setattr(
        "navig.providers.auth.AuthProfileManager.get_api_key", lambda self, provider: None
    )


def test_vault_stored_onboarding_key_reaches_the_engine(monkeypatch):
    vault = {"anthropic/api_key": "sk-ant-vaulted"}
    monkeypatch.setattr("navig.connectors.secrets.vault_secret", lambda label: vault.get(label, ""))

    env = menu._ai_env()

    assert env is not None
    assert env["NAVIG_MENU_AI_PROVIDER"] == "anthropic"
    assert env["NAVIG_MENU_AI_KEY"] == "sk-ant-vaulted"


def test_no_key_anywhere_gives_no_env(monkeypatch):
    monkeypatch.setattr("navig.connectors.secrets.vault_secret", lambda label: "")
    assert menu._ai_env() is None
