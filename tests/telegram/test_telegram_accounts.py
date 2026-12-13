"""Which Telegram account a reader watches, and which catalog each one owns.

Chat ids and message ids are per-account: two accounts share no numbering, so a
shared catalog would silently mix two conversations' history. A named account
therefore gets its own database file, while the vault account keeps the legacy
name the deck and the business catcher already write to.
"""

from __future__ import annotations

import json

import pytest

from navig.telegram import accounts


class _MissingSession:
    """Marker for the session path the tests never create."""


@pytest.fixture
def env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("NAVIG_DATA_DIR", str(data))
    return data


def _registry(data, rows):
    path = data / "distribution" / "telegram.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"accounts": rows}), encoding="utf-8")
    return path


def test_slug_is_filesystem_safe():
    assert accounts.slug("@in.decline") == "in-decline"
    assert accounts.slug("  ") == "account"


def test_the_default_account_keeps_the_legacy_file(env):
    assert accounts.catalog_db_path("default") == env / "telegram_catalog.db"
    assert accounts.catalog_db_path(None) == env / "telegram_catalog.db"


def test_a_named_account_gets_its_own_catalog(env):
    assert accounts.catalog_db_path("indecline") == env / "telegram_catalog-indecline.db"
    assert accounts.catalog_db_path("@in.decline") == env / "telegram_catalog-in-decline.db"


def test_an_absent_registry_is_an_empty_list(env):
    assert accounts.registered_accounts() == []


def test_an_unreadable_registry_is_an_empty_list(env):
    path = env / "distribution" / "telegram.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert accounts.registered_accounts() == []


def test_registry_rows_are_read_by_name(env):
    session = env / "indecline.session"
    session.write_bytes(b"")
    _registry(env, [{"name": "indecline", "session_path": str(session), "api_id": 42,
                     "api_hash": "abc", "enabled": True}])
    rows = accounts.registered_accounts()
    assert [r["name"] for r in rows] == ["indecline"]


def test_default_resolves_to_the_vault(env):
    acct = accounts.resolve()
    assert acct.name == "default"
    assert acct.source == "vault"
    assert acct.session_path is None
    assert acct.db_path == env / "telegram_catalog.db"
    assert acct.is_vault is True


def test_a_named_account_resolves_through_the_registry(env):
    session = env / "indecline.session"
    session.write_bytes(b"")
    _registry(env, [{"name": "@indecline", "session_path": str(session), "api_id": 42,
                     "api_hash": "abc"}])
    acct = accounts.resolve("indecline")
    assert acct.name == "@indecline"
    assert acct.source == "registry"
    assert acct.session_path == session
    assert acct.is_vault is False
    assert acct.db_path == env / "telegram_catalog-indecline.db"
    assert acct.name == "@indecline"


def test_an_unknown_account_names_the_known_ones(env):
    _registry(env, [{"name": "indecline", "session_path": "/tmp/x.session"}])
    with pytest.raises(accounts.AccountNotFound) as exc:
        accounts.resolve("nobody")
    assert "indecline" in str(exc.value)


def test_a_registered_session_that_vanished_is_refused(env):
    _registry(env, [{"name": "indecline", "session_path": str(env / "gone.session")}])
    with pytest.raises(accounts.TelegramNotConfigured):
        accounts.resolve("indecline")


def test_an_explicit_session_wins_over_the_name(env):
    session = env / "someone.session"
    session.write_bytes(b"")
    acct = accounts.resolve("indecline", session=session)
    assert acct.name == "someone"
    assert acct.source == "session"
    assert acct.db_path == env / "telegram_catalog-someone.db"


def test_an_explicit_session_must_exist(env):
    with pytest.raises(accounts.TelegramNotConfigured):
        accounts.resolve(session=env / "nope.session")


def test_credentials_prefer_the_registry_row(env, monkeypatch):
    monkeypatch.setenv("NAVIG_TG_API_ID", "999")
    monkeypatch.setenv("NAVIG_TG_API_HASH", "envhash")
    acct = accounts.Account(name="x", db_path=env / "x.db", api_id=42, api_hash="rowhash")
    assert accounts.api_credentials(acct) == (42, "rowhash")


def test_credentials_fall_back_to_the_environment(env, monkeypatch):
    monkeypatch.setenv("NAVIG_TG_API_ID", "999")
    monkeypatch.setenv("NAVIG_TG_API_HASH", "envhash")
    acct = accounts.Account(name="x", db_path=env / "x.db")
    assert accounts.api_credentials(acct) == (999, "envhash")


def test_a_catalog_is_opened_at_the_accounts_own_path(env):
    acct = accounts.Account(name="indecline", db_path=env / "indecline.db")
    store = accounts.catalog(acct)
    assert store.db_path == env / "indecline.db"
    store.upsert_room(7, type="user", title="Ada")
    assert store.get_room(7)["title"] == "Ada"
