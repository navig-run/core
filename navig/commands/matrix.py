"""Compat shim -- `navig matrix` now lives in ``navig_matrix.commands.matrix`` (navig-matrix).

Aliases itself to the implementation (not a re-export), so ``navig.commands.matrix.<name>``
patches and the registration map (``"matrix": ("navig.commands.matrix", "matrix_app")``)
reach the same module object the plugin's commands run — including the ``mx`` alias and the
tests that import ``matrix_app`` / ``room_app`` / ``admin_app`` from here.
"""
from __future__ import annotations

import sys as _sys

try:
    import navig_matrix.commands.matrix as _impl
except ImportError as exc:  # pragma: no cover - exercised only on a broken install
    from navig.plugins.require import command_import_error as _command_import_error

    raise _command_import_error(
        exc, plugin="navig-matrix", module="navig_matrix.commands.matrix", capability="`navig matrix`"
    )

_sys.modules[__name__] = _impl
