"""``tools/audit_home_reads.py`` must see every read path into the real ``~/.navig``.

``Path.open`` delegates to ``io.open`` (not the patched ``builtins.open``) and
``sqlite3.connect`` opens ``vault.db`` with no Python-level open at all, so both used to
read the operator's state while the audit printed "no test read". The probe runs in a
subprocess: importing the plugin rebinds ``open`` process-wide.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[2] / "tools"

_PROBE = r"""
import sqlite3, sys
from pathlib import Path
import audit_home_reads as a

log = Path(sys.argv[1])
log.write_text("", encoding="utf-8")
a._log["path"] = str(log)
home = Path.home() / ".navig"
home.mkdir(parents=True, exist_ok=True)
(home / "via-path-open.txt").write_bytes(b"x")
a._seen.clear()
log.write_text("", encoding="utf-8")

a._current["nodeid"] = "t::path_open"
with (home / "via-path-open.txt").open("rb") as fh:
    fh.read()
a._current["nodeid"] = "t::sqlite"
sqlite3.connect(str(home / "vault.db")).close()
a._current["nodeid"] = "t::sqlite_uri"
sqlite3.connect((home / "memory.db").as_uri() + "?mode=rwc", uri=True).close()

sibling = Path.home() / ".navig-backup"
sibling.mkdir(parents=True, exist_ok=True)
(sibling / "file.txt").write_bytes(b"x")
a._current["nodeid"] = "t::sibling"
with open(sibling / "file.txt", "rb") as fh:
    fh.read()
a._current["nodeid"] = "t::write_only"
with open(home / "written.txt", "w", encoding="utf-8") as fh:
    fh.write("x")
with open(home / "written.txt", mode="a", encoding="utf-8") as fh:
    fh.write("x")
with (home / "written.txt").open("w") as fh:
    fh.write("x")
a._current["nodeid"] = "t::read_plus"
with open(home / "written.txt", "r+", encoding="utf-8") as fh:
    fh.read()
"""


def _run_probe(tmp_path: Path) -> list[str]:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    log = tmp_path / "audit.tsv"
    env = dict(os.environ)
    env.update(
        HOME=str(fake_home),
        USERPROFILE=str(fake_home),
        PYTHONPATH=str(_TOOLS),
        PYTHONIOENCODING="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, str(log)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return log.read_text(encoding="utf-8").splitlines()


def test_path_open_and_sqlite_connect_are_recorded(tmp_path: Path) -> None:
    records = _run_probe(tmp_path)
    assert "t::path_open\tvia-path-open.txt" in records, records
    assert "t::sqlite\tvault.db" in records, records
    assert "t::sqlite_uri\tmemory.db" in records, records


def test_siblings_and_write_only_opens_are_not_reads(tmp_path: Path) -> None:
    """``~/.navig-backup`` is not inside ``~/.navig``, and a ``w``/``a`` open is not a read."""
    records = _run_probe(tmp_path)
    assert not [r for r in records if r.startswith("t::sibling")], records
    assert not [r for r in records if r.startswith("t::write_only")], records
    assert "t::read_plus\twritten.txt" in records, records
