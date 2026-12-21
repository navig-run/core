"""The generated catalogue: complete, valid, and in sync with its sources.

The catalogue is data, so these tests hold the *contracts*: every row is usable, ids and
registry keys are unique, provenance is real (a devtools row really calls the engine, a
NAVIG row really goes through the launcher), the built-in profile ships exactly the
default rows in catalogue order, and the committed file is what the generator produces.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from typer.testing import CliRunner

from navig.commands import context_menu_cmd as cli
from navig.contextmenu import tool_catalog, toolkit
from navig.contextmenu.inventory import audit
from navig.contextmenu.model import RegistryRef
from navig.contextmenu.policy import BUILTIN_PROFILES, load_profile, resolve
from navig.contextmenu.store import Store
from navig.contextmenu.transaction import apply, build_edit_plan

CORE = Path(__file__).resolve().parents[2]
GENERATOR = CORE / "tools" / "gen_tool_catalog.py"
CATALOG_FILE = CORE / "navig" / "contextmenu" / "tool_catalog.py"

runner = CliRunner()

ROOT_PATH = r"Software\Classes\Directory\shell\NavigTools"


def test_committed_catalogue_matches_the_generator():
    spec = importlib.util.spec_from_file_location("gen_tool_catalog_under_test", GENERATOR)
    assert spec is not None and spec.loader is not None
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    assert generator.render(generator.build()) == CATALOG_FILE.read_text(encoding="utf-8"), (
        "tool_catalog.py is stale; run `py -3.13 tools/gen_tool_catalog.py`"
    )


def test_the_provenance_hash_is_the_same_on_lf_and_crlf_checkouts(tmp_path):
    # The manifest is stored LF and checks out CRLF under core.autocrlf: a raw-byte hash
    # made the catalogue stale on one OS or the other once regen enforced it.
    spec = importlib.util.spec_from_file_location("gen_tool_catalog_eol", GENERATOR)
    assert spec is not None and spec.loader is not None
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    lf, crlf = tmp_path / "lf.json", tmp_path / "crlf.json"
    lf.write_bytes(b'{\n  "a": 1\n}\n')
    crlf.write_bytes(b'{\r\n  "a": 1\r\n}\r\n')
    assert generator._sha256(lf) == generator._sha256(crlf)


def test_every_row_is_complete_and_unique():
    ids = [tool.id for tool in tool_catalog.CATALOG]
    assert len(ids) == len(set(ids))
    registry_keys = [tool.registry_key for tool in tool_catalog.CATALOG]
    assert len(registry_keys) == len(set(registry_keys))
    for tool in tool_catalog.CATALOG:
        assert tool.id and tool.label
        assert tool.category in tool_catalog.CATEGORY_LABELS
        assert tool.risk in ("low", "medium", "high")
        assert tool.source in ("devtools", "vendor", "navig")
        assert tool.elevates in (True, False)
        if tool.palette_only:
            assert tool.contexts == ()
            continue
        assert tool.contexts
        assert set(tool.contexts) <= {"files", "folders", "folder_background"}
        assert tool.command or tool.reuse


def test_the_menu_is_two_roots_each_within_the_windows_cascade_cap():
    """Windows renders at most 16 items from one registry cascade.

    Measured on this machine with the IContextMenu probe: a test cascade of 25 items
    produced a 16-item submenu. NAVIG's toolbox is larger, so it is split across two
    sibling one-level menus (never nested — a nested cascade deadlocked the probe).
    """
    from navig.contextmenu.inventory import MENU_ITEM_CAP, NAVIG_SUBMENU_KEYS

    profile = BUILTIN_PROFILES["developer-optimized"]
    counts: dict[tuple[str, object], int] = {}
    for group in profile.tools:
        for item in group.items:
            for context in item.contexts:
                counts[(group.root, context)] = counts.get((group.root, context), 0) + 1
    assert {root for root, _ in counts} == set(NAVIG_SUBMENU_KEYS)
    assert max(counts.values()) <= MENU_ITEM_CAP, counts


def test_overflow_past_the_cap_is_skipped_and_explained(backend):
    from navig.contextmenu.inventory import MENU_ITEM_CAP
    from navig.contextmenu.model import Context
    from navig.contextmenu.policy import Profile, ToolGroup, ToolItem

    items = tuple(
        ToolItem(
            key=f"{index:02d}_cap",
            label=f"Cap {index}",
            command="cmd.exe /c echo x",
            contexts=(Context.FILES,),
        )
        for index in range(1, MENU_ITEM_CAP + 5)
    )
    profile = Profile(
        id="cap",
        label="cap",
        description="",
        tools=[ToolGroup(key="G", label="G", icon="", items=items)],
        builtin=False,
    )
    resolution = resolve(profile, audit(backend))
    supported = [o for o in resolution.operations if o.supported]
    skipped = [o for o in resolution.operations if not o.supported]
    assert len(supported) == MENU_ITEM_CAP
    assert len(skipped) == 4
    assert all("menu limit" in o.reason for o in skipped)


def test_catalogue_tool_registers_under_its_own_root(backend, monkeypatch):
    """Clipboard/git/network/dev/diagnostics go to NavigActions, not NavigTools."""
    # The subject is WHERE the entry lands, not whether this machine has the devtools
    # binary in its own %LOCALAPPDATA% (the CI runner's account does not).
    monkeypatch.setattr("navig.contextmenu.registry.path_exists", lambda _path: True)
    tool = tool_catalog.get("devtools.shorten")
    assert tool is not None and tool.category == "clipboard"
    edits = toolkit.catalog_edit(tool.id, enabled=True, backend=backend)
    paths = {edit.ref.path for edit in edits}
    assert any(r"shell\NavigActions\shell" in path for path in paths)
    assert not any(r"shell\NavigTools\shell" in path for path in paths)


def test_submenu_roots_sees_both_menus(backend):
    for class_name in ("Directory", "Directory\\Background"):
        for root_key in ("NavigTools", "NavigActions"):
            ref = RegistryRef("HKCU", f"Software\\Classes\\{class_name}\\shell\\{root_key}", "64")
            backend.set_value(ref, "MUIVerb", "string", "NAVIG")
            backend.set_value(ref, "SubCommands", "string", "")
    roots = toolkit.submenu_roots(backend)
    assert len(roots) == 4
    assert {ref.path.rsplit("\\", 1)[-1] for _, ref in roots} == {"NavigTools", "NavigActions"}


def test_provenance_is_real():
    devtools = [
        tool
        for tool in tool_catalog.CATALOG
        if tool.source == "devtools" and not tool.palette_only
    ]
    assert len(devtools) > 10
    engine_calls = [tool for tool in devtools if "devtools.ps1" in tool.command]
    direct_execs = [tool for tool in devtools if "devtools.ps1" not in tool.command]
    assert engine_calls
    assert all("devtools.ps1" in tool.command for tool in engine_calls)
    # the one direct exec is 7-Zip's own file manager, which is what the manifest says
    assert all(tool.id.startswith("devtools.open") for tool in direct_execs)

    navig = [tool for tool in tool_catalog.CATALOG if tool.source == "navig"]
    assert navig
    assert all(tool.command.startswith("{NAVIG}") for tool in navig)


def test_profile_ships_every_default_menu_tool_in_catalogue_order():
    profile = BUILTIN_PROFILES["developer-optimized"]
    item_ids = [item.tool_id for group in profile.tools for item in group.items]
    expected = [
        tool.id
        for tool in tool_catalog.CATALOG
        if not tool.palette_only and tool.default
    ]
    assert item_ids == expected
    assert len(item_ids) == len(set(item_ids))
    palette_ids = {tool.id for tool in tool_catalog.CATALOG if tool.palette_only}
    assert not palette_ids & set(item_ids)
    # opt-in rows are absent until the operator turns one on
    opt_in = {tool.id for tool in tool_catalog.CATALOG if not tool.default and not tool.palette_only}
    assert opt_in
    assert not opt_in & set(item_ids)


def test_minimal_profile_stays_short_and_grouped():
    minimal = BUILTIN_PROFILES["minimal"]
    assert {group.label for group in minimal.tools} == {"Open", "Edit"}
    assert sum(len(group.items) for group in minimal.tools) < sum(
        len(group.items) for group in BUILTIN_PROFILES["developer-optimized"].tools
    )


def test_navig_catalogue_command_resolves_the_launcher(backend):
    resolution = resolve(BUILTIN_PROFILES["developer-optimized"], audit(backend))
    browse = [o for o in resolution.operations if o.label == "Browse in NAVIG" and o.supported]
    assert browse
    command = browse[0].payload["command"]
    assert "{NAVIG}" not in command
    assert "explore open" in command
    assert "%1" in command or "%V" in command


def test_store_tool_overrides_roundtrip(tmp_path):
    store = Store(root=tmp_path / "cm")
    assert store.load_tool_overrides() == {"enabled": [], "disabled": []}
    store.set_tool_enabled("vendor.cmd", enabled=False)
    assert store.load_tool_overrides()["disabled"] == ["vendor.cmd"]
    store.set_tool_enabled("vendor.cmd", enabled=True)
    assert store.load_tool_overrides() == {"enabled": ["vendor.cmd"], "disabled": []}


def test_profile_honours_per_tool_overrides(tmp_path):
    store = Store(root=tmp_path / "cm")
    store.set_tool_enabled("vendor.cmd", enabled=False)
    store.set_tool_enabled("devtools.upload", enabled=True)

    profile = load_profile("developer-optimized", store)
    ids = [item.tool_id for group in profile.tools for item in group.items]
    assert "vendor.cmd" not in ids
    assert "devtools.upload" in ids


def test_hide_and_unhide_one_catalogue_tool(backend, store):
    root = RegistryRef("HKCU", ROOT_PATH, "64")
    backend.set_value(root, "MUIVerb", "string", "NAVIG Tools")
    backend.set_value(root, "SubCommands", "string", "")

    tool = tool_catalog.get("vendor.cmd")
    assert tool is not None

    add = toolkit.catalog_edit(tool.id, enabled=True, backend=backend)
    assert add
    apply(build_edit_plan(add, profile="test-add", backend=backend), backend=backend, store=store, confirm=True)

    item = root.child("shell").child(tool.registry_key)
    assert backend.get_value(item, "MUIVerb").data == "Command Prompt"
    command = backend.get_value(item.child("command"), "").data
    assert command.endswith('"%1"')  # a selected folder, not the background
    assert "{TARGET}" not in command

    remove = toolkit.catalog_edit(tool.id, enabled=False, backend=backend)
    assert remove
    apply(build_edit_plan(remove, profile="test-remove", backend=backend), backend=backend, store=store, confirm=True)
    assert not backend.key_exists(item)


def test_catalogue_edit_refuses_unknown_tool():
    try:
        toolkit.catalog_edit("vendor.does-not-exist", enabled=True)
    except KeyError as exc:
        assert "unknown catalogue tool" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected KeyError")


def test_cli_tools_json_lists_every_catalogue_tool(backend, tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    monkeypatch.setattr("navig.contextmenu.registry.default_backend", lambda: backend)
    result = runner.invoke(cli.context_menu_app, ["tools", "--json"])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)

    rows = payload["catalogue"]
    assert [row["id"] for row in rows] == [tool.id for tool in tool_catalog.CATALOG]
    states = {
        "shown",
        "partial",
        "not-registered",
        "off",
        "opt-in",
        "missing-program",
        "missing-launcher",
        "over-limit",
        "palette-only",
    }
    for row in rows:
        assert row["state"] in states
        for field in (
            "contexts",
            "requires",
            "category",
            "risk",
            "default",
            "registered_in",
            "menu_root",
            "menu_item_cap",
            "needs_target",
        ):
            assert field in row
    # the summary the operator reads is derived from the same rows
    assert payload["catalog_version"] == tool_catalog.CATALOG_VERSION
    assert payload["classic_menu"] is False


def test_cli_exec_dry_run_builds_the_registered_command(tmp_path):
    result = runner.invoke(
        cli.context_menu_app,
        ["exec", "vendor.cmd", "--target", str(tmp_path), "--dry-run", "--json"],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert "cmd.exe" in payload["command"]
    assert str(tmp_path) in payload["command"]
    assert "{TARGET}" not in payload["command"]


def test_cli_exec_requires_a_target_for_a_menu_tool():
    result = runner.invoke(cli.context_menu_app, ["exec", "vendor.cmd", "--dry-run", "--json"])
    assert result.exit_code != 0
    assert "needs --target" in result.output


def test_cli_exec_rejects_a_target_for_a_palette_tool(tmp_path):
    result = runner.invoke(
        cli.context_menu_app,
        ["exec", "navig.system-info", "--target", str(tmp_path), "--dry-run", "--json"],
    )
    assert result.exit_code != 0
    assert "takes no target" in result.output


def test_background_tool_runs_without_a_target():
    """Copy IP / Reduce Memory are menu tools but act on nothing selected."""
    tool = tool_catalog.get("vendor.copy-ip")
    assert tool is not None
    assert tool.contexts == ("folder_background",)
    assert tool.to_dict()["needs_target"] is False

    result = runner.invoke(
        cli.context_menu_app,
        ["exec", "vendor.copy-ip", "--dry-run", "--json"],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert "/CopyIP" in payload["command"]


def test_folder_tool_still_requires_a_target():
    tool = tool_catalog.get("vendor.vscode")
    assert tool is not None and tool.to_dict()["needs_target"] is True
