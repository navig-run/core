"""`navig mode doctor` summary line — a dead fallback is not "usable".

Dead fallbacks are deliberately non-fatal (exit 0), but the green summary used to
read "All N routes usable" with N counting the fallbacks just reported as broken.
"""

from __future__ import annotations

import io

from rich.console import Console
from typer.testing import CliRunner

from navig.commands import mode as mode_cmd


def _row(kind: str, label: str, status: str) -> dict:
    return {"kind": kind, "label": label, "provider": "p", "model": "m", "status": status, "detail": ""}


def _doctor(monkeypatch, rows):
    buf = io.StringIO()
    monkeypatch.setattr(mode_cmd, "get_console", lambda: Console(file=buf, width=200))
    monkeypatch.setattr("navig.llm.liveness.probe_routes", lambda: rows)
    monkeypatch.setattr("navig.llm.router.get_llm_router", lambda: object())
    res = CliRunner().invoke(mode_cmd.mode_app, ["doctor"])
    return res, buf.getvalue()


def test_a_dead_fallback_is_not_counted_as_usable(monkeypatch):
    res, out = _doctor(monkeypatch, [_row("mode", "chat", "live"), _row("fallback", "chat", "dead")])
    assert res.exit_code == 0, res.output  # still non-fatal
    assert "All 2 routes usable" not in out
    assert "1/2 routes usable" in out
    assert "1 fallback(s) broken" in out


def test_all_healthy_still_says_all_usable(monkeypatch):
    res, out = _doctor(monkeypatch, [_row("mode", "chat", "live"), _row("fallback", "chat", "live")])
    assert res.exit_code == 0, res.output
    assert "All 2 routes usable" in out
