"""A GitHub Models key stored as `{"api_key": …}` must be read.

The Telegram provider-key flow and the deck vault route store every provider —
`github_models` included — as `{"api_key": key}`, while both GitHub Models token readers
looked only at a `token` field. The vault lookup succeeded and the key was still
treated as absent.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest


class _FakeVault:
    def __init__(self, data: dict) -> None:
        self._data = data

    def get(self, provider, profile_id=None, caller="unknown"):  # mirrors Vault.get
        return SimpleNamespace(data=self._data) if provider == "github_models" else None


@pytest.fixture()
def vault_with(monkeypatch):
    import navig.vault as vault_mod

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def _install(data: dict) -> None:
        monkeypatch.setattr(vault_mod, "get_vault", lambda *a, **k: _FakeVault(data))

    return _install


@pytest.mark.parametrize("field", ["api_key", "token", "value"])
def test_ai_client_reads_every_primary_field(vault_with, field):
    from navig.agent.ai_client import AIClient

    vault_with({field: "ghp_example"})
    assert AIClient._get_github_models_token(object.__new__(AIClient)) == "ghp_example"


@pytest.mark.parametrize("field", ["api_key", "token", "value"])
def test_provider_resolve_token_reads_every_primary_field(vault_with, field):
    from navig.agent.llm_providers import GitHubModelsProvider

    vault_with({field: "ghp_example"})
    assert GitHubModelsProvider._resolve_token() == "ghp_example"
