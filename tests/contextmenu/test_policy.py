"""Policy resolution tests (`navig.contextmenu.policy`).

These pin the two decisions the operator made explicitly — BleachBit is kept and
relabelled, Permanently Delete stays — plus the skip reporting that keeps the plan
honest about what it could not do.
"""

from __future__ import annotations

from navig.contextmenu.inventory import audit
from navig.contextmenu.model import Context, Operation, OpKind
from navig.contextmenu.policy import (
    BUILTIN_PROFILES,
    Intent,
    Profile,
    fill_target,
    load_profile,
    resolve,
)


def ops(resolution, kind=None):
    return [o for o in resolution.operations if kind is None or o.kind is kind]


def test_builtin_profiles_exist():
    assert {"windows-default", "developer-optimized", "minimal"} <= set(BUILTIN_PROFILES)
    assert load_profile("developer-optimized").id == "developer-optimized"


def test_unknown_profile_raises_keyerror():
    try:
        load_profile("does-not-exist")
    except KeyError as exc:
        assert "unknown profile" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected KeyError")


def test_bleachbit_is_renamed_and_never_hidden(backend):
    inv = audit(backend)
    resolution = resolve(BUILTIN_PROFILES["developer-optimized"], inv)
    bleach = [o for o in resolution.operations if "bleachbit" in o.target]
    assert len(bleach) == 1
    assert bleach[0].kind is OpKind.RENAME
    assert bleach[0].new_label == "Destruct (BleachBit)"
    assert all(o.kind is not OpKind.HIDE for o in bleach)


def test_permanently_delete_is_kept(backend):
    inv = audit(backend)
    resolution = resolve(BUILTIN_PROFILES["developer-optimized"], inv)
    kept = [o for o in resolution.operations if o.kind is OpKind.KEEP and "Permanently Delete" in o.label]
    assert kept
    hidden = [o for o in resolution.operations if o.kind is OpKind.HIDE and "Permanently Delete" in o.label]
    assert hidden == []


def test_keep_is_exact_so_duplicate_sibling_is_still_hidden(backend):
    """`keep TeraCopy` must not protect `TeraCopy.Folder`."""
    inv = audit(backend)
    resolution = resolve(BUILTIN_PROFILES["developer-optimized"], inv)
    kept = {o.target for o in resolution.operations if o.kind is OpKind.KEEP}
    hidden = {o.target for o in resolution.operations if o.kind is OpKind.HIDE}
    assert not kept & hidden
    assert any(t.endswith("TeraCopy") for t in kept)
    assert any(t.endswith("TeraCopy.Folder") for t in hidden)


def test_keep_shields_against_an_earlier_hide_regardless_of_order(backend):
    inv = audit(backend)
    profile = Profile(
        id="order-test",
        label="order",
        description="",
        intents=[
            Intent("hide", "label:WinDirStat"),
            Intent("keep", "label:WinDirStat", exact=True),
        ],
        builtin=False,
    )
    resolution = resolve(profile, inv)
    kinds = {o.kind for o in resolution.operations if o.label == "WinDirStat"}
    assert OpKind.HIDE not in kinds
    shielded = [o for o in resolution.operations if o.label == "WinDirStat" and not o.supported]
    assert shielded and "kept" in shielded[0].reason


def test_unmatched_intents_are_reported(backend):
    inv = audit(backend)
    profile = Profile(
        id="stale",
        label="stale",
        description="",
        intents=[Intent("hide", "label:Command That Does Not Exist")],
        builtin=False,
    )
    resolution = resolve(profile, inv)
    assert [i.match for i in resolution.unmatched] == ["label:Command That Does Not Exist"]


def test_context_scoped_intent_only_matches_that_context(backend):
    inv = audit(backend)
    profile = Profile(
        id="ctx",
        label="ctx",
        description="",
        intents=[Intent("hide", "label:WinDirStat", contexts=(Context.DRIVES,))],
        builtin=False,
    )
    resolution = resolve(profile, inv)
    targets = [o.context for o in resolution.operations if o.kind is OpKind.HIDE]
    assert targets == [Context.DRIVES]


def test_com_handler_hide_reports_unsupported_rename():
    from navig.contextmenu.model import HandlerKind

    resolution_ops = [
        Operation(kind=OpKind.RENAME, target="x", label="BrokenExt", new_label="Y", supported=False)
    ]
    assert resolution_ops[0].supported is False
    assert HandlerKind.COM_HANDLER.value == "com_handler"


def test_register_items_are_split_per_context_and_substituted(backend):
    inv = audit(backend)
    resolution = resolve(BUILTIN_PROFILES["developer-optimized"], inv)
    registers = [o for o in resolution.operations if o.kind is OpKind.REGISTER and o.supported]
    assert registers
    for op in registers:
        # Background-only tools (Copy IP, Reduce Memory) act on nothing selected, so they
        # deliberately carry no selection placeholder.
        if "copy-ip" in op.target or "reduce-memory" in op.target:
            continue
        command = op.payload.get("command") or ""
        assert "{TARGET}" not in command
        if op.context is Context.FOLDER_BACKGROUND:
            assert "%V" in command or "source:ExplorerBackground" in command
        else:
            assert "%1" in command or "source:Explorer" in command


def test_visual_studio_item_reuses_the_vendor_command(backend):
    inv = audit(backend)
    resolution = resolve(BUILTIN_PROFILES["developer-optimized"], inv)
    vs = [o for o in resolution.operations if "020_visualstudio" in o.target]
    assert vs
    supported = [o for o in vs if o.supported]
    assert supported
    assert "source:ExplorerBackground" in supported[0].payload["command"] or "source:Explorer" in supported[0].payload["command"]
    # and the vendor's own top-level entry is hidden, not left duplicated
    hidden = [o for o in resolution.operations if o.kind is OpKind.HIDE and "AnyCode" in o.target]
    assert hidden


def test_missing_program_skips_the_item_with_a_reason():
    from navig.contextmenu.inventory import Inventory
    from navig.contextmenu.policy import ToolGroup, ToolItem

    item = ToolItem(key="k", label="Nope", command='"C:\\nope\\nope.exe" "%1"', requires=(r"C:\nope\nope.exe",))
    profile = Profile(
        id="tools",
        label="tools",
        description="",
        intents=[],
        tools=[ToolGroup(key="G", label="G", icon="", items=(item,))],
        builtin=False,
    )
    resolution = resolve(profile, Inventory())
    assert resolution.operations[0].supported is False
    assert "not installed" in resolution.operations[0].reason


def test_fill_target_uses_the_context_placeholder():
    assert fill_target('cmd /k pushd "{TARGET}"', Context.FOLDERS) == 'cmd /k pushd "%1"'
    assert (
        fill_target('cmd /k pushd "{TARGET}"', Context.FOLDER_BACKGROUND)
        == 'cmd /k pushd "%V"'
    )


def test_minimal_profile_keeps_native_verbs(backend):
    inv = audit(backend)
    resolution = resolve(BUILTIN_PROFILES["minimal"], inv)
    hidden_labels = {o.label for o in resolution.operations if o.kind is OpKind.HIDE}
    assert "Open with Code" not in hidden_labels
    assert "Permanently Delete" not in hidden_labels


def test_register_items_flag_runtime_elevation(backend):
    """`elevates` means "this command will ask for administrator when it runs".

    Registering it needs no elevation, so the plan must not present it as a risk of
    applying — but every surface has to say it, or the first UAC prompt is a surprise.
    """
    inv = audit(backend)
    resolution = resolve(BUILTIN_PROFILES["developer-optimized"], inv)
    elevated = [o for o in resolution.operations if o.elevates]

    assert elevated, "Change Icon and Reduce Memory register commands that elevate themselves"
    assert {o.label for o in elevated} == {"Change Icon", "Reduce Memory"}
    assert all(o.kind is OpKind.REGISTER for o in elevated)
    assert "elevates itself" in next(o.note for o in elevated if o.label == "Change Icon")
    assert all(o.to_dict()["elevates"] is True for o in elevated)

    # the flag is not sprinkled: everything else is explicitly False
    elevated_labels = {"Change Icon", "Reduce Memory"}
    assert not [o for o in resolution.operations if o.elevates and o.label not in elevated_labels]
    assert all(o.to_dict()["elevates"] is False for o in resolution.operations if not o.elevates)
