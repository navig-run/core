"""Which Telegram account a reader watches, and where its catalog lives.

Two kinds of account reach the same Telethon engine:

* **the vault account** — the owner's own session, a ``StringSession`` encrypted in
  the vault (``navig telegram login``). It is the default, and it keeps the existing
  ``telegram_catalog.db`` so nothing already recorded has to move.
* **a registered file session** — a *different* Telegram account whose
  ``<name>.session`` file was registered by the distribution subsystem in
  ``<data>/distribution/telegram.json``. The campaign account lives there.

A catalog is per-account data: chat ids and message ids are peer-local, so two
accounts sharing one database would rewrite each other's rows (and one account's
"deleted" would mark the other's live message). Every named account therefore gets
its own file, named after the account.

Read-only on Telegram's side: this module only decides *who* to connect as and
*where* to write. It never edits the distribution registry.
"""

from __future__ import annotations

import json
import logging
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config
from .user_client import TelegramNotConfigured, require_telethon

logger = logging.getLogger(__name__)

#: The vault-backed account. Its DB keeps the historical file name.
DEFAULT_ACCOUNT = "default"

DEFAULT_DB_NAME = "telegram_catalog.db"
ACCOUNT_DB_PREFIX = "telegram_catalog-"

#: The distribution subsystem's registry. Honouring its env override means
#: ``--account`` reads exactly the file the campaign tooling writes.
REGISTRY_ENV = "NAVIG_DISTRIBUTION_TELEGRAM_CONFIG"


class AccountNotFound(RuntimeError):
    """``--account`` named a row the registry does not contain."""


@dataclass(frozen=True)
class Account:
    """One Telegram account and the catalog file that belongs to it."""

    name: str
    db_path: Path
    session_path: Path | None = None
    api_id: int | None = None
    api_hash: str | None = None
    source: str = "vault"

    @property
    def is_vault(self) -> bool:
        return self.session_path is None

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source": self.source,
            "session_path": str(self.session_path) if self.session_path else None,
            "db_path": str(self.db_path),
            "api_id": self.api_id,
        }


# ── Paths ────────────────────────────────────────────────────────────────────


def registry_path() -> Path:
    """Explicit env → ``<data dir>/distribution/telegram.json``."""
    override = os.environ.get(REGISTRY_ENV)
    if override:
        return Path(override).expanduser()
    from navig.platform import paths

    return paths.data_dir() / "distribution" / "telegram.json"


def _data_dir() -> Path:
    from navig.platform import paths

    return paths.data_dir()


def slug(name: str) -> str:
    """A filesystem-safe spelling of an account name (``@in.decline`` → ``in-decline``)."""
    out = re.sub(r"[^a-z0-9]+", "-", str(name).strip().lower()).strip("-")
    return out or "account"


def catalog_db_path(name: str = DEFAULT_ACCOUNT) -> Path:
    """The catalog file for one account. The default keeps the legacy name."""
    if not name or slug(str(name)) == DEFAULT_ACCOUNT:
        return _data_dir() / DEFAULT_DB_NAME
    return _data_dir() / f"{ACCOUNT_DB_PREFIX}{slug(name)}.db"


def registered_accounts() -> list[dict[str, Any]]:
    """Rows from the distribution registry — ``[]`` when it is absent or unreadable.

    A missing registry is a state, not a failure: an install without the
    distribution plugin simply has no named accounts.
    """
    path = registry_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        logger.warning("telegram account registry unreadable at %s: %s", path, exc)
        return []
    rows = raw.get("accounts") if isinstance(raw, dict) else raw
    return [r for r in (rows or []) if isinstance(r, dict) and r.get("name")]


def _find(name: str) -> dict[str, Any]:
    rows = registered_accounts()
    wanted = str(name).strip().lstrip("@").lower()
    for row in rows:
        if str(row.get("name", "")).strip().lstrip("@").lower() == wanted:
            return row
    known = ", ".join(sorted(str(r["name"]) for r in rows)) or "none"
    raise AccountNotFound(
        f"no Telegram account named {name!r} in {registry_path()} (known: {known}). "
        "Register one with `navig distribution telegram accounts --add ...`."
    )


# ── Resolution ───────────────────────────────────────────────────────────────


def _api_creds(row: dict[str, Any]) -> tuple[int | None, str | None]:
    api_id = row.get("api_id")
    try:
        api_id = int(api_id) if api_id not in (None, "") else None
    except (TypeError, ValueError):
        api_id = None
    api_hash = str(row.get("api_hash") or "").strip() or None
    return api_id, api_hash


def resolve(
    name: str | None = None,
    *,
    session: str | Path | None = None,
    db: str | Path | None = None,
) -> Account:
    """Pick the account to read.

    *session* wins over *name*: an explicit session file is a different account and
    cannot be confused with a registry row. *db* overrides the derived catalog file.
    """
    if session is not None:
        path = Path(str(session)).expanduser()
        if not path.exists():
            raise TelegramNotConfigured(
                f"Telegram session file not found: {path}. Point at an existing "
                "`<name>.session` (the campaign keeps them in ~/campaign/sessions/)."
            )
        return Account(
            name=path.stem,
            db_path=Path(str(db)).expanduser() if db else catalog_db_path(path.stem),
            session_path=path,
            source="session",
        )

    if name is None or str(name).strip().lower() == DEFAULT_ACCOUNT:
        return Account(
            name=DEFAULT_ACCOUNT,
            db_path=Path(str(db)).expanduser() if db else catalog_db_path(DEFAULT_ACCOUNT),
            source="vault",
        )

    row = _find(name)
    session_path = None
    if row.get("session_path"):
        session_path = Path(str(row["session_path"])).expanduser()
        if not session_path.exists():
            raise TelegramNotConfigured(
                f"Telegram account {row.get('name')!r} is registered with session file "
                f"{session_path}, which does not exist. Re-run `~/campaign/tg-login.py` "
                "or fix the row in the distribution registry."
            )
    api_id, api_hash = _api_creds(row)
    return Account(
        name=str(row.get("name")),
        db_path=Path(str(db)).expanduser() if db else catalog_db_path(str(row.get("name"))),
        session_path=session_path,
        api_id=api_id,
        api_hash=api_hash,
        source="registry" if session_path else "vault",
    )


# ── Connection ───────────────────────────────────────────────────────────────


def api_credentials(account: Account) -> tuple[int, str]:
    """api_id/api_hash for this account: the registry row → env → vault.

    api_id/api_hash identify the *application*, not the account, so the vault is a
    valid fallback even for a file session — but an explicit value always wins.
    """
    if account.api_id and account.api_hash:
        return int(account.api_id), str(account.api_hash)
    env_id = os.environ.get("NAVIG_TG_API_ID")
    env_hash = os.environ.get("NAVIG_TG_API_HASH")
    if env_id and env_hash:
        try:
            return int(env_id), env_hash
        except ValueError:  # a non-numeric env id is not a credential
            logger.warning("NAVIG_TG_API_ID is not numeric; falling back to the vault")
    vault_id = config.get_api_id()
    vault_hash = config.get_api_hash()
    if vault_id and vault_hash:
        return int(vault_id), str(vault_hash)
    raise TelegramNotConfigured(
        "no api_id/api_hash for this account. Set them on the account row, in "
        "NAVIG_TG_API_ID / NAVIG_TG_API_HASH, or in the vault (`navig telegram setup`)."
    )


def build_client(account: Account):
    """Construct (but do not connect) the Telethon client for *account*."""
    require_telethon()
    from telethon import TelegramClient

    api_id, api_hash = api_credentials(account)
    if account.session_path is not None:
        return TelegramClient(str(account.session_path), api_id, api_hash)
    from telethon.sessions import StringSession

    session = config.get_session_string()
    if not session:
        raise TelegramNotConfigured(
            "Telegram user account is not logged in. Run `navig telegram login <phone>`."
        )
    return TelegramClient(StringSession(session), api_id, api_hash)


@asynccontextmanager
async def open_account(account: Account):
    """Async context manager → a connected, authorized client for *account*."""
    client = build_client(account)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise TelegramNotConfigured(
                f"the Telegram session for account {account.name!r} is not logged in. "
                "Run `navig telegram login <phone>` for the vault account, or re-run "
                "`~/campaign/tg-login.py` for a campaign account."
            )
        yield client
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001 — a failed close must not mask the result
            logger.debug("telegram account disconnect failed", exc_info=True)


async def whoami(client) -> dict[str, Any]:
    """``{id, username, name, phone}`` for the connected account."""
    me = await client.get_me()
    return {
        "id": getattr(me, "id", None),
        "username": getattr(me, "username", None),
        "name": getattr(me, "first_name", None),
        "phone": getattr(me, "phone", None),
    }


def catalog(account: Account):
    """The ``TelegramCatalogStore`` this account owns."""
    from navig.store.telegram_catalog import TelegramCatalogStore

    return TelegramCatalogStore(db_path=account.db_path)
