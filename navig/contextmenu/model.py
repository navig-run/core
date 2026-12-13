"""Data model for the Windows context-menu manager.

Everything the manager discovers or changes is described by the types in this
module, and nothing here touches the registry — that is :mod:`navig.contextmenu.registry`.
Keeping the model import-free of ``winreg`` is what lets the inventory, the policy
resolver and the transaction planner be tested on Linux CI, where ``winreg`` does
not exist.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

# ─── Contexts ────────────────────────────────────────────────────────────────


class Context(str, Enum):
    """Where in Explorer a registration is rendered.

    A *context* is a registry location, not a menu section: Windows renders one
    command list per selection type, and a verb registered under several locations
    (``*`` and ``AllFilesystemObjects``, say) appears once but is discovered twice.
    Deduplication is deliberate — see :attr:`Entry.duplicated_with`.
    """

    FILES = "files"
    FOLDERS = "folders"
    FOLDER_BACKGROUND = "folder_background"
    DRIVES = "drives"
    NAVIGATION_PANE = "navigation_pane"


CONTEXT_LABELS: dict[Context, str] = {
    Context.FILES: "Files",
    Context.FOLDERS: "Folders",
    Context.FOLDER_BACKGROUND: "Folder background",
    Context.DRIVES: "Drives",
    Context.NAVIGATION_PANE: "Navigation pane",
}


class HandlerKind(str, Enum):
    """How Windows resolves the command behind a registration.

    The distinction decides what can be changed safely: a static verb's label and
    visibility live in the registry, a legacy COM handler's do not (its items are
    drawn by the DLL), and a packaged (MSIX) handler is owned by its package.
    """

    VERB = "verb"
    COM_HANDLER = "com_handler"
    PACKAGED = "packaged"


class Risk(str, Enum):
    """How badly a wrong change hurts.

    ``LOW``    cosmetic and instantly reversible (a label)
    ``MEDIUM`` visibility of a working command (reversible, but the user notices)
    ``HIGH``   anything whose loss could strand the user (native shell functions,
               security tools, destructive launchers)
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Capability(str, Enum):
    """A modification this entry actually supports.

    Only capabilities that the mechanism can honour are listed. An entry with an
    empty set is inventoried and diagnosable but not modifiable — the honest
    answer for packaged extensions and for COM handlers whose items live in a DLL.
    """

    HIDE = "hide"
    SHOW = "show"
    RENAME = "rename"


class EditAction(str, Enum):
    SET_VALUE = "set_value"
    DELETE_VALUE = "delete_value"
    CREATE_KEY = "create_key"
    DELETE_KEY = "delete_key"


# ─── Registry references ─────────────────────────────────────────────────────


@dataclass(frozen=True, order=True)
class RegistryRef:
    """One registry key, addressed the way Windows actually stores it.

    ``hive`` is ``HKCU`` or ``HKLM``; ``path`` is everything below the hive, e.g.
    ``Software\\Classes\\Directory\\shell\\git_gui``. ``view`` records which
    registry view the key was seen in (``64`` or ``32``) because a 32-bit handler
    can be registered only in the 32-bit view and must be edited there.
    """

    hive: str
    path: str
    view: str = "64"

    @property
    def display(self) -> str:
        return f"{self.hive}\\{self.path}"

    @classmethod
    def parse(cls, text: str, view: str = "64") -> RegistryRef:
        """Parse ``HKCU\\Software\\...`` into a ref. Raises ``ValueError``."""
        hive, _, path = text.partition("\\")
        hive = hive.upper()
        if hive not in ("HKCU", "HKLM") or not path:
            raise ValueError(f"not a registry path: {text!r}")
        return cls(hive=hive, path=path, view=view)

    def child(self, *parts: str) -> RegistryRef:
        return RegistryRef(self.hive, "\\".join((self.path, *parts)), self.view)

    def to_dict(self) -> dict[str, Any]:
        return {"hive": self.hive, "path": self.path, "view": self.view}


@dataclass(frozen=True)
class Edit:
    """One atomic registry write, with the reason it exists.

    A transaction is a list of these and nothing else. Because every edit is a
    single value or key operation, the inverse is mechanical: capture the prior
    state, apply, and later replay the captured state. There is no "script" to
    invert and no shell interpolation to escape.
    """

    action: EditAction
    ref: RegistryRef
    name: str = ""  # "" is the default value
    kind: str | None = None  # "string" | "expand_string" | "dword" | "binary" | "multi_string"
    data: Any = None
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "ref": self.ref.to_dict(),
            "name": self.name,
            "kind": self.kind,
            "data": self.data,
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Edit:
        ref = payload["ref"]
        return cls(
            action=EditAction(payload["action"]),
            ref=RegistryRef(ref["hive"], ref["path"], ref.get("view", "64")),
            name=payload.get("name", ""),
            kind=payload.get("kind"),
            data=payload.get("data"),
            rationale=payload.get("rationale", ""),
        )


# ─── Inventory entries ───────────────────────────────────────────────────────


@dataclass
class Entry:
    """One discovered context-menu registration."""

    id: str
    label: str
    context: Context
    ref: RegistryRef
    handler: HandlerKind = HandlerKind.VERB
    #: Who owns the command: a friendly app name derived from the executable,
    #: the COM class, or the package.
    owner: str = ""
    command: str = ""
    exe: str = ""
    clsid: str = ""
    package: str = ""
    enabled: bool = True
    #: Why an entry is not enabled — "legacy-disable" | "blocked" | "shadowed".
    disabled_by: str = ""
    #: ``True``/``False`` when it can be determined, ``None`` when it cannot.
    functioning: bool | None = None
    problems: list[str] = field(default_factory=list)
    duplicated_with: list[str] = field(default_factory=list)
    capabilities: list[Capability] = field(default_factory=list)
    risk: Risk = Risk.MEDIUM
    #: ``True`` when the registration came from HKLM (machine-wide).
    machine_wide: bool = False
    #: ``True`` only when the *supported* modification needs an elevated process.
    #: Per-user shadowing means this is almost never the case — a fact worth
    #: stating rather than leaving the UI to guess.
    elevation_required: bool = False
    multi_select: bool = True
    native: bool = False
    navig_owned: bool = False
    #: Per-user override key that currently shadows this registration, if any.
    shadowed_by: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def editable(self) -> bool:
        return bool(self.capabilities)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "context": self.context.value,
            "context_label": CONTEXT_LABELS[self.context],
            "registry": self.ref.display,
            "handler": self.handler.value,
            "owner": self.owner,
            "command": self.command,
            "exe": self.exe,
            "clsid": self.clsid,
            "package": self.package,
            "enabled": self.enabled,
            "disabled_by": self.disabled_by,
            "functioning": self.functioning,
            "problems": list(self.problems),
            "duplicated_with": list(self.duplicated_with),
            "capabilities": [c.value for c in self.capabilities],
            "editable": self.editable,
            "risk": self.risk.value,
            "machine_wide": self.machine_wide,
            "elevation_required": self.elevation_required,
            "multi_select": self.multi_select,
            "native": self.native,
            "navig_owned": self.navig_owned,
            "shadowed_by": self.shadowed_by,
            **({"extra": self.extra} if self.extra else {}),
        }


# ─── Operations (the plan) ───────────────────────────────────────────────────


class OpKind(str, Enum):
    KEEP = "keep"
    HIDE = "hide"
    SHOW = "show"
    RENAME = "rename"
    REGISTER = "register"


@dataclass
class Operation:
    """One intended change, or one intended non-change that was considered.

    Unsupported intentions are *kept* in the plan as ``supported=False`` with a
    ``reason``: a plan that silently drops half of a profile teaches the operator
    to trust a lie.
    """

    kind: OpKind
    target: str  # entry id, or the NAVIG-owned key path
    label: str = ""
    new_label: str = ""
    context: Context | None = None
    edits: list[Edit] = field(default_factory=list)
    supported: bool = True
    reason: str = ""
    note: str = ""
    #: The registered command asks Windows for elevation *when it runs*. Registering it
    #: needs no administrator rights, so this is not `Entry.elevation_required`; it is a
    #: property of the command the user is adding to their menu, and every surface says
    #: so rather than letting a UAC prompt arrive as a surprise.
    elevates: bool = False
    #: Planner-only material (a reused vendor command line, the contexts a
    #: registration applies to). Never persisted: a transaction stores edits.
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "target": self.target,
            "label": self.label,
            "new_label": self.new_label,
            "context": self.context.value if self.context else None,
            "edits": [e.to_dict() for e in self.edits],
            "supported": self.supported,
            "reason": self.reason,
            "note": self.note,
            "elevates": self.elevates,
        }


# ─── Snapshots ───────────────────────────────────────────────────────────────


@dataclass
class ValueState:
    """A registry value as captured before a change.

    ``exists`` matters as much as the data: creating a value that did not exist
    must roll back to *absent*, not to ``""``.
    """

    exists: bool
    kind: str | None = None
    data: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {"exists": self.exists, "kind": self.kind, "data": self.data}

    @classmethod
    def absent(cls) -> ValueState:
        return cls(exists=False)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ValueState:
        return cls(
            exists=bool(payload.get("exists")),
            kind=payload.get("kind"),
            data=payload.get("data"),
        )


@dataclass
class KeyState:
    """A registry key as captured before a change.

    ``values``/``subkeys`` are only populated for a full capture; a targeted edit
    records the one value it touches plus whether the key itself existed, which is
    what an inverse needs to delete a key it created and nothing else.
    """

    exists: bool
    values: dict[str, ValueState] = field(default_factory=dict)
    subkeys: list[str] = field(default_factory=list)
    full: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "exists": self.exists,
            "values": {k: v.to_dict() for k, v in self.values.items()},
            "subkeys": list(self.subkeys),
            "full": self.full,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> KeyState:
        return cls(
            exists=bool(payload.get("exists")),
            values={k: ValueState.from_dict(v) for k, v in (payload.get("values") or {}).items()},
            subkeys=list(payload.get("subkeys") or []),
            full=bool(payload.get("full")),
        )


def label_matches(label: str, needle: str) -> bool:
    """Case-insensitive, ``&``-insensitive comparison used by policy matching.

    Windows labels carry accelerator markers (``Open Git &GUI here``); a profile
    written by a human should not have to preserve them.
    """
    return needle.strip().lower() in label.replace("&", "").strip().lower()
