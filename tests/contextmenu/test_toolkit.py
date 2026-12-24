"""Tests for the tooling inventory, the one switch and the archive.

The switch is the only command here that writes to a real registry, so it is exercised
against the in-memory backend: the contract that matters is that it writes exactly one
value per context, that it is idempotent, and that turning it back on removes the flag
rather than leaving a second one behind.
"""

from __future__ import annotations

import json

from typer.testing import CliRunner

from navig.commands import context_menu_cmd as cli
from navig.contextmenu import toolkit
from navig.contextmenu.model import Context, EditAction, RegistryRef
from navig.contextmenu.registry import MemoryBackend
from navig.contextmenu.store import Store
from navig.contextmenu.transaction import apply, build_edit_plan

runner = CliRunner()

ROOTS = (
    r"Software\Classes\*\shell\NavigTools",
    r"Software\Classes\Directory\shell\NavigTools",
    r"Software\Classes\Directory\Background\shell\NavigTools",
)


def seed_submenu(backend: MemoryBackend) -> None:
    for path in ROOTS:
        ref = RegistryRef("HKCU", path, "64")
        backend.set_value(ref, "MUIVerb", "string", "NAVIG Tools")
        backend.set_value(ref, "SubCommands", "string", "")
        backend.set_value(ref.child("shell").child("Files_01_test"), "MUIVerb", "string", "Files · Thing")


def seed_manifest(directory) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "devtools.ps1").write_text("# engine\n", encoding="utf-8")
    (directory / "menu.manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "groups": [
                    {
                        "key": "ZDevTools",
                        "label": "DevTools",
                        "classes": ["Directory"],
                        "items": [{"key": "01", "label": "Clone repos"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def test_switch_writes_one_flag_per_context(backend):
    seed_submenu(backend)
    edits = toolkit.switch_edits(enabled=False, backend=backend)
    assert len(edits) == 3
    assert {e.ref.path for e in edits} == set(ROOTS)
    assert all(e.name == "LegacyDisable" for e in edits)


def test_switch_is_idempotent_and_reversible(backend, store):
    seed_submenu(backend)
    first = toolkit.switch_edits(enabled=False, backend=backend)
    apply(build_edit_plan(first, profile="submenu-disable", backend=backend), backend=backend, store=store, confirm=True)
    assert toolkit.switch_edits(enabled=False, backend=backend) == []

    second = toolkit.switch_edits(enabled=True, backend=backend)
    assert len(second) == 3
    apply(build_edit_plan(second, profile="submenu-enable", backend=backend), backend=backend, store=store, confirm=True)
    assert toolkit.switch_edits(enabled=True, backend=backend) == []
    for path in ROOTS:
        ref = RegistryRef("HKCU", path, "64")
        assert backend.get_value(ref, "LegacyDisable").exists is False
        # the items are still registered — the switch is visibility, not removal
        assert backend.key_exists(ref.child("shell").child("Files_01_test"))


def test_switch_does_nothing_without_a_submenu(backend):
    assert toolkit.switch_edits(enabled=False, backend=backend) == []
    assert toolkit.switch_edits(enabled=True, backend=backend) == []


def test_report_names_the_missing_engine(backend, tmp_path, monkeypatch):
    seed_submenu(backend)
    empty = tmp_path / "devtools"
    empty.mkdir()
    monkeypatch.setattr(toolkit, "legacy_dir", lambda: empty)

    result = toolkit.report(backend, store=Store(root=tmp_path / "cm"))
    assert result.engine_state == toolkit.STATE_MISSING
    assert result.manifest_state == toolkit.STATE_MISSING
    assert result.managed_items == 3  # one item seeded in each of the three roots
    assert result.submenu_state == toolkit.STATE_OK
    assert result.submenu_disabled is False
    assert "devtools.ps1" in result.missing_files


def test_report_reads_the_deployed_manifest(backend, tmp_path, monkeypatch):
    seed_submenu(backend)
    directory = tmp_path / "devtools"
    seed_manifest(directory)
    monkeypatch.setattr(toolkit, "legacy_dir", lambda: directory)

    result = toolkit.report(backend, store=Store(root=tmp_path / "cm"))
    assert result.engine_state == toolkit.STATE_OK
    assert [g.label for g in result.groups] == ["DevTools"]
    # the manifest says Directory, but only keys that exist are "installed in" it
    assert result.groups[0].installed_in == []


def test_archive_copies_without_touching_the_source(tmp_path, monkeypatch):
    directory = tmp_path / "devtools"
    seed_manifest(directory)
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    store = Store(root=tmp_path / "cm")

    result = toolkit.archive_legacy(store, directory=directory)
    assert result["copied"] == 2
    assert result["skipped"]  # the files this machine does not deploy
    target = store.legacy / sorted(p.name for p in store.legacy.iterdir())[0]
    assert (target / "devtools.ps1").read_bytes() == before["devtools.ps1"]
    assert (target / "archive.json").is_file()
    # nothing was removed or rewritten at the source
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before


def test_archive_dry_run_writes_nothing(tmp_path):
    directory = tmp_path / "devtools"
    seed_manifest(directory)
    store = Store(root=tmp_path / "cm")
    result = toolkit.archive_legacy(store, directory=directory, dry_run=True)
    assert result["copied"] == 0
    assert list(store.legacy.iterdir()) == []


def test_cli_tools_json_reports_the_switch_state(backend, tmp_path, monkeypatch):
    seed_submenu(backend)
    directory = tmp_path / "devtools"
    seed_manifest(directory)
    monkeypatch.setattr(toolkit, "legacy_dir", lambda: directory)
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    monkeypatch.setattr("navig.contextmenu.registry.default_backend", lambda: backend)

    result = runner.invoke(cli.context_menu_app, ["tools", "--json"])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["healthy"] is True
    assert payload["submenu_state"] == "ok"
    assert payload["submenu_disabled"] is False
    assert payload["managed_items"] == 3


def test_cli_disable_requires_confirmation(backend, tmp_path, monkeypatch):
    seed_submenu(backend)
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    monkeypatch.setattr("navig.contextmenu.registry.default_backend", lambda: backend)

    result = runner.invoke(cli.context_menu_app, ["disable"])
    assert result.exit_code == 0
    assert "Dry run" in result.stdout
    for path in ROOTS:
        assert not backend.get_value(RegistryRef("HKCU", path, "64"), "LegacyDisable").exists


def test_prune_removes_only_undeclared_navig_items(backend, monkeypatch):
    """A template that drops an item must actually remove it — and nothing else."""
    seed_submenu(backend)
    # one item the profile does not declare, in NAVIG's own shape
    stale = RegistryRef("HKCU", ROOTS[0] + r"\shell\DevTools_99_stale", "64")
    backend.set_value(stale, "MUIVerb", "string", "DevTools · stale")
    backend.set_value(stale.child("command"), "", "string", "cmd.exe /c echo stale")
    # one hand-added item with an extra subkey: not ours, must survive
    foreign = RegistryRef("HKCU", ROOTS[0] + r"\shell\MyOwn", "64")
    backend.set_value(foreign, "MUIVerb", "string", "mine")
    backend.set_value(foreign.child("shell").child("x"), "MUIVerb", "string", "x")

    monkeypatch.setattr(
        "navig.contextmenu.toolkit.declared_items",
        lambda backend=None, profile="developer-optimized": {
            ("NavigTools", Context.FILES, "Files_01_test"),
            ("NavigTools", Context.FOLDERS, "Files_01_test"),
            ("NavigTools", Context.FOLDER_BACKGROUND, "Files_01_test"),
        },
    )
    edits = toolkit.prune_edits(backend)

    removed = {e.ref.path.rsplit("\\", 1)[-1] for e in edits if not e.ref.path.endswith("command")}
    assert "DevTools_99_stale" in removed
    assert "MyOwn" not in removed
    assert "Files_01_test" not in removed
    # the declared item and the foreign one are still there
    assert backend.key_exists(stale) is True
    assert backend.key_exists(foreign.child("shell").child("x")) is True


def test_prune_is_a_no_op_on_a_matching_submenu(backend, monkeypatch):
    seed_submenu(backend)
    monkeypatch.setattr(
        "navig.contextmenu.toolkit.declared_items",
        lambda backend=None, profile="developer-optimized": {
            ("NavigTools", Context.FILES, "Files_01_test"),
            ("NavigTools", Context.FOLDERS, "Files_01_test"),
            ("NavigTools", Context.FOLDER_BACKGROUND, "Files_01_test"),
        },
    )
    assert toolkit.prune_edits(backend) == []

def test_prune_is_root_aware(backend, store, monkeypatch):
    """A key declared under one root must not protect a stale copy under the other."""
    item_key = "04_Clipboard_010_copy-tree"
    paths = {
        "NavigTools": r"Software\Classes\*\shell\NavigTools",
        "NavigActions": r"Software\Classes\*\shell\NavigActions",
    }
    for root_key, path in paths.items():
        ref = RegistryRef("HKCU", path, "64")
        backend.set_value(ref, "MUIVerb", "string", "NAVIG")
        backend.set_value(ref, "SubCommands", "string", "")
        item = ref.child("shell").child(item_key)
        backend.set_value(item, "MUIVerb", "string", "Copy Full Tree")
        backend.set_value(item.child("command"), "", "string", "cmd.exe /c echo x")

    monkeypatch.setattr(
        "navig.contextmenu.toolkit.declared_items",
        lambda backend=None, profile="developer-optimized": {
            ("NavigActions", Context.FILES, item_key),
        },
    )
    edits = toolkit.prune_edits(backend)
    apply(build_edit_plan(edits, profile="prune-root-aware", backend=backend), backend=backend, store=store, confirm=True)

    # the declared copy is still there; the stale one is gone
    assert backend.key_exists(RegistryRef("HKCU", paths["NavigActions"], "64").child("shell").child(item_key))
    assert not backend.key_exists(RegistryRef("HKCU", paths["NavigTools"], "64").child("shell").child(item_key))


def test_classic_menu_switch_is_one_value_and_reversible(backend, store):
    """The Win11 "Loading..." tall menu is avoided by one per-user value."""
    assert toolkit.classic_menu_enabled(backend) is False

    edits = toolkit.classic_menu_edits(enabled=True, backend=backend)
    assert len(edits) == 1
    apply(
        build_edit_plan(edits, profile="classic-on", backend=backend),
        backend=backend,
        store=store,
        confirm=True,
    )
    assert toolkit.classic_menu_enabled(backend) is True
    # idempotent: nothing more to write
    assert toolkit.classic_menu_edits(enabled=True, backend=backend) == []

    off = toolkit.classic_menu_edits(enabled=False, backend=backend)
    # InprocServer32 first, then the CLSID container: Windows refuses to delete a key
    # that still has subkeys.
    assert len(off) == 2
    assert {edit.action for edit in off} == {EditAction.DELETE_KEY}
    apply(
        build_edit_plan(off, profile="classic-off", backend=backend),
        backend=backend,
        store=store,
        confirm=True,
    )
    assert toolkit.classic_menu_enabled(backend) is False
    assert toolkit.classic_menu_edits(enabled=False, backend=backend) == []


def test_cli_classic_dry_run_writes_nothing(backend, tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    monkeypatch.setattr("navig.contextmenu.registry.default_backend", lambda: backend)
    result = runner.invoke(cli.context_menu_app, ["classic"])
    assert result.exit_code == 0, result.stdout
    assert "Dry run" in result.stdout
    assert toolkit.classic_menu_enabled(backend) is False


def test_category_plan_creates_one_root_per_extension(tmp_path):
    """Each extension gets its own cascade — that is what makes the menu per-file-type."""
    from navig.contextmenu.categories import Category, CategoryTool, category_edits

    store = Store(root=tmp_path / "cm")
    category = Category(
        key="Test",
        label="🐙 Test",
        extensions=(".abc", ".xyz"),
        icon="",
        script="audio.ps1",
        tools=(
            CategoryTool(key="01_x", label="Do X", script="audio.ps1", action="to-wav", requires=()),
        ),
    )
    edits = category_edits(store, categories=(category,))
    roots = {
        edit.ref.path
        for edit in edits
        if edit.name == "MUIVerb" and "SystemFileAssociations" in edit.ref.path and edit.ref.path.endswith("\\shell\\NavigTest")
    }
    assert len(roots) == 2, roots
    assert all(".abc" in root or ".xyz" in root for root in roots)
    # every item is a direct child of its root: one cascade level, as before
    items = [edit.ref.path for edit in edits if edit.name == "MUIVerb" and edit.ref.path.count("\\shell\\") == 2]
    assert len(items) == 2


def test_category_skips_a_tool_whose_program_is_missing(tmp_path, monkeypatch):
    from navig.contextmenu import categories
    from navig.contextmenu.categories import Category, CategoryTool, available_tools

    category = Category(
        key="Test",
        label="🐙 Test",
        extensions=(".abc",),
        icon="",
        script="audio.ps1",
        tools=(
            CategoryTool(key="01_ok", label="Present", script="s", action="a", requires=("cmd.exe",)),
            CategoryTool(key="02_gone", label="Absent", script="s", action="a", requires=("definitely-not-installed-xyz.exe",)),
        ),
    )
    # `path_exists` probes the host disk; Windows binaries are absent on Linux CI, so
    # declare which program is present instead of asking the runner.
    monkeypatch.setattr(
        categories, "path_exists", lambda program: str(program) == "cmd.exe"
    )
    labels = [tool.label for tool in available_tools(category)]
    assert labels == ["Present"]

def test_rolling_back_a_hidden_tool_restores_every_value(backend, store):
    """A key deletion captured only the default value: label and icon were lost."""
    from types import SimpleNamespace

    from navig.contextmenu.transaction import rollback

    seed_submenu(backend)
    context, root = toolkit.submenu_roots(backend)[0]
    item = root.child("shell").child("010_vendor")
    backend.set_value(item, "MUIVerb", "string", "Vendor")
    backend.set_value(item, "Icon", "string", "vendor.ico")
    backend.set_value(item.child("command"), "", "string", "vendor.cmd")
    tool = SimpleNamespace(id="vendor", registry_key="010_vendor", contexts=(context.value,))

    edits = toolkit._catalog_remove_edits(tool, backend)
    before = backend.dump()
    plan = build_edit_plan(edits, profile="hide", backend=backend)
    apply(plan, backend=backend, store=store, confirm=True)
    assert not backend.key_exists(item)
    script = next(store.recovery.glob("*.ps1")).read_text(encoding="utf-8")
    assert "vendor.ico" in script and "Vendor" in script

    rollback(backend=backend, store=store, confirm=True)
    assert backend.dump() == before


def test_history_orders_two_changes_in_one_second_by_time(backend, store, monkeypatch):
    """Undo picks the latest transaction: the random id suffix must not decide it."""
    import uuid

    from navig.contextmenu import transaction as tx

    ids = iter(range(2**32 - 1, 0, -1))  # every suffix sorts below the one before
    monkeypatch.setattr(tx.uuid, "uuid4", lambda: uuid.UUID(int=next(ids) << 96))
    monkeypatch.setattr(tx.time, "gmtime", lambda *_, _now=tx.time.gmtime(): _now)
    seed_submenu(backend)
    made = []
    for enabled in (True, False):
        edits = toolkit.classic_menu_edits(enabled=enabled, backend=backend)
        plan = build_edit_plan(edits, profile=f"classic-{enabled}", backend=backend)
        result = apply(plan, backend=backend, store=store, confirm=True)
        made.append(result.transaction.id)
    assert store.latest_transaction()["id"] == made[-1]
