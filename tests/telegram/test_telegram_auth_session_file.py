"""A second identity logs in to its own session file, never to the main vault slot."""

from __future__ import annotations

import asyncio
import json

import pytest

telethon = pytest.importorskip("telethon")

from navig.telegram import auth, config  # noqa: E402


class _Sent:
    phone_code_hash = "hash-1"


class _Me:
    username = "second"
    first_name = "Second"
    id = 42


class _FakeClient:
    def __init__(self, session_str: str = "") -> None:
        from telethon.crypto import AuthKey
        from telethon.sessions import StringSession

        self.session = StringSession(session_str or None)
        if not session_str:
            self.session.set_dc(2, "149.154.167.51", 443)
            self.session.auth_key = AuthKey(b"\x01" * 256)

    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def is_user_authorized(self) -> bool:
        return False

    async def send_code_request(self, phone: str) -> _Sent:
        return _Sent()

    async def sign_in(self, phone=None, code=None, phone_code_hash=None, password=None):
        assert phone_code_hash in (None, "hash-1")

    async def get_me(self) -> _Me:
        return _Me()


@pytest.fixture()
def vault(monkeypatch):
    store: dict[str, str] = {"telegram_user_session": "MAIN-ACCOUNT"}
    monkeypatch.setattr(config, "_vault_get", lambda k: store.get(k))
    monkeypatch.setattr(config, "_vault_put", lambda k, v: store.__setitem__(k, v))
    monkeypatch.setattr(config, "_vault_del", lambda k: store.pop(k, None))
    monkeypatch.setattr(config, "set_session_string",
                        lambda s: store.__setitem__("telegram_user_session", s))
    monkeypatch.setattr(config, "get_2fa_password", lambda: "MAIN-2FA")
    monkeypatch.setattr(auth, "require_telethon", lambda: None)
    monkeypatch.setattr(auth, "build_client", lambda session_str="": _FakeClient(session_str))
    return store


def test_file_login_writes_the_file_and_leaves_the_main_slot(vault, tmp_path):
    target = tmp_path / "ids" / "second"
    assert asyncio.run(auth.request_code("+33600000000", session_file=str(target))) == "code_sent"
    label = f"{auth._LOGIN_STATE}:{auth.normalize_session_file(str(target))}"
    assert json.loads(vault[label])["hash"] == "hash-1"
    assert auth._LOGIN_STATE not in vault  # the main account's login slot is untouched

    res = asyncio.run(auth.confirm_code("12345", session_file=str(target)))

    assert res == {"status": "logged_in", "username": "second", "id": 42}
    assert vault["telegram_user_session"] == "MAIN-ACCOUNT"
    assert label not in vault
    written = tmp_path / "ids" / "second.session"
    assert written.exists()
    from telethon.sessions import SQLiteSession

    sess = SQLiteSession(str(written))
    try:
        assert sess.dc_id == 2 and sess.auth_key is not None
    finally:
        sess.close()


def test_existing_session_file_is_never_overwritten(vault, tmp_path):
    existing = tmp_path / "taken.session"
    existing.write_bytes(b"someone else")
    with pytest.raises(auth.TelegramNotConfigured, match="already exists"):
        asyncio.run(auth.request_code("+33600000000", session_file=str(existing)))
    assert existing.read_bytes() == b"someone else"


def test_second_identity_never_borrows_the_main_2fa(vault, tmp_path, monkeypatch):
    from telethon.errors import SessionPasswordNeededError

    async def needs_password(self, phone=None, code=None, phone_code_hash=None, password=None):
        if password is None:
            raise SessionPasswordNeededError(request=None)

    monkeypatch.setattr(_FakeClient, "sign_in", needs_password)
    target = str(tmp_path / "second")
    asyncio.run(auth.request_code("+33600000000", session_file=target))
    assert asyncio.run(auth.confirm_code("12345", session_file=target)) == {"status": "need_2fa"}


def test_main_login_still_goes_to_the_vault(vault):
    asyncio.run(auth.request_code("+33600000000"))
    asyncio.run(auth.confirm_code("12345"))
    assert vault["telegram_user_session"] != "MAIN-ACCOUNT"
