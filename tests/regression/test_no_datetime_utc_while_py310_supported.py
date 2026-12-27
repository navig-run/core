"""`datetime.UTC` is Python 3.11+, but core declares `requires-python = ">=3.10"`.

Importing it made `navig.pim.clock`, `navig.store.board` and the check-in / standing-goal
modules raise ImportError on 3.10, so every `/todo` path failed there. Core spells it
`timezone.utc` while 3.10 stays supported.
"""

from __future__ import annotations

import re
from pathlib import Path

CORE = Path(__file__).resolve().parents[2]
_UTC_IMPORT = re.compile(r"^\s*from\s+datetime\s+import\s+[^\n#]*\bUTC\b", re.MULTILINE)
_UTC_ATTR = re.compile(r"\bdatetime\.UTC\b")


def _supports_py310(package: Path = CORE) -> bool:
    text = (package / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'requires-python\s*=\s*">=\s*3\.(\d+)', text)
    return bool(match) and int(match.group(1)) <= 10


def test_core_never_uses_datetime_utc_while_310_is_supported() -> None:
    if not _supports_py310():
        return  # the floor moved past 3.10; datetime.UTC is fine
    files = list((CORE / "navig").rglob("*.py"))
    assert len(files) > 500, f"scan floor: only {len(files)} files under core/navig"
    offenders = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        if _UTC_IMPORT.search(text) or _UTC_ATTR.search(text):
            offenders.append(str(path.relative_to(CORE)))
    assert offenders == [], f"datetime.UTC is 3.11+ (use timezone.utc): {offenders}"


def test_plugins_never_use_datetime_utc_while_they_support_310() -> None:
    """navig-audio shipped it: rendering a podcast on 3.10 stopped with an ImportError."""
    plugins = CORE.parent / "plugins"
    if not plugins.is_dir():
        return  # the public core repository carries no plugins
    packages = [p.parent for p in plugins.glob("navig-*/pyproject.toml") if _supports_py310(p.parent)]
    assert len(packages) > 30, f"scan floor: only {len(packages)} plugins"
    offenders = []
    for package in packages:
        for path in package.glob("navig_*/**/*.py"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if _UTC_IMPORT.search(text) or _UTC_ATTR.search(text):
                offenders.append(path.relative_to(plugins).as_posix())
    assert offenders == [], f"datetime.UTC is 3.11+ (use timezone.utc): {offenders}"
