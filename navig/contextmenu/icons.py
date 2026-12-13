"""The submenu's own icon: the NAVIG mark on the *left*, not a character in the label.

A shell verb's icon is a file path or an indexed resource. The emoji version put the
octopus inside the text ("🐙 NAVIG Tools"), which reads as a label decoration rather than
an icon; this ships a real multi-size `.ico` and registers that instead, so the label is
plain text and the menu has one icon column like every other entry.

The asset is package data (`navig/contextmenu/assets/octopus.ico`), so the wheel carries
it; it is copied into NAVIG's data directory on apply, next to the helper scripts, and the
registered path points there — never into the repository or an install location.
"""

from __future__ import annotations

from pathlib import Path

from navig.contextmenu.store import data_dir

ASSET = "navig.ico"


def bundled_asset() -> Path:
    """The icon inside the package (works in a checkout and from a wheel)."""
    return Path(__file__).with_name("assets") / ASSET


def icon_path(root: Path | None = None) -> Path:
    """Where the registered command points: NAVIG's own data directory."""
    return (Path(root) if root is not None else data_dir()) / "icons" / ASSET


def ensure_icon(root: Path | None = None) -> Path:
    """Copy the asset into the data dir (idempotent), and return the path to register.

    Best-effort by design: a menu whose icon file is missing still works, so a failure
    here must never take an apply down with it. The caller ignores the return value when
    it only cares about the side effect.
    """
    source = bundled_asset()
    target = icon_path(root)
    if not source.is_file():
        return target
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file() or target.read_bytes() != source.read_bytes():
            target.write_bytes(source.read_bytes())
    except OSError:
        return target
    return target
