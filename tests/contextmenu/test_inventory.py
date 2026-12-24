"""Discovery and classification tests (`navig.contextmenu.inventory`)."""

from __future__ import annotations

import pytest

from navig.contextmenu.inventory import (
    audit,
    count_duplicates,
    display_label,
    entry_id,
    find_entry,
    label_core,
)
from navig.contextmenu.model import Capability, Context, HandlerKind, Risk
from navig.contextmenu.registry import (
    MemoryBackend,
    command_executable,
    expand_env,
    split_command,
)


def by_label(entries, text):
    return [e for e in entries if text.lower() in e.label.lower().replace("&", "")]


def test_discovers_file_and_folder_and_drive_contexts(backend):
    inv = audit(backend)
    contexts = {e.context for e in inv.entries}
    assert Context.FILES in contexts
    assert Context.FOLDERS in contexts
    assert Context.DRIVES in contexts
    assert by_label(inv.entries, "Permanently Delete")
    assert by_label(inv.entries, "WinDirStat")


def test_broken_executable_is_reported_not_hidden(backend):
    inv = audit(backend)
    broken = by_label(inv.entries, "Open Git GUI here")[0]
    assert broken.functioning is False
    assert broken.problems
    # still inventoried, still enabled: a missing target is a diagnosis, not a licence
    assert broken.enabled is True
    assert Capability.HIDE in broken.capabilities


def test_shell_delegate_verb_is_not_called_broken(backend):
    """`pintohome` has no command subkey — it is dispatched by the shell."""
    inv = audit(backend)
    # By id, not by label: the delegate verb's label is an MUI reference the shell
    # resolves, and `resolve_indirect_string` only answers on Windows.
    entry = find_entry(inv.entries, "HKLM|Directory/shell/pintohome")
    assert entry is not None
    assert entry.command == ""
    assert entry.problems == []
    assert entry.extra["dispatch"] == "CommandStateHandler"


def test_working_command_reports_functioning(backend):
    inv = audit(backend)
    entry = by_label(inv.entries, "Open with Code")[0]
    assert entry.functioning is True


def test_com_handler_capabilities_are_visibility_only(backend):
    inv = audit(backend)
    handlers = [e for e in inv.entries if e.handler is HandlerKind.COM_HANDLER]
    assert handlers
    for entry in handlers:
        assert Capability.RENAME not in entry.capabilities
        assert Capability.HIDE in entry.capabilities or Capability.SHOW in entry.capabilities


def test_missing_handler_dll_marks_handler_broken(backend):
    inv = audit(backend)
    entry = [e for e in inv.entries if e.label == "BrokenExt"][0]
    assert entry.functioning is False
    assert entry.clsid == "{11111111-2222-3333-4444-555555555555}"


def test_duplicate_teracopy_detected_but_context_twins_are_not(backend):
    inv = audit(backend)
    teracopy = [e for e in inv.entries if e.label.startswith("TeraCopy")]
    assert len(teracopy) == 4
    assert all(e.duplicated_with for e in teracopy)
    # same label in a different context is not a duplicate
    assert not any(e.duplicated_with for e in by_label(inv.entries, "Permanently Delete"))


def test_duplicate_requires_same_action_not_just_same_label():
    class E:
        def __init__(self, id, label, command, context, native=False):
            self.id, self.label, self.command, self.context = id, label, command, context
            self.clsid = ""
            self.duplicated_with = []
            self.enabled = True
            self.risk = Risk.MEDIUM
            self.native = native
            self.extra = {"class": "*"}

    left = E("a", "Open with X", '"x.exe" %1', Context.FILES)
    right = E("b", "Open with X", '"y.exe" %1', Context.FILES)
    count_duplicates([left, right])  # type: ignore[arg-type]
    assert left.duplicated_with == []
    assert right.duplicated_with == []


def test_native_verbs_are_never_reported_as_duplicates():
    """`Folder\\shell\\open` exists in both hives because Windows ships it that way.

    Calling that a duplicate invites the operator to hide the shell's own open verb.
    The same command registered twice by a vendor is still a duplicate.
    """

    class E:
        def __init__(self, id, label, command, native):
            self.id, self.label, self.command = id, label, command
            self.context = Context.FOLDERS
            self.clsid = ""
            self.duplicated_with = []
            self.enabled = True
            self.risk = Risk.MEDIUM
            self.native = native
            self.extra = {"class": "Folder"}

    native = [E("HKLM|Folder/shell/open", "open", "%SystemRoot%\\Explorer.exe", True),
              E("HKCU|Folder/shell/open", "open", "%SystemRoot%\\Explorer.exe", True)]
    count_duplicates(native)  # type: ignore[arg-type]
    assert all(e.duplicated_with == [] for e in native)

    vendor = [E("HKLM|X/shell/app", "App", '"a.exe" %1', False),
              E("HKLM|X/shell/app2", "App", '"a.exe" %1', False)]
    count_duplicates(vendor)  # type: ignore[arg-type]
    assert all(e.duplicated_with for e in vendor)


def test_navig_owned_detection(backend):
    inv = audit(backend)
    owned = [e for e in inv.entries if e.navig_owned]
    assert owned
    assert all(e.ref.hive == "HKCU" for e in owned)


def test_entry_ids_are_stable_and_unique(backend):
    first = audit(backend)
    second = audit(backend)
    assert [e.id for e in first.entries] == [e.id for e in second.entries]
    assert len({e.id for e in first.entries}) == len(first.entries)
    assert entry_id("HKLM", "64", "Software\\Classes\\Directory\\shell\\x") == "HKLM|Directory/shell/x"


def test_find_entry_by_label_and_by_id(backend):
    inv = audit(backend)
    target = by_label(inv.entries, "Open with Code")[0]
    assert find_entry(inv.entries, "Open with Code") is target
    assert find_entry(inv.entries, target.id) is target
    assert find_entry(inv.entries, "nothing-like-this") is None


def test_find_entry_refuses_ambiguous_selector(backend):
    inv = audit(backend)
    with pytest.raises(LookupError):
        find_entry(inv.entries, "TeraCopy")


def test_verb_with_no_command_is_a_shell_verb_not_a_problem():
    """`explore`, `removeproperties`, `ModernProperties` are implemented by Explorer.

    They carry no command and no delegate *by design*. Reporting them as unrunnable put
    six healthy Windows verbs in the "needs attention" list; what the inventory should say
    is that the shell dispatches them.
    """
    from navig.contextmenu.model import RegistryRef

    reg = MemoryBackend()
    ref = RegistryRef("HKLM", "Software\\Classes\\Directory\\shell\\explore", "64")
    reg.set_value(ref, "MultiSelectModel", "string", "Document")

    inv = audit(reg)
    entry = [e for e in inv.entries if e.id.endswith("shell/explore")][0]
    assert entry.problems == []
    assert entry.extra["dispatch"] == "shell"
    assert entry.functioning is None  # nothing to verify, not "broken"


def test_handler_key_without_a_clsid_is_still_reported():
    from navig.contextmenu.model import RegistryRef

    reg = MemoryBackend()
    ref = RegistryRef(
        "HKLM", "Software\\Classes\\*\\shellex\\ContextMenuHandlers\\Leftover", "64"
    )
    reg.create_key(ref)  # a name and nothing else: an uninstall that did not clean up

    entry = [e for e in audit(reg).entries if e.label == "Leftover"][0]
    assert entry.functioning is False
    assert any("no CLSID" in problem for problem in entry.problems)


def test_packaged_and_associations_are_reported_separately(backend):
    inv = audit(backend)
    assert inv.packaged == []  # fixture has none
    assert isinstance(inv.associations, list)


def test_inventory_documents_its_limits(backend):
    inv = audit(backend)
    assert any("COM handlers" in note for note in inv.notes)
    assert any("Packaged" in note or "MSIX" in note for note in inv.notes)


def test_blocked_handler_is_reported_as_disabled():
    from navig.contextmenu.model import RegistryRef

    reg = MemoryBackend()
    classes = "Software\\Classes"
    reg.set_value(
        RegistryRef("HKLM", f"{classes}\\Directory\\shellex\\ContextMenuHandlers\\Blocked"),
        "",
        "string",
        "{99999999-2222-3333-4444-555555555555}",
    )
    blocked = RegistryRef(
        "HKCU", r"Software\Microsoft\Windows\CurrentVersion\Shell Extensions\Blocked"
    )
    reg.set_value(blocked, "{99999999-2222-3333-4444-555555555555}", "string", "Blocked")
    inv = audit(reg)
    entry = [e for e in inv.entries if e.label == "Blocked"][0]
    assert entry.enabled is False
    assert entry.disabled_by == "blocked"
    assert Capability.SHOW in entry.capabilities
    assert Capability.HIDE not in entry.capabilities
    assert inv.blocked


def test_views_are_merged_for_identical_registrations():
    reg = MemoryBackend()
    classes = "Software\\Classes"
    from navig.contextmenu.model import RegistryRef

    for view in ("64", "32"):
        ref = RegistryRef("HKLM", f"{classes}\\Directory\\shell\\same", view)
        reg.set_value(ref, "", "string", "Same verb")
        reg.set_value(ref.child("command"), "", "string", '"x.exe" "%1"')
    inv = audit(reg)
    same = [e for e in inv.entries if e.label == "Same verb"]
    assert len(same) == 1
    assert same[0].extra["also_registered_in_views"] == ["32"]


def test_command_parsing_helpers():
    assert split_command('"C:\\a b\\c.exe" --flag "%1"') == ["C:\\a b\\c.exe", "--flag", "%1"]
    assert command_executable('wscript.exe "C:\\x\\y.vbs" "a" "b"') == "C:\\x\\y.vbs"
    assert command_executable("") == ""
    assert expand_env("%SystemRoot%\\x") == expand_env("%SystemRoot%\\x")
    assert display_label("Plain label") == "Plain label"


def test_label_core_strips_vendor_suffix():
    assert label_core("TeraCopy.Folder") == "teracopy"
    assert label_core("TeraCopy") == "teracopy"
    assert label_core("Open &Git") == "open git"


def test_key_name_label_survives_our_own_override(backend):
    """A verb whose only label is its key name must keep that name once hidden.

    Regression: the key-name fallback ran *before* the HKCU override merge, so adding
    a LegacyDisable-only override blanked the label — and a blank label stops every
    later `label:` profile intent from matching the entry.
    """
    from navig.contextmenu.model import RegistryRef

    shadow = RegistryRef("HKCU", "Software\\Classes\\*\\shell\\Edit with Sublime Text", "64")
    backend.set_value(shadow, "LegacyDisable", "string", "")

    entry = [e for e in audit(backend).entries if e.id.endswith("Edit with Sublime Text")][0]
    assert entry.label == "Edit with Sublime Text"
    assert entry.enabled is False
    assert entry.disabled_by == "legacy-disable"
    # and it is still targetable by the label a profile would use
    assert any(e.label == "Edit with Sublime Text" for e in audit(backend).entries)
