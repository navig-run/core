"""Category menus: one cascade per extension, only when a tool can actually run.

The regression this file exists for is concrete: the first implementation registered the
literal string ``{TARGET}`` as the command argument, which Explorer never substitutes, so
every category tool failed when clicked. The placeholder tests below are the guard.
"""

from __future__ import annotations

from navig.contextmenu.categories import (
    CATEGORIES,
    Category,
    CategoryTool,
    available_tools,
    category_edits,
    category_key,
    ensure_scripts,
)
from navig.contextmenu.store import Store

PLACEHOLDER = "{TARGET}"


def test_the_shipped_categories_cover_the_file_types_the_mission_names():
    labels = {category.label for category in CATEGORIES}
    assert {"Image", "Audio", "PDF", "Video", "Archive", "Code", "Docs"} <= labels


def test_every_category_has_three_to_six_tools_and_a_distinct_key():
    keys = [category_key(category) for category in CATEGORIES]
    assert len(keys) == len(set(keys))
    assert "NavigTools" not in keys
    for category in CATEGORIES:
        assert 3 <= len(category.tools) <= 6, category.label
        for tool in category.tools:
            assert tool.label
            # a tool is either a helper-script action or a direct command, never neither
            assert (tool.script and tool.action) or tool.command


def test_every_registered_command_uses_the_shell_placeholder(tmp_path):
    store = Store(root=tmp_path / "cm")
    edits = category_edits(store)
    commands = [
        edit.data
        for edit in edits
        if edit.ref.path.endswith("\\command") and edit.name == ""
    ]
    assert commands
    for command in commands:
        assert PLACEHOLDER not in command, command
        assert "%1" in command, command


def test_a_category_with_no_installed_program_registers_nothing(tmp_path):
    ghost = Category(
        key="Ghost",
        label="Ghost",
        extensions=(".ghost",),
        icon="",
        script="",
        tools=(
            CategoryTool(
                key="01",
                label="Nope",
                command='"definitely-not-installed-xyz.exe" "%1"',
                requires=("definitely-not-installed-xyz.exe",),
            ),
        ),
    )
    store = Store(root=tmp_path / "cm")
    assert available_tools(ghost) == []
    assert category_edits(store, categories=(ghost,)) == []


def test_a_missing_tool_is_dropped_but_the_category_survives(tmp_path):
    category = Category(
        key="Test",
        label="Test",
        extensions=(".abc",),
        icon="",
        script="file.ps1",
        tools=(
            CategoryTool(key="01", label="Present", script="file.ps1", action="reveal", requires=()),
            CategoryTool(
                key="02",
                label="Absent",
                script="file.ps1",
                action="reveal",
                requires=("definitely-not-installed-xyz.exe",),
            ),
        ),
    )
    assert [tool.label for tool in available_tools(category)] == ["Present"]
    edits = category_edits(Store(root=tmp_path / "cm"), categories=(category,))
    labels = {edit.data for edit in edits if edit.name == "MUIVerb" and edit.ref.path.count("\\shell") == 2}
    assert "Present" in labels
    assert "Absent" not in labels


def test_ensure_scripts_writes_all_helper_scripts_idempotently(tmp_path):
    store = Store(root=tmp_path / "cm")
    written = ensure_scripts(store)
    names = {path.name for path in written}
    assert {"audio.ps1", "image.ps1", "video.ps1", "file.ps1"} <= names
    body = (store.root / "bin" / "video.ps1").read_text(encoding="utf-8")
    assert "libx264" in body
    assert ensure_scripts(store) == []


def test_category_plan_is_one_level_deep(tmp_path):
    """Every item must be reachable as ``Navig<Category>\\shell\\<item>\\command``."""
    store = Store(root=tmp_path / "cm")
    edits = category_edits(store)
    item_paths = {
        edit.ref.path
        for edit in edits
        if edit.name == "MUIVerb"
        and "SystemFileAssociations" in edit.ref.path
        and edit.ref.path.count("\\shell") == 2
    }
    assert item_paths
    for path in item_paths:
        assert path.count("\\shell") == 2, path
        assert not path.endswith("\\shell")
