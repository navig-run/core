"""Profiles: declarative context-menu policy, resolved against a live inventory.

A profile is **data**, never a script. Each entry in it is an :class:`Intent` —
"hide the verb whose label is *Open Git GUI here*", "rename the BleachBit verb to
*Destruct (BleachBit)*" — and resolution turns intents into operations against the
entries that actually exist on this machine.

That indirection is the whole safety story: a profile written on one machine
cannot describe a registry path that does not exist on another, because intents
name *what* they mean, not *where* it lives. Resolution reports every intent that
matched nothing, so a stale profile says so instead of silently doing half its job.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from navig.contextmenu.inventory import (
    MENU_ITEM_CAP,
    NAVIG_SUBMENU_LABELS,
    NAVIG_TOOLS_KEY,
    Inventory,
    menu_root,
)
from navig.contextmenu.model import (
    Capability,
    Context,
    Entry,
    HandlerKind,
    Operation,
    OpKind,
    label_matches,
)


@dataclass(frozen=True)
class Intent:
    """One declarative statement about one command.

    ``match`` forms, in order of specificity:

    ``id:HKLM|Directory/shell/git_gui``   exact stable entry id
    ``cmd:bleachbit.exe --context-menu``  substring of the command line
    ``label:Open Git GUI here``           substring of the label (``&`` ignored)

    ``exact`` narrows a ``label:`` match to the whole label. ``keep`` intents set
    it: protection must not be broader than it looks, or ``keep TeraCopy`` would
    also protect ``TeraCopy.Folder`` — the duplicate the profile exists to remove.
    """

    action: str  # "keep" | "hide" | "rename"
    match: str
    label: str = ""
    contexts: tuple[Context, ...] = ()
    note: str = ""
    exact: bool = False

    def matches(self, entry: Entry) -> bool:
        if self.contexts and entry.context not in self.contexts:
            return False
        needle = self.match
        if needle.startswith("id:"):
            return entry.id == needle[3:]
        if needle.startswith("cmd:"):
            return needle[4:].strip().lower() in (entry.command or "").lower()
        text = needle[6:] if needle.startswith("label:") else needle
        if self.exact:
            return _norm_label(entry.label) == _norm_label(text)
        return label_matches(entry.label, text)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "match": self.match,
            "label": self.label,
            "contexts": [c.value for c in self.contexts],
            "exact": self.exact,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Intent:
        contexts = tuple(Context(c) for c in payload.get("contexts") or [])
        return cls(
            action=str(payload.get("action", "keep")),
            match=str(payload.get("match", "")),
            label=str(payload.get("label", "")),
            contexts=contexts,
            note=str(payload.get("note", "")),
            exact=bool(payload.get("exact")),
        )


def _norm_label(text: str) -> str:
    return text.replace("&", "").strip().lower()


@dataclass(frozen=True)
class ToolItem:
    """One command inside a NAVIG-owned submenu.

    ``command`` may contain ``{TARGET}``, replaced with ``%1`` (a selected item) or
    ``%V`` (the folder background) depending on the context being registered. The
    commands below are either lifted verbatim from an existing vendor registration
    or call an installed program with its documented arguments — never invented.
    """

    key: str
    label: str
    command: str
    contexts: tuple[Context, ...] = (Context.FILES, Context.FOLDERS, Context.FOLDER_BACKGROUND)
    icon: str = ""
    #: Paths that must exist for the item to be registered; empty = no probe.
    requires: tuple[str, ...] = ()
    #: Copy the command from an existing entry (id or ``label:`` selector). When
    #: set, ``command`` is ignored and the vendor's own command string is reused.
    reuse: str = ""
    #: ``True`` when the action needs elevation to *run* (not to register).
    elevates: bool = False
    #: The catalogue row this item came from (``vendor.vscode``, ``devtools.unzip`` …).
    #: Empty for items a custom profile declares itself.
    tool_id: str = ""
    note: str = ""


@dataclass(frozen=True)
class ToolGroup:
    key: str
    label: str
    icon: str
    items: tuple[ToolItem, ...]
    note: str = ""
    #: Which NAVIG submenu the group registers under (``NavigTools`` / ``NavigActions``).
    root: str = NAVIG_TOOLS_KEY


@dataclass
class Profile:
    """A named set of intents plus an optional NAVIG-owned menu layout."""

    id: str
    label: str
    description: str
    intents: list[Intent] = field(default_factory=list)
    tools: list[ToolGroup] = field(default_factory=list)
    builtin: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "builtin": self.builtin,
            "intents": [i.to_dict() for i in self.intents],
            "tools": [
                {
                    "key": g.key,
                    "label": g.label,
                    "icon": g.icon,
                    "note": g.note,
                    "root": g.root,
                    "items": [
                        {
                            "key": i.key,
                            "label": i.label,
                            "command": i.command,
                            "reuse": i.reuse,
                            "contexts": [c.value for c in i.contexts],
                            "requires": list(i.requires),
                            "elevates": i.elevates,
                            "note": i.note,
                        }
                        for i in g.items
                    ],
                }
                for g in self.tools
            ],
        }


# ─── The NAVIG-owned menu layout ────────────────────────────────────────────
#
# Registered under HKCU\Software\Classes\<class>\shell\NavigTools and …\NavigActions. The
# layout is the generated catalogue (:mod:`navig.contextmenu.tool_catalog`) — one row per
# tool, ordered by category, with a per-program probe before anything is written.
# Per-item on/off is a store override (``tools.json``), so hiding one tool never means
# editing a profile.
#
# Every item is a direct child of one of the two roots. The category orders the registry
# keys (so related actions stay adjacent) but never appears in a label: the menu reads as
# actions, not as a taxonomy. Two sibling roots, not one, because Windows renders at most
# ``MENU_ITEM_CAP`` (16) items from a registry cascade — measured, see
# :data:`navig.contextmenu.inventory.MENU_ITEM_CAP` — and not nested, because a two-level
# ``SubCommands`` cascade deadlocked the IContextMenu probe on this machine.

_CONTEXT_BY_NAME: dict[str, Context] = {
    "files": Context.FILES,
    "folders": Context.FOLDERS,
    "folder_background": Context.FOLDER_BACKGROUND,
}


def _catalog_groups(overrides: dict[str, Any] | None = None) -> list[ToolGroup]:
    """The catalogue resolved into menu groups, in catalogue order.

    The group key carries the category rank, which is what sorts each flat submenu:
    ``01_Open_010_vscode`` … ``08_Diagnostics_010_unlock``. A category is only a group
    here — it is not a second menu level, and it belongs to exactly one NAVIG root.
    """
    from navig.contextmenu import tool_catalog  # noqa: PLC0415  (data module, no cycle)

    enabled = set(overrides.get("enabled") or []) if overrides else set()
    disabled = set(overrides.get("disabled") or []) if overrides else set()
    groups: list[ToolGroup] = []
    for rank, (category, label) in enumerate(tool_catalog.CATEGORIES, start=1):
        items: list[ToolItem] = []
        for tool in tool_catalog.CATALOG:
            if tool.palette_only or tool.category != category:
                continue
            if tool.id in disabled:
                continue
            if not tool.default and tool.id not in enabled:
                continue
            items.append(
                ToolItem(
                    key=f"{tool.order:03d}_{tool.slug}",
                    label=tool.label,
                    command=tool.command,
                    contexts=tuple(_CONTEXT_BY_NAME[name] for name in tool.contexts),
                    icon=tool.icon,
                    requires=tool.requires,
                    reuse=tool.reuse,
                    elevates=tool.elevates,
                    note=tool.note,
                    tool_id=tool.id,
                )
            )
        if items:
            groups.append(
                ToolGroup(
                    key=f"{rank:02d}_{label}",
                    label=label,
                    icon="",
                    items=tuple(items),
                    note="Catalogue category - the menu itself stays one level.",
                    root=menu_root(category),
                )
            )
    return groups


# ─── Built-in profiles ───────────────────────────────────────────────────────


def _developer_optimized(overrides: dict[str, Any] | None = None) -> Profile:
    primary = (Context.FILES, Context.FOLDERS, Context.FOLDER_BACKGROUND)
    intents: list[Intent] = [
        # --- kept on purpose (exact labels, so protection is never broader than it
        # looks — a substring "keep TeraCopy" would also protect TeraCopy.Folder) ---
        Intent("keep", "label:Permanently Delete", exact=True, note="Kept: bypasses the Recycle Bin."),
        Intent(
            "hide",
            "id:HKLM|*/shellex/ContextMenuHandlers/ContextMenuHandlerFilmora",
            note="Noise: a video editor offering itself on image files.",
        ),
        Intent(
            "hide",
            "id:HKLM|*/shellex/ContextMenuHandlers/PDFTools Context menu",
            note="Redundant: a second PDF handler beside the one we replace with `Edit PDF`.",
        ),
        Intent(
            "hide",
            "id:HKLM|*/shellex/ContextMenuHandlers/PDFXChange Editor Context menu",
            note="Replaced by the PDF category's `Edit PDF` (the handler's own label cannot be changed).",
        ),
        Intent("hide", "label:Compress", exact=True, note="Folded into NAVIG Tools › Compress; the root is hidden so one menu remains."),
        Intent("hide", "label:Copy Structure", exact=True, note="Folded into NAVIG Tools › Copy Structure (all five variants)."),
        Intent("hide", "label:DevTools", exact=True, note="Folded into NAVIG Tools › DevTools (eleven commands)."),
        Intent(
            "hide",
            "id:HKLM|Directory/Background/shell/Z002AAC",
            note=(
                "Easy Context Menu's own 'Tools' submenu (Reduce Memory, Copy IP). Both "
                "commands are folded into NAVIG Actions, so one menu remains where three "
                "used to be."
            ),
        ),
        Intent(
            "hide",
            "id:HKCU|AllFilesystemObjects/shellex/ContextMenuHandlers/FileLocksmithExt",
            note=(
                "PowerToys File Locksmith duplicates NAVIG's own Unlock File (Restart "
                "Manager) entry. Blocking the per-user CLSID removes one 'Unlock' item; "
                "the feature itself is still one click away under NAVIG Actions."
            ),
        ),
        Intent("keep", "label:Open with Code", exact=True, note="Kept: primary editor entry."),
        Intent("keep", "label:TeraCopy", exact=True, note="Kept: one TeraCopy entry remains."),
        Intent(
            "keep",
            "label:Open Command Prompt Here",
            exact=True,
            note="Kept: elevated console entry (Easy Context Menu).",
        ),
        # --- removed: broken ---
        Intent("hide", "label:Open Git GUI here", note="Broken: git-gui.exe path no longer exists."),
        Intent("hide", "label:Edit with Sublime Text", note="Broken: sublime_text.exe missing."),
        # --- removed: redundant / consolidated ---
        Intent(
            "hide",
            "label:Edit with Typora",
            note="Redundant: file association and Open with still resolve Typora.",
        ),
        Intent(
            "hide",
            "label:Open Git Bash here",
            note="Replaced by NAVIG Tools > Terminal > Git Bash (working install).",
        ),
        Intent("hide", "label:Add to VLC media player", note="Redundant with Open with."),
        Intent("hide", "label:Play with VLC media player", note="Redundant with Open with."),
        Intent("hide", "label:Open Warp in new window", note="Redundant with the new-tab entry."),
        Intent("hide", "label:Open Warp in new tab", note="Moved into NAVIG Tools > Terminal."),
        Intent("hide", "label:TeraCopy.Folder", note="Duplicate of the TeraCopy entry."),
        Intent("hide", "label:Open with Visual Studio", note="Moved into NAVIG Tools > Developer."),
        Intent(
            "hide",
            "label:WinDirStat",
            contexts=primary,
            note="Moved into NAVIG Tools > Files (kept in the drive menu).",
        ),
        Intent("hide", "label:Unlock File", note="Moved into NAVIG Tools > Files."),
        Intent("hide", "label:Copy Text Contents", note="Moved into NAVIG Tools > Files."),
        Intent(
            "hide",
            "label:Change Icon",
            contexts=(Context.FOLDERS,),
            note="Moved into NAVIG Tools > Files (kept in the drive menu).",
        ),
        # --- rename (label only, vendor command untouched) ---
        Intent(
            "rename",
            "id:HKLM|AllFilesystemObjects/shell/shred.bleachbit",
            label="Destruct (BleachBit)",
            note="Label only; BleachBit's --context-menu command is preserved.",
        ),
    ]
    return Profile(
        id="developer-optimized",
        label="Developer Optimized",
        description=(
            "Keeps the primary commands, one entry per working tool, Permanently Delete "
            "and Destruct (BleachBit); hides broken, duplicated and redundant launchers; "
            "consolidates the rest into NAVIG Tools."
        ),
        intents=intents,
        tools=_catalog_groups(overrides),
    )


def _windows_default() -> Profile:
    """The restore profile: every intent says "leave this alone".

    Its real work is done by rollback (restoring captured originals), not by
    mutation. Keeping it as a profile of no-ops is what lets the UI offer it in the
    same list without a second, divergent code path.
    """
    return Profile(
        id="windows-default",
        label="Windows Default",
        description=(
            "Managed registrations as Windows had them before NAVIG changed anything. "
            "Applying this profile restores the saved originals of every managed entry."
        ),
        intents=[],
    )


def _minimal(overrides: dict[str, Any] | None = None) -> Profile:
    return Profile(
        id="minimal",
        label="Minimal",
        description=(
            "A short menu: native Windows verbs only, with NAVIG Tools collapsed to "
            "Developer and Files. Nothing native is removed."
        ),
        intents=[
            Intent("hide", "label:Compress", note="Minimal: archive submenu not registered."),
            Intent("hide", "label:DevTools", note="Minimal: NAVIG developer submenu."),
            Intent("hide", "label:Copy Structure", note="Minimal."),
            Intent("hide", "label:Open Git GUI here"),
            Intent("hide", "label:Open Git Bash here"),
            Intent("hide", "label:Add to VLC media player"),
            Intent("hide", "label:Play with VLC media player"),
            Intent("hide", "label:Open Warp in new window"),
            Intent("rename", "id:HKLM|AllFilesystemObjects/shell/shred.bleachbit", label="Destruct (BleachBit)"),
        ],
        tools=[group for group in _catalog_groups(overrides) if group.label in {"Open", "Edit"}],
    )


def _builtin_profile(profile_id: str, overrides: dict[str, Any] | None) -> Profile:
    if profile_id == "developer-optimized":
        return _developer_optimized(overrides)
    if profile_id == "windows-default":
        return _windows_default()
    return _minimal(overrides)


BUILTIN_IDS = ("windows-default", "developer-optimized", "minimal")

#: Default snapshots, for listing and for tests. `navig system context-menu profile`
#: rebuilds a profile from the store so per-tool on/off overrides are honoured.
BUILTIN_PROFILES: dict[str, Profile] = {
    profile_id: _builtin_profile(profile_id, None) for profile_id in BUILTIN_IDS
}

DEFAULT_PROFILE = "developer-optimized"


def load_profile(profile_id: str, store: Any = None) -> Profile:
    """Look up a built-in, then a saved custom profile. Raises ``KeyError``."""
    if profile_id in BUILTIN_IDS:
        overrides = store.load_tool_overrides() if store is not None else None
        return _builtin_profile(profile_id, overrides)
    if store is not None:
        for profile in store.load_custom_profiles():
            if profile.id == profile_id:
                return profile
    raise KeyError(
        f"unknown profile '{profile_id}' (built-in: {', '.join(sorted(BUILTIN_IDS))})"
    )


def save_custom_profile(profile: Profile, store: Any) -> str:
    """Persist a custom profile under the manager's data directory."""
    if profile.id in BUILTIN_PROFILES:
        raise ValueError(f"'{profile.id}' is a built-in profile and cannot be overwritten")
    store.save_custom_profile(profile)
    return profile.id


# ─── Resolution ──────────────────────────────────────────────────────────────


@dataclass
class Resolution:
    """What a profile means for *this* machine."""

    profile: Profile
    operations: list[Operation] = field(default_factory=list)
    unmatched: list[Intent] = field(default_factory=list)

    @property
    def supported(self) -> list[Operation]:
        return [op for op in self.operations if op.supported]

    @property
    def skipped(self) -> list[Operation]:
        return [op for op in self.operations if not op.supported]

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile.to_dict(),
            "operations": [op.to_dict() for op in self.operations],
            "unmatched": [i.to_dict() for i in self.unmatched],
            "counts": {
                "operations": len(self.operations),
                "supported": len(self.supported),
                "skipped": len(self.skipped),
                "unmatched": len(self.unmatched),
            },
        }


def resolve(profile: Profile, inventory: Inventory) -> Resolution:
    """Turn a profile's intents into per-entry operations.

    Two passes, deliberately: **every** ``keep`` intent is evaluated first so a
    protection cannot depend on where it sits in the list relative to the rule that
    would otherwise remove the entry. A one-pass resolver makes "keep X" and
    "hide X-ish" order-dependent, which is exactly the class of bug that silently
    deletes someone's menu entry.
    """
    resolution = Resolution(profile=profile)
    protected: set[str] = set()

    for intent in profile.intents:
        if intent.action != "keep":
            continue
        hits = [e for e in inventory.entries if intent.matches(e)]
        if not hits:
            resolution.unmatched.append(intent)
            continue
        for entry in hits:
            if entry.id in protected:
                continue
            protected.add(entry.id)
            resolution.operations.append(
                Operation(
                    kind=OpKind.KEEP,
                    target=entry.id,
                    label=entry.label,
                    context=entry.context,
                    note=intent.note or "kept by profile",
                )
            )

    keep_notes = {op.target: op.note for op in resolution.operations}
    for intent in profile.intents:
        if intent.action == "keep":
            continue
        hits = [e for e in inventory.entries if intent.matches(e)]
        if not hits:
            if intent not in resolution.unmatched:
                resolution.unmatched.append(intent)
            continue
        for entry in hits:
            if entry.id in protected:
                if intent.action == "hide":
                    # Say so rather than dropping the intent silently: the profile
                    # author asked for both, and "kept" is the answer they need.
                    resolution.operations.append(
                        Operation(
                            kind=OpKind.KEEP,
                            target=entry.id,
                            label=entry.label,
                            context=entry.context,
                            supported=False,
                            reason="explicitly kept by another intent in this profile",
                            note=keep_notes.get(entry.id, ""),
                        )
                    )
                continue
            if intent.action == "hide":
                resolution.operations.append(_hide_op(entry, intent))
            elif intent.action == "rename":
                resolution.operations.append(_rename_op(entry, intent))
            elif intent.action == "show":
                resolution.operations.append(_show_op(entry, intent))
            else:
                raise ValueError(f"unknown intent action: {intent.action!r}")

    resolution.operations.extend(_tool_operations(profile, inventory))
    return resolution


def _hide_op(entry: Entry, intent: Intent) -> Operation:
    supported = Capability.HIDE in entry.capabilities
    reason = ""
    if not supported:
        if entry.handler is HandlerKind.PACKAGED:
            reason = "packaged extension: visibility is owned by its MSIX package"
        elif entry.handler is HandlerKind.COM_HANDLER and Capability.SHOW in entry.capabilities:
            reason = "already hidden by the per-user block list"
        else:
            reason = "this registration kind cannot be hidden per-user"
    return Operation(
        kind=OpKind.HIDE,
        target=entry.id,
        label=entry.label,
        context=entry.context,
        supported=supported,
        reason=reason,
        note=intent.note,
    )


def _rename_op(entry: Entry, intent: Intent) -> Operation:
    reason = ""
    if Capability.RENAME not in entry.capabilities:
        reason = "label is drawn by the handler, not stored in the registry"
    elif not intent.label:
        reason = "no new label given"
    return Operation(
        kind=OpKind.RENAME,
        target=entry.id,
        label=entry.label,
        new_label=intent.label,
        context=entry.context,
        supported=not reason,
        reason=reason,
        note=intent.note,
    )


def _show_op(entry: Entry, intent: Intent) -> Operation:
    supported = Capability.SHOW in entry.capabilities
    reason = "" if supported else "this registration cannot be re-enabled per-user"
    return Operation(
        kind=OpKind.SHOW,
        target=entry.id,
        label=entry.label,
        context=entry.context,
        supported=supported,
        reason=reason,
        note=intent.note,
    )


def _find_reuse(inventory: Inventory, selector: str, context: Context) -> Entry | None:
    """The entry a ``reuse`` item borrows its command from, in one context.

    Context matters: the Visual Studio registration carries a different command
    line for the folder menu and the folder background, and copying the wrong one
    would launch it with a placeholder the context never fills.

    The label is compared with ``&`` stripped *and* against the raw registry value,
    so a reused command still resolves when its label is an MUI reference this
    process could not resolve into text.
    """
    needle = selector.split(":", 1)[-1].strip().lower().replace("&", "")
    candidates = [
        e
        for e in inventory.entries
        if e.command
        and (
            needle in e.label.lower().replace("&", "")
            or needle in str(e.extra.get("label_raw", "")).lower().replace("&", "")
            or needle in e.id.lower()
        )
    ]
    for entry in candidates:
        if entry.context is context:
            return entry
    for entry in candidates:
        if context.value in (entry.extra.get("contexts") or []):
            return entry
    return None


def _tool_operations(profile: Profile, inventory: Inventory) -> list[Operation]:
    """One ``REGISTER`` operation per (item, context), or a skip with a reason.

    Splitting per context is deliberate: the same item needs its own key under
    ``*``, ``Directory`` and ``Directory\\Background``, and each one fills a
    different placeholder (``%1`` for a selected item, ``%V`` for the background).

    Windows renders at most :data:`MENU_ITEM_CAP` items from one registry cascade, so
    each ``(root, context)`` pair is capped here — in catalogue order, so the trim is
    deterministic — and the overflow is reported as a skipped operation with the reason
    stated. Nothing disappears silently: `tools --json` shows the state.
    """
    from navig.contextmenu.registry import expand_env, path_exists
    ops: list[Operation] = []
    used: dict[tuple[str, Context], int] = {}
    for group in profile.tools:
        root_key = group.root or NAVIG_TOOLS_KEY
        for item in group.items:
            missing = ""
            for required in item.requires:
                if path_exists(expand_env(required)) is False:
                    missing = f"required program is not installed: {required}"
                    break
            for context in item.contexts:
                # One cascade level, not two. A `SubCommands` submenu whose children are
                # themselves submenus is a shape nothing on this machine ships and nothing
                # in the shell documentation guarantees; the single-level cascade is
                # proven (Explorer's own `Send to`, the devtools menu). The group orders
                # the keys (so related commands stay adjacent) but is NOT part of the
                # label: a menu should read as actions, not as a taxonomy.
                key = f"{group.key}_{item.key}"
                target = f"{root_key}/{key}@{context.value}"
                op = Operation(
                    kind=OpKind.REGISTER,
                    target=target,
                    label=item.label,
                    context=context,
                    note=item.note,
                    elevates=item.elevates,
                    payload={
                        "item": key,
                        "icon": expand_env(item.icon),
                        "contexts": [c.value for c in item.contexts],
                        "root": root_key,
                        "tool_id": item.tool_id,
                    },
                )
                slot = (root_key, context)
                over_limit = used.get(slot, 0) >= MENU_ITEM_CAP
                if over_limit:
                    op.supported = False
                    op.reason = (
                        f"menu limit: Windows renders at most {MENU_ITEM_CAP} items "
                        f"from one {NAVIG_SUBMENU_LABELS.get(root_key, root_key)} cascade"
                    )
                elif missing:
                    op.supported = False
                    op.reason = missing
                elif item.reuse:
                    source = _find_reuse(inventory, item.reuse, context)
                    if source is None or not source.command:
                        op.supported = False
                        op.reason = (
                            f"no existing registration to reuse in this context ({item.reuse})"
                        )
                    else:
                        op.payload["command"] = source.command
                        op.note = (
                            (op.note + " " if op.note else "") + f"reuses {source.id}"
                        )
                else:
                    # Expand `%USERNAME%`-style tokens now, so the registry holds the
                    # exact path that was probed. Leaving a variable in a command that
                    # launches an interpreter is a silent failure mode: the probe can
                    # pass while the shipped command resolves somewhere else.
                    command = fill_target(item.command, context)
                    if "{NAVIG}" in command:
                        from navig.contextmenu.toolkit import navig_launcher  # noqa: PLC0415

                        command = command.replace("{NAVIG}", navig_launcher())
                    op.payload["command"] = expand_env(command)
                if op.supported:
                    used[slot] = used.get(slot, 0) + 1
                ops.append(op)
    return ops


def fill_target(command: str, context: Context) -> str:
    """Substitute Explorer's selection placeholder for one context.

    ``%1`` is the selected item; ``%V`` is the folder whose background was clicked.
    Getting this backwards means a background verb receives whatever happened to be
    selected, or nothing — so the choice is made here, once, per context.
    """
    return command.replace(
        "{TARGET}", "%V" if context is Context.FOLDER_BACKGROUND else "%1"
    )
