"""Two-step interactive login for the Telegram user account (Telethon).

  request_code(phone)            → Telegram sends a login code to the user's app
  confirm_code(code[, password]) → completes login; persists the StringSession to vault
  submit_password(password)      → finishes a pending 2FA (when confirm returned need_2fa)
  logout()                       → forgets the session

The partial (pre-auth) session + phone_code_hash are held transiently in the
vault between request and confirm so the flow survives across separate CLI/HTTP
calls. Secrets are never printed.

Every step takes an optional ``session_file``: the login then belongs to a SECOND
identity, written as a Telethon SQLite session at that path, and the vault's main
account is never read or replaced. Its in-progress state has its own vault label,
so a second login cannot clobber a main-account login that is half done.
"""

from __future__ import annotations

import json
import logging
import os

from . import config
from .user_client import TelegramNotConfigured, build_client, require_telethon

logger = logging.getLogger(__name__)

_LOGIN_STATE = "telegram_user_login_state"  # vault label for the transient partial session


def normalize_session_file(session_file: str) -> str:
    """Absolute path with Telethon's ``.session`` suffix (Telethon appends it when missing)."""
    path = os.path.abspath(os.path.expanduser(str(session_file).strip()))
    return path if path.endswith(".session") else f"{path}.session"


def _state_label(session_file: str | None) -> str:
    return f"{_LOGIN_STATE}:{session_file}" if session_file else _LOGIN_STATE


def _persist_session(client, session_file: str | None) -> None:
    """The authorized session → the vault main slot, or → its own SQLite file."""
    if not session_file:
        config.set_session_string(client.session.save())
        return
    from telethon.sessions import SQLiteSession

    src = client.session
    os.makedirs(os.path.dirname(session_file), exist_ok=True)
    dst = SQLiteSession(session_file)
    try:
        dst.set_dc(src.dc_id, src.server_address, src.port)
        dst.auth_key = src.auth_key
        dst.save()
    finally:
        dst.close()


async def request_code(phone: str, *, session_file: str | None = None) -> str:
    """Step 1 — send a login code. Returns 'code_sent' or 'already_authorized'."""
    require_telethon()
    if session_file:
        session_file = normalize_session_file(session_file)
        if os.path.exists(session_file):
            # Never overwrite an identity: the file may already belong to another account.
            raise TelegramNotConfigured(
                f"Session file already exists: {session_file}. Pick a new path, "
                "or delete it yourself if that identity is meant to be replaced."
            )
    client = build_client(session_str="")  # fresh, empty session
    await client.connect()
    try:
        if await client.is_user_authorized():
            return "already_authorized"
        sent = await client.send_code_request(phone)
        state = {"phone": phone, "hash": sent.phone_code_hash, "session": client.session.save()}
        config._vault_put(_state_label(session_file), json.dumps(state))
        return "code_sent"
    finally:
        await client.disconnect()


async def confirm_code(
    code: str, password: str | None = None, *, session_file: str | None = None
) -> dict:
    """Step 2 — complete login with the code (+ 2FA password if required).

    Returns ``{"status": "logged_in", "username", "id"}`` or ``{"status": "need_2fa"}``.
    """
    require_telethon()
    from telethon.errors import SessionPasswordNeededError

    session_file = normalize_session_file(session_file) if session_file else None
    label = _state_label(session_file)
    raw = config._vault_get(label)
    if not raw:
        raise TelegramNotConfigured("No login in progress — run `navig telegram login <phone>` first.")
    state = json.loads(raw)
    client = build_client(session_str=state["session"])
    await client.connect()
    try:
        try:
            await client.sign_in(state["phone"], code, phone_code_hash=state["hash"])
        except SessionPasswordNeededError:
            # An explicit password, else the main account's stored 2FA. A second
            # identity never borrows the main account's password.
            pw = password or (None if session_file else config.get_2fa_password())
            if not pw:
                state["session"] = client.session.save()  # carry the awaiting-2fa state forward
                config._vault_put(label, json.dumps(state))
                return {"status": "need_2fa"}
            await client.sign_in(password=pw)
        me = await client.get_me()
        _persist_session(client, session_file)
        config._vault_del(label)
        return {"status": "logged_in", "username": me.username or me.first_name, "id": me.id}
    finally:
        await client.disconnect()


async def submit_password(password: str, *, session_file: str | None = None) -> dict:
    """Finish a pending 2FA (after confirm_code returned need_2fa)."""
    require_telethon()
    session_file = normalize_session_file(session_file) if session_file else None
    label = _state_label(session_file)
    raw = config._vault_get(label)
    if not raw:
        raise TelegramNotConfigured("No login in progress.")
    state = json.loads(raw)
    client = build_client(session_str=state["session"])
    await client.connect()
    try:
        if not await client.is_user_authorized():
            await client.sign_in(password=password)
        me = await client.get_me()
        _persist_session(client, session_file)
        config._vault_del(label)
        return {"status": "logged_in", "username": me.username or me.first_name, "id": me.id}
    finally:
        await client.disconnect()


def logout() -> None:
    """Forget the stored session + any in-progress login."""
    config.clear_session()
    config._vault_del(_LOGIN_STATE)
