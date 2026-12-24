import importlib
import logging

import pytest

pytestmark = pytest.mark.integration


def test_resolve_telegram_token_prefers_navig_env(monkeypatch):
    mod = importlib.import_module("navig.messaging.secrets")

    # Vault is probed before env vars; stub both vault functions so the
    # env-var-preference branch is actually reached.
    monkeypatch.setattr(mod, "_resolve_telegram_token_from_vault", lambda: "")
    monkeypatch.setattr(mod, "_resolve_telegram_token_from_legacy_store", lambda: "")

    monkeypatch.setenv("NAVIG_TELEGRAM_BOT_TOKEN", "navig-token")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "legacy-token")

    assert mod.resolve_telegram_bot_token({}) == "navig-token"


def test_resolve_telegram_token_uses_vault_provider_scan(monkeypatch):
    mod = importlib.import_module("navig.messaging.secrets")

    monkeypatch.delenv("NAVIG_TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)

    class _Info:
        def __init__(self, credential_id, enabled=True):
            self.id = credential_id
            self.enabled = enabled

    class _Cred:
        def __init__(self, data):
            self.data = data

    class _Vault:
        # The real `Vault.get(provider, profile_id=None, caller=…)`. This fake used to
        # define `get_secret(provider, key, caller=…)` — a signature the real Vault has
        # never had (`get_secret` takes ONE argument, a label) — so it answered happily
        # for a call that could only ever raise in production. Returning None here keeps
        # this test exercising what it is named for: the provider-scan fallback.
        def get(self, provider, profile_id=None, caller=None):
            return None

        def list(self, provider=None):
            if provider == "telegram":
                return [_Info("abc123")]
            return []

        def get_by_id(self, credential_id, caller=None):
            if credential_id == "abc123":
                return _Cred({"token": "vault-token"})
            return None

    monkeypatch.setattr("navig.vault.get_vault", lambda: _Vault())
    # The first resolver reads the real session vault (`navig.vault.core.get_vault`);
    # stub it and the .env fallback so an earlier test's write to the worker's shared
    # config dir cannot answer before this fake provider scan runs.
    monkeypatch.setattr(mod, "_resolve_telegram_token_from_vault", lambda: "")
    monkeypatch.setattr(mod, "_resolve_telegram_token_from_env_file", lambda: "")

    assert mod.resolve_telegram_bot_token({}) == "vault-token"


def test_resolve_telegram_token_from_config_yaml_emits_deprecation_warning(monkeypatch, caplog):
    """Verify a deprecation warning is logged when bot_token is read from config."""
    mod = importlib.import_module("navig.messaging.secrets")

    monkeypatch.setattr(mod, "_resolve_telegram_token_from_vault", lambda: "")
    monkeypatch.setattr(mod, "_resolve_telegram_token_from_legacy_store", lambda: "")
    monkeypatch.setattr(mod, "_resolve_telegram_token_from_env_file", lambda: "")
    monkeypatch.delenv("NAVIG_TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)

    raw_config = {"telegram": {"bot_token": "plaintext-token"}}
    # Use root-level capture + direct handler attachment to bypass propagation quirks
    import logging as _std_logging

    _secrets_logger = _std_logging.getLogger("navig.messaging.secrets")
    _secrets_logger.addHandler(caplog.handler)
    _secrets_logger.setLevel(logging.WARNING)
    try:
        token = mod.resolve_telegram_bot_token(raw_config)
    finally:
        _secrets_logger.removeHandler(caplog.handler)

    assert token == "plaintext-token"
    assert any("deprecated" in rec.message.lower() for rec in caplog.records)
    assert any("vault" in rec.message.lower() for rec in caplog.records)


class _SecretVault:
    """A vault whose ``get_secret`` returns a real ``SecretStr``, like the shipped one.

    The resolvers used to call ``.strip()`` on that object, which raises
    ``AttributeError``; the surrounding handler swallowed it and the vault was never
    used. A mock returning a plain ``str`` cannot reproduce that, so these tests hand
    back the real type.
    """

    def __init__(self, items: dict[str, str]):
        self._items = items

    def get_secret(self, label: str):
        from navig.vault.secret_str import SecretStr

        if label not in self._items:
            raise KeyError(label)
        return SecretStr(self._items[label])


def test_vault_token_resolver_unwraps_a_real_secret_str(monkeypatch):
    mod = importlib.import_module("navig.messaging.secrets")
    vault = _SecretVault({"telegram_bot_token": "  123:vault-token  "})
    monkeypatch.setattr("navig.vault.core.get_vault", lambda *a, **k: vault)

    assert mod._resolve_telegram_token_from_vault() == "123:vault-token"


def test_vault_token_resolver_returns_empty_when_no_label_is_stored(monkeypatch):
    mod = importlib.import_module("navig.messaging.secrets")
    monkeypatch.setattr("navig.vault.core.get_vault", lambda *a, **k: _SecretVault({}))

    assert mod._resolve_telegram_token_from_vault() == ""


def test_vault_uid_resolver_unwraps_a_real_secret_str(monkeypatch):
    mod = importlib.import_module("navig.messaging.secrets")
    label = mod._TELEGRAM_UID_VAULT_LABELS[0]
    monkeypatch.setattr(
        "navig.vault.core.get_vault", lambda *a, **k: _SecretVault({label: " 4242 "})
    )

    assert mod._resolve_telegram_uid_from_vault() == "4242"


def test_vault_token_wins_over_environment(monkeypatch):
    """The documented order is vault first; that only holds once the vault read works."""
    mod = importlib.import_module("navig.messaging.secrets")
    vault = _SecretVault({"telegram/bot_token": "123:vault-token"})
    monkeypatch.setattr("navig.vault.core.get_vault", lambda *a, **k: vault)
    monkeypatch.setenv("NAVIG_TELEGRAM_BOT_TOKEN", "999:env-token")

    assert mod.resolve_telegram_bot_token({}) == "123:vault-token"
