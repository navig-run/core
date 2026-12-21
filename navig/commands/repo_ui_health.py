"""``navig repo ui-health`` — the NAVIG OS nightly interface-health report.

Runs ``scripts/os-ui-health.mjs`` (pixel diff of every harness surface + a contrast
audit) in a checkout, the way the nightly scheduled task needs it. This logic used to
live in a loose host script (``~/.navig/nightly/ui-health2.cmd``); that file is now a
shim that checks the nightly worktree out at origin/main and runs this command FROM
that worktree, so the nightly never depends on the installed navig snapshot.

Two traps it exists to avoid, both measured:

- **A junctioned node_modules.** The old runner junctioned the worktree's
  ``apps/os/node_modules`` to the main checkout's. Its ``@navig/*`` entries link to the
  MAIN checkout's ``packages/``, which lag origin/main whenever another branch is
  checked out there: on 2026-12-11 all 183 surfaces were "never mounted" (vite:
  ``Missing "./utils" specifier in "@navig/ui"``). The checkout gets its own
  ``bun install --frozen-lockfile``; a leftover junction is removed as a LINK only.
- **Measuring the wrong tree.** Every other ``navig repo`` verb keys on the MAIN tree
  (``repo_root`` maps a linked worktree back to it, on purpose). This one measures a
  CHECKOUT: on 2026-12-13 ``--repo .dev/worktrees/ui-nightly`` was mapped to the main
  checkout — a week-old branch — and 179 of 180 surfaces "drifted". ``checkout_root``
  answers the checkout's own toplevel.
- **The hourly browser sweeps** — ``navig cdp stop --all`` at :01:00 (the host cleanup
  task) kills a batch mid-run; ``navig guard sweep`` at :13:57 closes only throwaway
  browsers older than 3 h since 2026-12-15. A run starts inside the HH:15-HH:18 window.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

MODES = ("dark", "light", "app")
# A batch must start inside [:15, :18] — after the :13:57 sweep, with ~43 minutes of
# runway before the next :01:00 one. os-ui-health.mjs re-checks before every batch.
WINDOW_START_MIN = 15
WINDOW_END_MIN = 18
REPORT_SCRIPT = Path("scripts") / "os-ui-health.mjs"
OS_DIR = Path("apps") / "os"

Runner = Callable[..., subprocess.CompletedProcess]


def checkout_root(path: Path) -> Path | None:
    """The toplevel of the checkout containing ``path`` — a linked worktree's OWN root,
    never the main tree it belongs to. ``None`` outside a git checkout."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    return Path(res.stdout.strip()).resolve()


def next_window_start(now: datetime) -> datetime | None:
    """When the next sweep-free start window opens, or ``None`` if ``now`` is inside one."""
    if WINDOW_START_MIN <= now.minute <= WINDOW_END_MIN:
        return None
    start = now.replace(minute=WINDOW_START_MIN, second=0, microsecond=0)
    if now.minute > WINDOW_END_MIN:
        start += timedelta(hours=1)
    return start


def is_junction(path: Path) -> bool:
    """True for a directory junction (or symlink) — a LINK, not a real directory."""
    try:
        if path.is_symlink():
            return True
        isjunction = getattr(os.path, "isjunction", None)  # Python 3.12+
        return bool(isjunction and isjunction(path))
    except OSError:
        return False


def remove_link(path: Path) -> bool:
    """Remove a junction/symlink itself. Never recurses, so the target is untouched."""
    if not is_junction(path):
        return False
    if path.is_symlink() and not path.is_dir():
        path.unlink()
    else:
        os.rmdir(path)  # on a junction this removes the link only
    return True


def bun_executable() -> str | None:
    """bun on PATH, else the default per-user install (scheduled tasks get a thin PATH)."""
    found = shutil.which("bun")
    if found:
        return found
    exe = "bun.exe" if sys.platform == "win32" else "bun"
    fallback = Path.home() / ".bun" / "bin" / exe
    return str(fallback) if fallback.is_file() else None


def prepare_dependencies(root: Path, *, run: Runner = subprocess.run) -> dict:
    """Give ``root/apps/os`` its own node_modules. Returns what was done."""
    os_dir = root / OS_DIR
    node_modules = os_dir / "node_modules"
    removed = remove_link(node_modules)
    bun = bun_executable()
    if bun is None:
        return {"junction_removed": removed, "install_rc": None, "error": "bun not found"}
    proc = run([bun, "install", "--frozen-lockfile"], cwd=str(os_dir))
    return {"junction_removed": removed, "install_rc": proc.returncode, "error": None}


def report_command(root: Path, mode: str, out_dir: Path) -> list[str]:
    """The node invocation that writes the report."""
    return ["node", str(REPORT_SCRIPT), "--mode", mode, "--out-dir", str(out_dir)]


def run_report(root: Path, mode: str, out_dir: Path, *, run: Runner = subprocess.run) -> int:
    """Run the report in ``root``; the script's exit code."""
    if not (root / REPORT_SCRIPT).is_file():
        raise FileNotFoundError(f"{REPORT_SCRIPT.as_posix()} is not in {root}")
    return run(report_command(root, mode, out_dir), cwd=str(root)).returncode
