"""`navig migrate config` must use the maintainer helper in a source checkout.

It put the deleted ``core/scripts`` directory on sys.path, so importing
``migrate_navig_config`` always failed and every run took the lightweight fallback —
which skips conflicting files without the helper's backup/conflict handling and then
marks the migration complete.
"""
from __future__ import annotations

from typer.testing import CliRunner

from navig.commands import migrate as migrate_mod


def test_the_helper_resolves_from_core_tools():
    fn = migrate_mod._load_config_helper()

    assert callable(fn)
    assert fn.__name__ == "migrate_config"


def test_migrate_config_runs_the_helper_not_the_fallback(monkeypatch):
    calls: list = []
    monkeypatch.setattr(migrate_mod, "_is_done", lambda name: False)
    monkeypatch.setattr(migrate_mod, "_mark_done", lambda name: calls.append(("done", name)))
    monkeypatch.setattr(
        migrate_mod, "_load_config_helper",
        lambda: (lambda **kw: calls.append(("helper", kw))),
    )

    def _fallback(**kw):
        raise AssertionError("took the built-in fallback in a source checkout")

    monkeypatch.setattr(migrate_mod, "_builtin_config_migration", _fallback)

    result = CliRunner().invoke(migrate_mod.migrate_app, ["config", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert ("helper", {"dry_run": True, "force": False}) in calls
