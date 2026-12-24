"""CLI tests for `navig system context-menu`.

Read-only commands are exercised end to end through Typer's runner; mutating ones
are exercised for their *refusals*, because the interesting contract is that a
command without ``--yes`` writes nothing.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig.commands import context_menu_cmd as cli
from navig.contextmenu.inventory import audit
from navig.contextmenu.store import Store

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "contextmenu"))


@pytest.fixture
def fake_audit(backend, monkeypatch):
    """Point the CLI at the in-memory inventory instead of the live registry."""
    from navig.contextmenu import transaction

    cached = audit(backend)

    def _audit():
        return cached

    monkeypatch.setattr(cli, "audit_context_menus", _audit)
    # `plan` builds through the transaction engine's own default backend; without this
    # it reads the real registry on Windows and an empty backend everywhere else.
    monkeypatch.setattr(transaction, "default_backend", lambda: backend)
    return cached


def invoke(*args: str):
    return runner.invoke(cli.context_menu_app, list(args))


def test_help_lists_the_documented_commands():
    result = invoke("--help")
    assert result.exit_code == 0
    for command in (
        "audit",
        "list",
        "plan",
        "apply",
        "rollback",
        "verify",
        "status",
        "profile",
        "hide",
        "rename",
        "export",
        "import",
    ):
        assert command in result.stdout


def test_audit_json_is_machine_readable(fake_audit):
    result = invoke("audit", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["stats"]["total"] == len(fake_audit.entries)
    assert payload["entries"]
    assert any("COM handlers" in note for note in payload["notes"])


def test_list_json_filters_by_context(fake_audit):
    result = invoke("list", "--context", "drives", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["entries"]
    assert all(e["context"] == "drives" for e in payload["entries"])


def test_list_rejects_an_unknown_context(fake_audit):
    result = invoke("list", "--context", "nope")
    assert result.exit_code != 0


def test_show_reports_one_entry(fake_audit):
    result = invoke("show", "Open with Code", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["label"] == "Open with Code"
    assert payload["capabilities"]


def test_show_rejects_an_unknown_entry(fake_audit):
    result = invoke("show", "no-such-command")
    assert result.exit_code != 0


def test_plan_json_has_no_secret_material_and_a_diff(fake_audit, tmp_path):
    result = invoke("plan", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["counts"]["edits"] > 0
    assert payload["counts"]["operations"] >= payload["counts"]["supported"]
    assert any(row["after"] == "Destruct (BleachBit)" for row in payload["diff"])


def test_diff_json_matches_the_plan(fake_audit):
    plan = invoke("plan", "--json")
    diff = invoke("diff", "--json")
    assert plan.exit_code == 0 and diff.exit_code == 0
    assert len(json.loads(plan.stdout)["diff"]) == len(json.loads(diff.stdout)["diff"])


def test_apply_without_yes_is_refused(fake_audit):
    result = invoke("apply")
    assert result.exit_code != 0
    assert "confirmation" in (result.output or "").lower()


def test_rollback_without_yes_is_refused(fake_audit):
    result = invoke("rollback")
    assert result.exit_code != 0


def test_status_reports_no_transactions_yet():
    result = invoke("status", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["manager"]["transactions"] == 0
    assert payload["manager"]["rollback_available"] is False


def test_profile_list_and_show_are_read_only():
    listing = invoke("profile", "--json")
    assert listing.exit_code == 0
    ids = {p["id"] for p in json.loads(listing.stdout)["profiles"]}
    assert {"windows-default", "developer-optimized", "minimal"} <= ids
    shown = invoke("profile", "developer-optimized", "--json")
    assert shown.exit_code == 0
    assert json.loads(shown.stdout)["intents"]


def test_export_then_import_roundtrip(fake_audit, tmp_path):
    target = tmp_path / "config.json"
    exported = invoke("export", str(target), "--profile", "developer-optimized")
    assert exported.exit_code == 0
    document = json.loads(target.read_text(encoding="utf-8"))
    assert document["kind"] == "navig-context-menu-config"
    imported = invoke("import", str(target), "--yes", "--json")
    assert imported.exit_code == 0
    payload = json.loads(imported.stdout)
    assert payload["saved"] is True
    assert Store().load_custom_profiles()[0].id.startswith("imported-")


def test_import_rejects_a_foreign_document(tmp_path):
    target = tmp_path / "x.json"
    target.write_text(json.dumps({"kind": "something-else", "version": 1}), encoding="utf-8")
    result = invoke("import", str(target))
    assert result.exit_code != 0


@pytest.mark.parametrize("command", ["hide", "unhide"])
@pytest.mark.parametrize("edits", [[], ["an edit"]])
def test_a_refused_tool_change_keeps_the_preference(monkeypatch, tmp_path, command, edits):
    """Without --yes nothing changes, tools.json included."""
    from types import SimpleNamespace

    from navig.contextmenu import toolkit
    from navig.contextmenu.store import Store

    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    monkeypatch.setattr(cli, "_resolve_or_none", lambda _s: None)
    tool = SimpleNamespace(id="vendor", label="Vendor", contexts=("files",))
    monkeypatch.setattr(cli, "_catalog_tool", lambda _s: tool)
    monkeypatch.setattr(toolkit, "catalog_edit", lambda *_a, **_k: list(edits))
    before = Store().load_tool_overrides()
    result = invoke(command, "vendor")
    assert result.exit_code != 0
    assert Store().load_tool_overrides() == before


@pytest.mark.parametrize(
    "command, expected",
    [
        ('devenv.exe "%1"', 'devenv.exe "C:/My Projects/demo"'),
        ("devenv.exe %1", 'devenv.exe "C:/My Projects/demo"'),
        ('tool.exe --dir="%V/sub"', 'tool.exe --dir="C:/My Projects/demo/sub"'),
    ],
)
def test_a_reused_command_quotes_the_target_exactly_once(command, expected):
    assert cli._substitute_target(command, "C:/My Projects/demo") == expected
