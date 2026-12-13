"""Read-only discovery and diagnostics for Windows context-menu registrations.

What this module can honestly claim
-----------------------------------
It enumerates the places Windows *reads* shell verbs and context-menu handlers
from, resolves what each one points at (executable, COM class, package), and
reports what is enabled, broken or duplicated. It cannot claim to know what
Explorer renders: a COM handler draws its own items at run time, ``AppliesTo``
filters hide verbs per file, and packaged (MSIX) extensions are declared in a
package manifest. Those limits are reported, not papered over — see
:attr:`Inventory.notes`.

The scan never writes, never runs a command, and never resolves a COM class by
loading it (``LoadLibrary`` on an arbitrary shell extension is how a "read-only"
audit executes third-party code).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from navig.contextmenu.model import (
    CONTEXT_LABELS,
    Capability,
    Context,
    Entry,
    HandlerKind,
    RegistryRef,
    Risk,
)
from navig.contextmenu.registry import (
    CLASSES_ROOT,
    RegistryBackend,
    command_executable,
    default_backend,
    expand_env,
    path_exists,
    resolve_indirect_string,
)

#: Verb locations per context, relative to ``Software\\Classes``.
#: ``AllFilesystemObjects`` is listed once (under :data:`FILES`) because it is one
#: key that affects several selections; its extra contexts are recorded on the entry
#: instead of duplicating the registration.
VERB_ROOTS: dict[str, Context] = {
    "*\\shell": Context.FILES,
    "AllFilesystemObjects\\shell": Context.FILES,
    "Directory\\shell": Context.FOLDERS,
    "Folder\\shell": Context.FOLDERS,
    "Directory\\Background\\shell": Context.FOLDER_BACKGROUND,
    "Drive\\shell": Context.DRIVES,
}

#: Additional contexts an ``AllFilesystemObjects`` registration affects.
EXTRA_CONTEXTS = {"AllFilesystemObjects": [Context.FILES, Context.FOLDERS]}

#: Known-folder CLSIDs whose right-click menu is the navigation pane's.
NAVIGATION_PANE_CLSIDS: dict[str, str] = {
    "{20D04FE0-3AEA-1069-A2D8-08002B30309D}": "This PC",
    "{F02C1A0D-BE21-4350-88B0-7367FC96EF3C}": "Network",
    "{679F85CB-0220-4080-B29B-5540CC05AAB6}": "Home",
    "{645FF040-5081-101B-9F08-00AA002F954E}": "Recycle Bin",
    "{031E4825-7B94-4DC3-B131-E946B44C8D67}": "Libraries",
    "{26EE0668-A00A-44D7-9371-BEB064C98683}": "Control Panel",
}

HANDLER_SUFFIX = "\\shellex\\ContextMenuHandlers"


def handler_root(verb_rel: str) -> str:
    """``Directory\\shell`` → ``Directory\\shellex\\ContextMenuHandlers``.

    The handler list hangs off the *class*, not off its ``shell`` subkey. Appending
    the suffix to the verb root would scan ``Directory\\shell\\shellex\\...``, which
    exists nowhere — the first version of this scan found zero COM handlers on a
    machine full of them.
    """
    base = verb_rel[: -len("\\shell")] if verb_rel.lower().endswith("\\shell") else verb_rel
    return base + HANDLER_SUFFIX

#: Registry values whose presence means "do not show this verb".
DISABLING_VALUES = ("LegacyDisable",)

#: Values that mean "Windows dispatches this verb itself". A verb with one of these
#: has no ``command`` subkey and is *not* broken: the shell implementation (or the
#: delegate COM object) performs the action. Flagging these as broken would put a
#: dozen perfectly healthy native verbs in the "needs attention" list.
DISPATCH_VALUES = (
    "DelegateExecute",
    "ExplorerCommandHandler",
    "CommandStore",
    "CommandStateHandler",
    "SubCommands",
    "PackageId",
    "DesktopExplorerCommand",
)

#: Group keys declared by ``registry/spaces/devtools-space/bin/menu.manifest.json``.
#: A NAVIG-owned submenu root has no command of its own, so it is recognised by key.
NAVIG_MANIFEST_KEYS = frozenset(
    {"zcompress", "zcopystructure", "zdevtools", "zunlock"}
)

#: The submenus this manager owns. Anything beneath them is NAVIG's to change.
#:
#: Two roots, not one, because Windows caps a registry ``SubCommands`` cascade at
#: ``MENU_ITEM_CAP`` items: registering 25 and reading the real menu back shows 16.
#: NAVIG's toolbox is larger than that, so the categories split across two sibling
#: one-level menus — never a nested cascade (a two-level cascade deadlocked the
#: IContextMenu probe on the machine this was built on).
NAVIG_TOOLS_KEY = "NavigTools"
NAVIG_ACTIONS_KEY = "NavigActions"
NAVIG_SUBMENU_KEYS = (NAVIG_TOOLS_KEY, NAVIG_ACTIONS_KEY)
NAVIG_SUBMENU_LABELS = {
    NAVIG_TOOLS_KEY: "NAVIG Tools",
    NAVIG_ACTIONS_KEY: "NAVIG Actions",
}

#: Most items Windows actually renders from one registry cascade. Measured, not guessed:
#: 25 registered items produced a 16-item submenu in the IContextMenu probe.
MENU_ITEM_CAP = 16

#: Which submenu a catalogue category lives in. The mission order is open → edit →
#: convert → clipboard → git → network → dev → diagnostics → tweaks; the first three
#: fill ``NAVIG Tools``, the rest go to ``NAVIG Actions``.
MENU_ROOT_BY_CATEGORY: dict[str, str] = {
    "open": NAVIG_TOOLS_KEY,
    "edit": NAVIG_TOOLS_KEY,
    "convert": NAVIG_TOOLS_KEY,
    "clipboard": NAVIG_ACTIONS_KEY,
    "git": NAVIG_ACTIONS_KEY,
    "network": NAVIG_ACTIONS_KEY,
    "dev": NAVIG_ACTIONS_KEY,
    "diagnostics": NAVIG_ACTIONS_KEY,
    "tweaks": NAVIG_ACTIONS_KEY,
}


def menu_root(category: str) -> str:
    """The submenu key a category is registered under (defaults to Actions)."""
    return MENU_ROOT_BY_CATEGORY.get(category, NAVIG_ACTIONS_KEY)

#: Friendly owners for executables whose name is not self-explanatory. Keys are
#: lowercase basenames; anything absent falls back to the basename.
OWNER_NAMES: dict[str, str] = {
    "code.exe": "Visual Studio Code",
    "code - insiders.exe": "VS Code Insiders",
    "vslauncher.exe": "Visual Studio",
    "git-gui.exe": "Git",
    "git-bash.exe": "Git",
    "bash.exe": "Git Bash",
    "git.exe": "Git",
    "warp.exe": "Warp",
    "vlc.exe": "VLC",
    "windirstat.exe": "WinDirStat",
    "teracopy.exe": "TeraCopy",
    "bleachbit.exe": "BleachBit",
    "bleachbit_console.exe": "BleachBit",
    "ecmenu.exe": "Easy Context Menu",
    "pwsh.exe": "PowerShell",
    "powershell.exe": "Windows PowerShell",
    "cmd.exe": "Command Prompt",
    "wsl.exe": "WSL",
    "wt.exe": "Windows Terminal",
    "typora.exe": "Typora",
    "sublime_text.exe": "Sublime Text",
    "filelocksmithcli.exe": "PowerToys File Locksmith",
    "explorer.exe": "Windows Explorer",
    "control.exe": "Windows",
    "fvewiz.dll": "BitLocker",
    "bdeunlock.exe": "BitLocker",
    "bdechangepin.exe": "BitLocker",
    "bitlockerwizard.exe": "BitLocker",
    "compmgmtlauncher.exe": "Computer Management",
    "shel32.dll": "Windows",
}

#: Labels/commands that touch user data irreversibly. Used only to *raise* the
#: reported risk; nothing in the manager refuses an entry because of it.
DESTRUCTIVE_HINTS = (
    "delete",
    "shred",
    "destruct",
    "wipe",
    "format",
    "erase",
    "bleachbit",
    "unlock",
)

#: Directories that identify an OS-provided (native) command.
NATIVE_PREFIXES = ("%systemroot%", "c:\\windows\\", "c:\\program files\\windows defender")


@dataclass
class Inventory:
    """The result of one audit."""

    entries: list[Entry] = field(default_factory=list)
    blocked: list[dict[str, str]] = field(default_factory=list)
    packaged: list[dict[str, Any]] = field(default_factory=list)
    associations: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    generated_at: str = ""
    platform: str = ""
    written: bool = False

    @property
    def stats(self) -> dict[str, int]:
        total = len(self.entries)
        return {
            "total": total,
            "active": sum(1 for e in self.entries if e.enabled),
            "hidden": sum(1 for e in self.entries if not e.enabled),
            "broken": sum(1 for e in self.entries if e.functioning is False),
            "duplicated": sum(1 for e in self.entries if e.duplicated_with),
            "navig_owned": sum(1 for e in self.entries if e.navig_owned),
            "editable": sum(1 for e in self.entries if e.editable),
            "machine_wide": sum(1 for e in self.entries if e.machine_wide),
        }

    @property
    def notes(self) -> list[str]:
        return [
            "COM handlers draw their own items: enumeration shows the handler, not "
            "the commands it contributes.",
            "Packaged (MSIX) extensions are listed per package; their target context "
            "lives in the package manifest, not in the registry.",
            "`AppliesTo` filters and shell policy can hide a registered verb; the "
            "registry state is necessary but not sufficient to predict the menu.",
            "Nothing in this inventory writes, executes, or loads a shell extension.",
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "platform": self.platform,
            "stats": self.stats,
            "contexts": {c.value: CONTEXT_LABELS[c] for c in Context},
            "entries": [e.to_dict() for e in self.entries],
            "blocked": self.blocked,
            "packaged": self.packaged,
            "associations": self.associations,
            "warnings": self.warnings,
            "notes": self.notes,
        }


# ─── Helpers ─────────────────────────────────────────────────────────────────


def entry_id(hive: str, view: str, path: str) -> str:
    """A stable, readable identifier: ``HKLM|Directory/shell/git_gui``.

    Stable across runs (so a saved profile keeps matching), readable in a CLI, and
    unique: the view is appended only when the same path exists in both views.
    """
    slug = path[len(CLASSES_ROOT) + 1 :] if path.startswith(CLASSES_ROOT + "\\") else path
    return f"{hive}|{slug.replace(chr(92), '/')}" + ("" if view == "64" else f"@{view}")


def owner_for(exe: str, clsid: str = "", package: str = "") -> str:
    if package:
        return package.split("_")[0]
    if exe:
        base = os.path.basename(exe).lower()
        if base in OWNER_NAMES:
            return OWNER_NAMES[base]
        stem = os.path.splitext(base)[0]
        return stem.capitalize() if stem else ""
    if clsid:
        return f"COM {clsid}"
    return ""


def _risk_for(entry: Entry) -> Risk:
    label = (entry.label or "").lower()
    cmd = (entry.command or "").lower()
    haystack = label + " " + cmd
    if entry.duplicated_with or entry.functioning is False:
        return Risk.LOW
    if any(h in haystack for h in DESTRUCTIVE_HINTS):
        return Risk.HIGH
    if entry.native and entry.context in (Context.DRIVES, Context.NAVIGATION_PANE):
        return Risk.HIGH
    if "defender" in haystack or "bitlocker" in haystack or "bde" in cmd:
        return Risk.HIGH
    if entry.native:
        return Risk.MEDIUM
    return Risk.MEDIUM


def _is_native(exe: str, command: str, label: str) -> bool:
    probe = f"{exe} {expand_env(command)}".lower()
    if any(probe.startswith(prefix) or f" {prefix}" in probe for prefix in NATIVE_PREFIXES):
        return True
    return label.startswith("@")  # an MUI resource reference is always an OS verb


def _is_navig_owned(command: str, label: str, key_path: str, key_name: str = "") -> bool:
    """Whether NAVIG (not a vendor) registered this verb.

    Two signals: the command runs NAVIG's own engine under ``%LOCALAPPDATA%\\Navig``,
    or the key is one of the groups declared in the devtools-space menu manifest.
    Recognising the manifest keys matters because a submenu root has no command of
    its own — the value lives on each child.
    """
    cmd = (command or "").lower()
    if "\\navig\\devtools\\" in cmd or ("devtools.ps1" in cmd and "\\navig\\" in cmd):
        return True
    if "\\appdata\\local\\navig\\" in cmd:
        return True
    if f"\\{NAVIG_TOOLS_KEY.lower()}".replace("\\", "\\") in key_path.lower():
        return True
    return key_name.lower() in NAVIG_MANIFEST_KEYS


def _subtree(backend: RegistryBackend, ref: RegistryRef, depth: int = 0) -> list[dict[str, Any]]:
    """Nested children of a submenu, for inspection (never for mutation)."""
    if depth > 2:
        return []
    out: list[dict[str, Any]] = []
    for child in backend.list_subkeys(ref):
        if child.lower() == "command":
            continue
        child_ref = ref.child(child)
        values = backend.list_values(child_ref)
        label = _label_of(values)
        command = _default_of(backend.list_values(child_ref.child("command")))
        out.append(
            {
                "key": child,
                "label": label,
                "command": command,
                "children": _subtree(backend, child_ref, depth + 1),
            }
        )
    return out


def _default_of(values: dict) -> str:
    state = values.get("")
    return str(state.data) if state and state.exists else ""


def _label_of(values: dict) -> str:
    """Display label: ``MUIVerb`` wins over the default value (Windows' rule)."""
    mui = values.get("MUIVerb")
    if mui and mui.exists and mui.data:
        return str(mui.data)
    return _default_of(values)


def display_label(raw: str) -> str:
    """Turn an MUI resource reference into the text Explorer shows."""
    if not raw or not raw.startswith("@"):
        return raw
    return resolve_indirect_string(raw) or raw


# ─── The scan ────────────────────────────────────────────────────────────────


def _scan_verbs(
    backend: RegistryBackend,
    hive: str,
    rel: str,
    context: Context,
    view: str,
    entries: list[Entry],
    blocked: set[str],
) -> None:
    key_ref = RegistryRef(hive, f"{CLASSES_ROOT}\\{rel}", view)
    for name in backend.list_subkeys(key_ref):
        verb_ref = key_ref.child(name)
        values = backend.list_values(verb_ref)
        if not values:
            continue
        raw_label = _label_of(values)
        # Which registry value the label came from decides where a per-user rename
        # must be written: MUIVerb wins over the default value at render time, so
        # shadowing the default would leave the old label visible.
        label_source = "MUIVerb" if (values.get("MUIVerb") and values["MUIVerb"].exists) else ""
        label = display_label(raw_label)
        command = _default_of(backend.list_values(verb_ref.child("command")))
        handler_value = values.get("ExplorerCommandHandler")
        clsid = str(handler_value.data) if handler_value and handler_value.exists else ""
        disabled_here = any(
            (values.get(v) and values[v].exists) for v in DISABLING_VALUES
        )
        shadow_ref = RegistryRef("HKCU", verb_ref.path, view)
        shadowed = hive == "HKLM" and backend.key_exists(shadow_ref)
        disabled_in_override = False
        if shadowed:
            shadow = backend.list_values(shadow_ref)
            if shadow:
                merged = {**values, **shadow}
                label = display_label(_label_of(merged))
                if shadow.get("MUIVerb") and shadow["MUIVerb"].exists:
                    label_source = "MUIVerb"
                disabled_in_override = any(
                    (shadow.get(v) and shadow[v].exists) for v in DISABLING_VALUES
                )
        disabled = disabled_here or disabled_in_override
        # *Where* the disable lives decides whether it can be undone per-user: our own
        # HKCU override can be deleted again, a LegacyDisable written into HKLM cannot.
        if hive == "HKLM" and disabled_here:
            disabled_source = "machine"
        elif disabled:
            disabled_source = "override"
        else:
            disabled_source = ""
        if not label:
            # Fall back to the key name *after* the override merge. A vendor verb whose
            # label lives nowhere but its key name (`Edit with Sublime Text`) loses that
            # name the moment NAVIG adds a LegacyDisable-only override for it — and a
            # blank label stops every later `label:` match from finding it.
            label = name
        exe = command_executable(command) if command else ""
        exists = path_exists(exe) if exe else None
        if _is_pure_override(backend, verb_ref, command, clsid, values):
            # An HKCU key that carries nothing but a label/LegacyDisable over an HKLM
            # registration (*this manager's own override*) is not a second menu item.
            # Counting it would double every shadowed entry and make "hidden" climb
            # by one for each thing hidden.
            continue
        entry = Entry(
            id=entry_id(hive, view, verb_ref.path),
            label=label,
            context=context,
            ref=verb_ref,
            handler=HandlerKind.VERB,
            owner=owner_for(exe, clsid),
            command=command,
            exe=exe,
            clsid=clsid,
            enabled=not disabled,
            disabled_by="legacy-disable" if disabled else "",
            functioning=exists,
            machine_wide=hive == "HKLM",
            shadowed_by=shadow_ref.display if shadowed else "",
            multi_select=_multi_select(values),
            extra=_extra_for(rel),
        )
        entry.native = _is_native(exe, command, label)
        entry.navig_owned = _is_navig_owned(command, label, verb_ref.path, name)
        entry.extra["dispatch"] = _dispatch_kind(values)
        if disabled_source:
            entry.extra["disabled_source"] = disabled_source
        if label_source:
            entry.extra["label_source"] = label_source
        if raw_label and raw_label != label:
            entry.extra["label_raw"] = raw_label
        if names_children(values):
            entry.extra["children"] = _subtree(backend, verb_ref)
            entry.extra["submenu"] = True
        entry.capabilities = _capabilities_for_verb(entry)
        entry.risk = _risk_for(entry)
        _diagnose(entry, blocked)
        entries.append(entry)


def _is_pure_override(
    backend: RegistryBackend,
    verb_ref: RegistryRef,
    command: str,
    clsid: str,
    values: dict,
) -> bool:
    """A per-user key that only overrides a machine-wide registration.

    It has no command of its own, no shell delegate, and an HKLM twin exists — so it
    contributes no menu item; it changes the one the HKLM key already contributes.
    The distinction matters for counting: without it, hiding N entries makes the
    inventory grow by N instead of showing N as hidden.
    """
    if verb_ref.hive != "HKCU":
        return False
    if command or clsid:
        return False
    if _dispatch_kind(values) != "none":
        return False
    if names_children(values):
        return False
    return backend.key_exists(RegistryRef("HKLM", verb_ref.path, verb_ref.view))


def names_children(values: dict) -> bool:
    """A submenu declares ``SubCommands`` (empty value) and a ``shell`` subtree."""
    sub = values.get("SubCommands")
    return bool(sub and sub.exists)


def _dispatch_kind(values: dict) -> str:
    """How this verb is dispatched: the first shell-delegate value present, else ``none``.

    The actual ``command`` lives in a ``command`` *subkey*, so it is not visible in
    ``values``; the caller combines this with the command string it already read.
    """
    for name in DISPATCH_VALUES:
        state = values.get(name)
        if state and state.exists:
            return name
    return "none"


def _multi_select(values: dict) -> bool:
    model = values.get("MultiSelectModel")
    if not model or not model.exists:
        return True
    return str(model.data).lower() != "single"


def _extra_for(rel: str) -> dict[str, Any]:
    """Per-entry extras: the class root and, for ``AllFilesystemObjects``, its contexts."""
    out: dict[str, Any] = {"class": rel.split("\\", 1)[0]}
    root = rel.split("\\", 1)[0]
    if root in EXTRA_CONTEXTS:
        out["contexts"] = [c.value for c in EXTRA_CONTEXTS[root]]
    return out


def _capabilities_for_verb(entry: Entry) -> list[Capability]:
    """Static verbs are label + visibility in the registry, so all three apply.

    ``SHOW`` is offered only where re-enabling is reachable per-user. The distinction is
    *where the disable lives*, not which hive the verb lives in: a ``LegacyDisable`` in
    HKLM cannot be removed from HKCU (presence cannot be shadowed away), but one that
    this manager wrote into the HKCU override can be deleted again — including for a
    machine-wide verb. Gating on ``machine_wide`` alone made ``unhide`` impossible for
    every entry the manager had just hidden.
    """
    caps = [Capability.HIDE, Capability.RENAME]
    if entry.enabled:
        return caps
    source = entry.extra.get("disabled_source")
    if source == "override":
        caps.append(Capability.SHOW)
    elif source is None and not entry.machine_wide:
        # Defensive: an entry disabled by a mechanism we did not classify.
        caps.append(Capability.SHOW)
    return caps


def _diagnose(entry: Entry, blocked: set[str]) -> None:
    if entry.functioning is False:
        entry.problems.append(
            f"target not found: {entry.exe}" if entry.exe else "command resolves to nothing"
        )
    if (
        entry.handler is HandlerKind.VERB
        and not entry.command
        and not entry.clsid
        and entry.extra.get("dispatch") == "none"
    ):
        # A verb with no command, no delegate and no submenu is resolved by Explorer
        # itself: `explore`, `removeproperties`, `ModernProperties`, the Work Folders
        # launch, `UpdateEncryptionSettings`. They are what Windows ships, not damage.
        # Vendor verbs always carry a command — when theirs breaks, the command still
        # exists and points nowhere, which `functioning` reports honestly instead.
        entry.extra["dispatch"] = "shell"
    if entry.clsid and entry.clsid.upper() in blocked:
        entry.problems.append("blocked by the per-user Shell Extensions block list")


def _scan_handlers(
    backend: RegistryBackend,
    hive: str,
    rel: str,
    context: Context,
    view: str,
    entries: list[Entry],
    blocked: set[str],
) -> None:
    key_ref = RegistryRef(hive, f"{CLASSES_ROOT}\\{rel}", view)
    for name in backend.list_subkeys(key_ref):
        handler_ref = key_ref.child(name)
        values = backend.list_values(handler_ref)
        clsid = _default_of(values)
        if not clsid and _looks_like_clsid(name):
            # Windows also accepts the CLSID as the *key name* with no value — a
            # documented legacy form. Treating those as dead registrations would
            # have reported a dozen healthy shell extensions as broken.
            clsid = name
        if not clsid:
            # A handler key with no CLSID is a registration Windows ignores; it is
            # evidence of an uninstall that did not clean up, which is worth saying.
            entries.append(
                Entry(
                    id=entry_id(hive, view, handler_ref.path),
                    label=name,
                    context=context,
                    ref=handler_ref,
                    handler=HandlerKind.COM_HANDLER,
                    owner="",
                    enabled=False,
                    disabled_by="empty-handler",
                    functioning=False,
                    problems=["handler key has no CLSID — ignored by Explorer"],
                    risk=Risk.LOW,
                    machine_wide=hive == "HKLM",
                    extra=_extra_for(rel[: -len(HANDLER_SUFFIX)]),
                )
            )
            continue
        inproc = backend.get_value(
            RegistryRef(hive, f"{CLASSES_ROOT}\\CLSID\\{clsid}\\InprocServer32", view)
        )
        server = str(inproc.data) if inproc.exists and inproc.data else ""
        exe_path = expand_env(server) if server else ""
        exists = path_exists(exe_path) if exe_path else None
        is_blocked = clsid.upper() in blocked
        entry = Entry(
            id=entry_id(hive, view, handler_ref.path),
            label=name,
            context=context,
            ref=handler_ref,
            handler=HandlerKind.COM_HANDLER,
            owner=owner_for(exe_path, clsid),
            clsid=clsid,
            exe=exe_path,
            enabled=not is_blocked,
            disabled_by="blocked" if is_blocked else "",
            functioning=exists,
            machine_wide=hive == "HKLM",
            capabilities=_capabilities_for_handler(is_blocked),
            extra={**_extra_for(rel[: -len(HANDLER_SUFFIX)]), "inproc_server": server},
        )
        entry.native = _is_native(exe_path, server, "")
        entry.risk = _risk_for(entry)
        _diagnose(entry, blocked)
        entries.append(entry)


def _capabilities_for_handler(blocked: bool) -> list[Capability]:
    """COM handlers: visibility only, through the per-user block list.

    The block list is keyed by CLSID, so it hides *the handler*, not one item the
    handler draws. Renaming is impossible: the label is built by the DLL at run
    time and there is no registry value to shadow.
    """
    return [Capability.SHOW] if blocked else [Capability.HIDE]


def _looks_like_clsid(name: str) -> bool:
    """``{XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX}`` — the handler key-name form."""
    core = name.strip("{}")
    if len(core) != 36:
        return False
    groups = core.split("-")
    if [len(part) for part in groups] != [8, 4, 4, 4, 12]:
        return False
    return all(all(ch in "0123456789abcdefABCDEF" for ch in part) for part in groups)


def _scan_navigation_pane(
    backend: RegistryBackend, hive: str, view: str, entries: list[Entry], blocked: set[str]
) -> None:
    for clsid, friendly in NAVIGATION_PANE_CLSIDS.items():
        rel = f"{CLASSES_ROOT}\\CLSID\\{clsid}\\shell"
        if not backend.key_exists(RegistryRef(hive, rel, view)):
            continue
        _scan_verbs(backend, hive, rel, Context.NAVIGATION_PANE, view, entries, blocked)
        for entry in entries:
            if entry.ref.path.startswith(rel + "\\"):
                entry.extra.setdefault("navigation_pane_item", friendly)


def read_blocked(backend: RegistryBackend) -> tuple[set[str], list[dict[str, str]]]:
    """The per-user and machine Shell Extensions block lists, as CLSIDs.

    ``HKCU`` is honoured by Explorer and needs no elevation, which is why the
    manager's own "hide a COM handler" writes there and never to ``HKLM``.
    """
    values: list[dict[str, str]] = []
    blocked: set[str] = set()
    for hive in ("HKCU", "HKLM"):
        ref = RegistryRef(hive, r"Software\Microsoft\Windows\CurrentVersion\Shell Extensions\Blocked")
        for name, state in backend.list_values(ref).items():
            if not state.exists:
                continue
            blocked.add(name.upper())
            values.append({"hive": hive, "clsid": name, "name": str(state.data or "")})
    return blocked, values


def _scan_associations(backend: RegistryBackend, entries: list[Entry]) -> list[dict[str, str]]:
    """UserChoice ProgIDs → their shell verbs, so per-file-type menu items appear.

    Only the *chosen* ProgID per extension is scanned. Enumerating every ProgID on
    the machine would add thousands of entries that no menu ever shows.
    """
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    base = r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts"
    for hive, view in (("HKCU", "64"),):
        key_ref = RegistryRef(hive, base, view)
        for ext in backend.list_subkeys(key_ref):
            choice = backend.get_value(key_ref.child(ext).child("UserChoice"), "ProgId")
            progid = str(choice.data) if choice.exists and choice.data else ""
            if not progid or progid.lower() in seen:
                continue
            seen.add(progid.lower())
            out.append({"extension": ext, "progid": progid, "hive": hive})
    return out


def _scan_packaged(backend: RegistryBackend) -> list[dict[str, Any]]:
    """Packaged (MSIX) shell-extension classes, grouped by package.

    Listed per package on purpose: the per-class keys carry no display name and no
    target context, and inventing one for each of the ~200 classes on a normal
    machine would be worse than reporting the package once.
    """
    packages: dict[str, int] = {}
    for hive, view in (("HKLM", "64"), ("HKCU", "64")):
        root = RegistryRef(hive, f"{CLASSES_ROOT}\\PackagedCom\\Package", view)
        for package in backend.list_subkeys(root):
            classes = backend.list_subkeys(root.child(package).child("Class"))
            if classes:
                packages[f"{hive}:{package}"] = len(classes)
    return [
        {"package": name.split(":", 1)[1], "hive": name.split(":", 1)[0], "classes": count}
        for name, count in sorted(packages.items())
    ]


def label_core(label: str) -> str:
    """The label without a dot-suffixed variant (``TeraCopy.Folder`` → ``teracopy``).

    Vendors that register one entry per class frequently emit ``<App>`` and
    ``<App>.Folder`` with the *same* handler. Both appear in the menu, which is the
    duplicate the operator sees; the suffix is a registry artefact, not a different
    command.
    """
    core = label.split(".", 1)[0]
    return core.replace("&", "").strip().lower()


def count_duplicates(entries: list[Entry]) -> None:
    """Mark genuinely duplicated commands.

    Two registrations are duplicates only when they sit in the same class and context
    *and* would produce the same action (same command, or same CLSID) while showing the
    same label (or a dot-suffixed variant of it). The same label in two contexts
    (``Unlock File`` for files and for folders) and the same command under two different
    classes are context-specific registrations, not duplicates — reporting those as
    duplicates is how a manager talks its user into deleting something they needed.

    OS-provided verbs are excluded. ``Folder\\shell\\open`` exists in *both* hives
    because that is how Windows ships it; calling it a duplicate would invite the user
    to hide the shell's own open verb, and Windows already resolves the pair by hive
    precedence. What this looks for is a vendor registering the same menu item twice.
    """
    by_key: dict[tuple[str, str, str, str], list[Entry]] = {}
    for entry in entries:
        if not entry.command and not entry.clsid:
            continue
        if entry.native:
            continue
        action = (entry.command or entry.clsid).strip().lower()
        # The *class root* is part of the identity: `Directory\shellex\7-Zip` and
        # `Folder\shellex\7-Zip` both map to the FOLDERS context but are two
        # registrations for two different selection classes, not a duplicate pair.
        key = (entry.extra.get("class", ""), entry.context.value, label_core(entry.label), action)
        by_key.setdefault(key, []).append(entry)
    for group in by_key.values():
        if len(group) < 2:
            continue
        for entry in group:
            others = [e.id for e in group if e.id != entry.id]
            entry.duplicated_with.extend(others)
            if not entry.enabled:
                continue
            entry.risk = Risk.LOW


def audit(backend: RegistryBackend | None = None) -> Inventory:
    """Enumerate every context-menu registration this machine has.

    Read-only by construction: the only backend calls used are ``list_*``/``get_value``.
    """
    backend = backend or default_backend()
    inventory = Inventory(
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        platform=os.name,
    )
    blocked, blocked_rows = read_blocked(backend)
    inventory.blocked = blocked_rows

    for hive in ("HKCU", "HKLM"):
        for view in ("64", "32"):
            for rel, context in VERB_ROOTS.items():
                _scan_verbs(backend, hive, rel, context, view, inventory.entries, blocked)
                _scan_handlers(
                    backend,
                    hive,
                    handler_root(rel),
                    context,
                    view,
                    inventory.entries,
                    blocked,
                )
            _scan_navigation_pane(backend, hive, view, inventory.entries, blocked)

    inventory.packaged = _scan_packaged(backend)
    inventory.associations = _scan_associations(backend, inventory.entries)

    _merge_views(inventory.entries)
    count_duplicates(inventory.entries)
    inventory.entries.sort(key=lambda e: (e.context.value, e.label.lower(), e.id))
    from navig.platform import capabilities  # noqa: PLC0415

    if not capabilities.is_windows():
        inventory.warnings.append("not running on Windows: the registry inventory is empty")
    return inventory


def _merge_views(entries: list[Entry]) -> None:
    """Collapse the same key seen in both registry views into one visible entry.

    Windows keeps separate 32- and 64-bit class views. A verb registered in both
    (most 64-bit installers do) is one menu item, and listing it twice would
    double every count in the header. The 32-bit twin is kept only when the 64-bit
    view has no equivalent key, and is annotated so a later edit targets the right
    view.
    """
    from navig.contextmenu.model import Entry as _Entry  # local alias for clarity

    by_key: dict[tuple[str, str], list[_Entry]] = {}
    for entry in entries:
        by_key.setdefault((entry.ref.hive, entry.ref.path), []).append(entry)
    keep: list[Entry] = []
    for group in by_key.values():
        if len(group) == 1:
            keep.append(group[0])
            continue
        group.sort(key=lambda e: e.ref.view)  # "32" < "64" → 64 seen last
        survivor = next((e for e in group if e.ref.view == "64"), group[0])
        others = [e for e in group if e is not survivor]
        if any(e.command == survivor.command and e.label == survivor.label for e in others):
            survivor.extra["also_registered_in_views"] = sorted({e.ref.view for e in others})
            keep.append(survivor)
        else:
            keep.extend(group)
    entries[:] = keep


# ─── Lookup ──────────────────────────────────────────────────────────────────


def find_entry(entries: list[Entry], selector: str) -> Entry | None:
    """Resolve a selector to one entry: exact id, then unique label/id substring."""
    if not selector:
        return None
    for entry in entries:
        if entry.id == selector:
            return entry
    lowered = selector.strip().lower().replace("&", "")
    matches = [
        e
        for e in entries
        if lowered in e.label.lower().replace("&", "") or lowered in e.id.lower()
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        exact = [e for e in matches if e.label.lower().replace("&", "") == lowered]
        if len(exact) == 1:
            return exact[0]
        raise LookupError(
            f"'{selector}' matches {len(matches)} entries: "
            + ", ".join(e.id for e in matches[:6])
        )
    return None
