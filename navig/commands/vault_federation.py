"""Compat shim -- `navig vault federation` now lives in ``navig_vault_cli``.

The vault CLI (vault + keys + svg + federation) lives in the navig-vault package; core
keeps the dotted path so the registration map, the ``cred`` / ``cred-profile`` / ``secret``
aliases and every in-tree import keep reaching the same module object.
"""
from __future__ import annotations

import sys as _sys

try:
    import navig_vault.commands.vault_federation as _impl
except ImportError as exc:  # pragma: no cover - exercised only on a broken install
    from navig.plugins.require import command_import_error as _command_import_error

    raise _command_import_error(
        exc, plugin="navig-vault-cli", module="navig_vault.commands.vault_federation", capability="`navig vault`"
    )

_sys.modules[__name__] = _impl
