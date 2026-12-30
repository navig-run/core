"""Cross-platform "open a path or URL in the OS default handler".

Centralizes the Windows/macOS/Linux branch so callers don't hand-roll (and
half-guard) it. ``os.startfile`` is Windows-only and throws elsewhere; ``open``
is macOS-only (it is not a file-opener on Linux); ``xdg-open`` is the Linux one.
"""
from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def editor_argv(editor: str) -> list[str]:
    """Split an editor setting (``EDITOR="code -w"``) into the command to run.

    A value that already names one program (``C:\\Program Files\\Vim\\vim.exe``) is
    kept whole. On Windows a ``.cmd``/``.bat`` launcher such as VS Code's ``code`` is
    resolved to its full path, because starting it by bare name fails there. An empty
    value gives an empty list.
    """
    value = editor.strip()
    if not value:
        return []
    windows = sys.platform == "win32"
    if shutil.which(value):
        argv = [value]
    else:
        try:
            # posix=False keeps the backslashes of a Windows path; it also keeps the
            # quotes, which must not reach the program.
            argv = shlex.split(value, posix=not windows)
        except ValueError:  # unbalanced quote: let the caller report "not found"
            argv = [value]
        if windows:
            argv = [
                a[1:-1] if len(a) >= 2 and a[0] == a[-1] and a[0] in "\"'" else a for a in argv
            ]
    if windows and argv:
        found = shutil.which(argv[0])
        if found and found.lower().endswith((".cmd", ".bat")):
            argv[0] = found
    return argv


def open_path(target: str | Path) -> bool:
    """Open *target* (a file, folder, or URL) in the OS default handler.

    Windows → ``os.startfile``; macOS → ``open``; Linux/other → ``xdg-open``.
    Best-effort UX: never raises. Returns ``True`` if the open was dispatched,
    ``False`` on failure (missing opener, bad path, unsupported environment).
    """
    target_str = str(target)
    try:
        if sys.platform == "win32":
            os.startfile(target_str)  # type: ignore[attr-defined]  # Windows-only, guarded
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target_str])
        else:
            subprocess.Popen(["xdg-open", target_str])
        return True
    except Exception:  # noqa: BLE001 — opening is best-effort; never crash the caller
        logger.debug("open_path: could not open %s", target_str, exc_info=True)
        return False
