"""The transaction engine: plan → snapshot → apply → verify → rollback.

Why not ``navig undo``
----------------------
``navig.undo`` replays ``undo_data`` for a closed set of operation types
(``config_change``, ``host_switch``, ``file_*``). Registry restoration is not one
of them, and its drift check has no strategy for a registry value. Rather than
pretend the generic path covers this, the manager keeps its own inverse: every
change is a list of :class:`~navig.contextmenu.model.Edit` records, each one a
single value write, so the inverse is the captured prior value and nothing else.

The invariants this module enforces
-----------------------------------
* **Snapshot before write.** ``apply`` cannot touch the registry until the
  pre-state of every edit is in a file under ``~/.navig/contextmenu``.
* **Idempotent apply.** Writing the same value twice is the same as writing it
  once; re-applying a profile produces a new transaction but no state change.
* **Idempotent rollback.** Restoring a value that is already restored is a no-op,
  and rolling back the same transaction twice is refused rather than replayed.
* **Drift detection.** A rollback refuses when the live value is not the value the
  transaction left. Something else changed the registry, and overwriting it would
  destroy that change.
* **No unrelated deletion.** Keys are only pruned when they did not exist before
  the transaction *and* are empty afterwards.
* **Every write is a value write.** Nothing here runs a shell, edits a key's
  permissions, or unregisters a COM class globally.
"""

from __future__ import annotations

import getpass
import platform
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from navig.contextmenu.icons import ensure_icon, icon_path
from navig.contextmenu.inventory import (
    NAVIG_SUBMENU_LABELS,
    Inventory,
    audit,
    find_entry,
)
from navig.contextmenu.model import (
    Context,
    Edit,
    EditAction,
    Entry,
    Operation,
    OpKind,
    RegistryRef,
)
from navig.contextmenu.policy import NAVIG_TOOLS_KEY, Profile, Resolution, load_profile, resolve
from navig.contextmenu.registry import CLASSES_ROOT, RegistryBackend, default_backend, thaw
from navig.contextmenu.store import Store

#: Where Explorer reads the per-user shell-extension block list.
BLOCKED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Shell Extensions\Blocked"

#: ``Software\\Classes\\<class>\\shell`` for each context. ``navigation_pane`` has no
#: single class key — it is per-CLSID — so a NAVIG submenu cannot be registered there.
CONTEXT_CLASS: dict[Context, str] = {
    Context.FILES: "*",
    Context.FOLDERS: "Directory",
    Context.FOLDER_BACKGROUND: "Directory\\Background",
    Context.DRIVES: "Drive",
}

NAVIG_TOOLS_ICON = r"%SystemRoot%\system32\imageres.dll,109"

#: Registry views that carry the per-user shell-extension block list. A hide writes
#: both and a show clears both; keeping one tuple is what stops that pair drifting.
BLOCK_VIEWS: tuple[str, ...] = ("64", "32")


class Refused(Exception):
    """A change that must not be made; ``str(exc)`` says why, ``code`` is stable."""

    def __init__(self, message: str, *, code: str = "refused") -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _owner() -> str:
    try:
        return f"{getpass.getuser()}@{platform.node()}"
    except Exception:  # noqa: BLE001 — identifying the operator is best effort
        return "unknown"


def _state_key(ref: RegistryRef, name: str) -> str:
    return f"{ref.hive}|{ref.view}|{ref.path}|{name}"


def _views_for(entry: Entry) -> list[str]:
    """Which registry view to write for a per-user override.

    Exactly the view the registration was found in: an override written to a view
    Windows does not read for that key would be silently ignored, and writing both
    views doubles every edit without changing what Explorer shows.
    """
    return [entry.ref.view]


def _shadow_ref(entry: Entry, view: str) -> RegistryRef:
    """The HKCU key that overrides this registration for the current user.

    For an HKLM verb this key does not exist yet and carries only the values the
    manager sets; the vendor's ``command`` subtree stays in HKLM and keeps being
    merged into HKCR. That is what makes "rename only the label" and "hide without
    uninstalling" the same mechanism, and what makes both trivially reversible.
    """
    return RegistryRef("HKCU", entry.ref.path, view)


# ─── Plan ────────────────────────────────────────────────────────────────────


@dataclass
class Plan:
    """A dry run: every intended edit, plus the state it would replace."""

    id: str
    profile: str
    created_at: str
    operations: list[Operation] = field(default_factory=list)
    edits: list[Edit] = field(default_factory=list)
    before: dict[str, dict[str, Any]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    inventory_stats: dict[str, int] = field(default_factory=dict)

    @property
    def stale(self) -> list[str]:
        return [w for w in self.warnings if w.startswith("stale:")]

    def to_dict(self, *, include_before: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "plan_id": self.id,
            "profile": self.profile,
            "created_at": self.created_at,
            "operations": [op.to_dict() for op in self.operations],
            "edits": [e.to_dict() for e in self.edits],
            "warnings": list(self.warnings),
            "inventory_stats": dict(self.inventory_stats),
            "diff": self.diff(),
            "counts": {
                "operations": len(self.operations),
                "supported": sum(1 for o in self.operations if o.supported),
                "skipped": sum(1 for o in self.operations if not o.supported),
                "edits": len(self.edits),
            },
        }
        if include_before:
            payload["before"] = self.before
        return payload

    def diff(self) -> list[dict[str, Any]]:
        """One row per edit: what the registry holds now → what it would hold."""
        rows: list[dict[str, Any]] = []
        for edit in self.edits:
            key = _state_key(edit.ref, edit.name)
            before = self.before.get(key) or {}
            current = before.get("value") or {"exists": False}
            rows.append(
                {
                    "registry": f"{edit.ref.display}::{edit.name or '(default)'}",
                    "view": edit.ref.view,
                    "action": edit.action.value,
                    "before": current.get("data") if current.get("exists") else "(absent)",
                    "after": edit.data if edit.action is EditAction.SET_VALUE else "(absent)",
                    "kind": edit.kind,
                    "rationale": edit.rationale,
                }
            )
        return rows

def _capture(backend: RegistryBackend, edits: list[Edit]) -> dict[str, dict[str, Any]]:
    """Capture the pre-state of every edit (value, key, and *ancestor* existence).

    Ancestors are recorded because creating ``...\\shell\\NavigTools\\shell\\X`` also
    creates every intermediate key. Rolling back must remove those too, or an
    otherwise-clean rollback leaves empty scaffolding behind — and it may only
    remove the ones that did not exist before.
    """
    before: dict[str, dict[str, Any]] = {}
    for edit in edits:
        key = _state_key(edit.ref, edit.name)
        if key not in before:
            before[key] = {
                "key_existed": backend.key_exists(edit.ref),
                "value": backend.get_value(edit.ref, edit.name).to_dict(),
                "ancestors": _ancestor_state(backend, edit.ref),
            }
    return before


def _ancestor_state(backend: RegistryBackend, ref: RegistryRef) -> dict[str, bool]:
    """``{path: existed}`` for every key above *ref* up to (not including) the hive."""
    out: dict[str, bool] = {}
    parts = ref.path.split("\\")
    for index in range(1, len(parts)):
        path = "\\".join(parts[:index])
        out[path] = backend.key_exists(RegistryRef(ref.hive, path, ref.view))
    return out


def _plan_edits(backend: RegistryBackend, operations: list[Operation], inventory: Inventory) -> list[Edit]:
    """Expand supported operations into atomic edits, in a deterministic order."""
    edits: list[Edit] = []
    for op in operations:
        if not op.supported:
            continue
        if op.kind is OpKind.HIDE:
            entry = find_entry(inventory.entries, op.target)
            if entry is None:  # pragma: no cover — resolution built op from this entry
                continue
            edits.extend(_edits_hide(entry))
        elif op.kind is OpKind.SHOW:
            entry = find_entry(inventory.entries, op.target)
            if entry is None:
                continue
            edits.extend(_edits_show(entry))
        elif op.kind is OpKind.RENAME:
            entry = find_entry(inventory.entries, op.target)
            if entry is None:
                continue
            edits.extend(_edits_rename(entry, op.new_label))
        elif op.kind is OpKind.REGISTER:
            edits.extend(_edits_register(op))
    return _dedupe(edits)


def _dedupe(edits: list[Edit]) -> list[Edit]:
    """Collapse identical writes (the submenu roots are written by every item).

    Order is preserved because the first occurrence is the one kept, and edits are
    already grouped by operation.
    """
    seen: set[tuple[str, str, str, str, str]] = set()
    out: list[Edit] = []
    for edit in edits:
        key = (
            edit.action.value,
            f"{edit.ref.hive}|{edit.ref.view}|{edit.ref.path}",
            edit.name,
            str(edit.data),
            edit.kind or "",
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(edit)
    return out


def _edits_hide(entry: Entry) -> list[Edit]:
    if entry.handler.value == "com_handler" and entry.clsid:
        return [
            Edit(
                EditAction.SET_VALUE,
                RegistryRef("HKCU", BLOCKED_KEY, view),
                name=entry.clsid,
                kind="string",
                data=entry.label,
                rationale=(
                    f"block COM handler {entry.clsid} for this user "
                    "(Shell Extensions block list; no uninstall, no global unregister)"
                ),
            )
            for view in BLOCK_VIEWS
        ]
    rationale = (
        f"add LegacyDisable to the per-user override of {entry.id} "
        "(vendor registration and command stay in place)"
    )
    return [
        Edit(
            EditAction.SET_VALUE,
            _shadow_ref(entry, view),
            name="LegacyDisable",
            kind="string",
            data="",
            rationale=rationale,
        )
        for view in _views_for(entry)
    ]


def _edits_show(entry: Entry) -> list[Edit]:
    """Remove the per-user disable NAVIG applied, in every view it applied it to.

    The block list is consulted by both registry views and a hide writes both, so a
    show must clear both. The first version deleted only the 64-bit value: "Restore"
    reported success (its own edit verified) while the handler stayed blocked for
    32-bit consumers — a silent half-undo.
    """
    if entry.handler.value == "com_handler":
        return [
            Edit(
                EditAction.DELETE_VALUE,
                RegistryRef("HKCU", BLOCKED_KEY, view),
                name=entry.clsid,
                rationale=f"remove the NAVIG per-user block for {entry.id}",
            )
            for view in BLOCK_VIEWS
        ]
    return [
        Edit(
            EditAction.DELETE_VALUE,
            _shadow_ref(entry, entry.ref.view),
            name="LegacyDisable",
            rationale=f"remove the NAVIG per-user disable for {entry.id}",
        )
    ]


def _edits_rename(entry: Entry, new_label: str) -> list[Edit]:
    label_value = "MUIVerb" if entry.extra.get("label_source") == "MUIVerb" else ""
    return [
        Edit(
            EditAction.SET_VALUE,
            _shadow_ref(entry, view),
            name=label_value,
            kind="string",
            data=new_label,
            rationale=(
                f"label {entry.label!r} → {new_label!r} in the per-user override; "
                "the vendor command line is untouched"
            ),
        )
        for view in _views_for(entry)
    ]



def navig_tools_icon() -> Path:
    """The path the shell should render beside the submenu: a real .ico, not an emoji."""
    return icon_path()

def _edits_register(op: Operation) -> list[Edit]:
    """Create one NAVIG-owned submenu item under ``NavigTools``.

    One cascade level: ``…\\shell\\NavigTools\\shell\\<item>\\command``, the shape Explorer
    is proven to render (its own ``Send to``, the devtools ``Compress`` submenu). The item
    key carries the group as a prefix and the group name is part of the label, so the
    layout still groups visually without a second, unverified menu level.

    The submenu root is written with every item, which keeps the whole layout
    declarative: the plan is the layout, and re-applying it converges.
    """
    context = op.context or Context.FOLDERS
    class_name = CONTEXT_CLASS.get(context)
    if class_name is None:
        return []
    command = str(op.payload.get("command") or "")
    if not command:
        return []
    root_key = str(op.payload.get("root") or NAVIG_TOOLS_KEY)
    root_label = NAVIG_SUBMENU_LABELS.get(root_key, "NAVIG Tools")
    base = f"{CLASSES_ROOT}\\{class_name}\\shell\\{root_key}"
    item = str(op.payload.get("item") or "")
    if not item:
        return []
    icon = str(op.payload.get("icon") or NAVIG_TOOLS_ICON)

    def edit(path: str, name: str, data: str, why: str) -> Edit:
        return Edit(EditAction.SET_VALUE, RegistryRef("HKCU", path, "64"), name=name, kind="string", data=data, rationale=why)

    return [
        edit(base, "MUIVerb", root_label, "NAVIG-owned submenu root"),
        edit(base, "SubCommands", "", "declare the submenu (empty = read children from `shell`)"),
        edit(base, "Icon", str(navig_tools_icon()), "submenu icon (shipped .ico)"),
        edit(f"{base}\\shell\\{item}", "MUIVerb", op.label, f"item label: {op.label}"),
        edit(f"{base}\\shell\\{item}", "Icon", icon, "item icon"),
        edit(f"{base}\\shell\\{item}\\command", "", command, f"command: {command}"),
    ]


def build_plan(
    profile: str | Profile = "developer-optimized",
    *,
    backend: RegistryBackend | None = None,
    inventory: Inventory | None = None,
    store: Store | None = None,
) -> Plan:
    """Resolve *profile* against this machine and produce a dry-run plan."""
    backend = backend or default_backend()
    inventory = inventory or audit(backend)
    profile_obj = profile if isinstance(profile, Profile) else load_profile(str(profile), store)
    resolution: Resolution = resolve(profile_obj, inventory)

    operations: list[Operation] = resolution.operations
    edits = _plan_edits(backend, operations, inventory)
    plan = Plan(
        id=_plan_id(),
        profile=profile_obj.id,
        created_at=_now(),
        operations=operations,
        edits=edits,
        inventory_stats=inventory.stats,
    )
    plan.before = _capture(backend, edits)
    plan.warnings.extend(_stale_warnings(backend, plan))
    for intent in resolution.unmatched:
        plan.warnings.append(
            f"intent matched nothing on this machine: {intent.action} {intent.match}"
        )
    _, now_blocked = _blocked(backend)
    if now_blocked:
        plan.warnings.append(
            f"{len(now_blocked)} shell extension(s) are already blocked per-user"
        )
    return plan


def build_edit_plan(
    edits: list[Edit],
    *,
    profile: str,
    backend: RegistryBackend | None = None,
    store: Store | None = None,
) -> Plan:
    """A plan from explicit edits — housekeeping that is not a profile intent.

    Same capture / verify / rollback contract as :func:`build_plan`; used by the
    ``NAVIG Tools`` switch, whose "intent" is one reversible flag rather than a set of
    tool entries. A switch that needs no edit (already in the requested state) returns a
    plan with an empty edit list, which ``apply`` refuses rather than journaling a no-op.
    """
    backend = backend or default_backend()
    plan = Plan(
        id=_plan_id(),
        profile=profile,
        created_at=_now(),
        edits=edits,
    )
    plan.before = _capture(backend, edits)
    plan.warnings.extend(_stale_warnings(backend, plan))
    return plan


def _plan_id() -> str:
    # Microseconds: history, "latest" and pruning all order by this id, and two
    # changes in one second were ordered by their random suffix.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"cm-{stamp}-{uuid.uuid4().hex[:8]}"


def _stale_warnings(backend: RegistryBackend, plan: Plan) -> list[str]:
    """Warn when a value this plan would write already holds something else.

    Pre-existing *unrelated* data at a key we are about to write is the one thing a
    snapshot must not quietly overwrite: it means something else owns that key.
    """
    warnings: list[str] = []
    for edit in plan.edits:
        state = plan.before.get(_state_key(edit.ref, edit.name), {})
        value = state.get("value") or {}
        if not value.get("exists"):
            continue
        current = thaw(value.get("data"))
        if edit.action is EditAction.SET_VALUE and current == edit.data:
            continue
        if edit.action is EditAction.DELETE_VALUE:
            continue
        warnings.append(
            f"stale: {edit.ref.display}::{edit.name or '(default)'} already holds "
            f"{current!r}; NAVIG will replace it (the old value is captured)"
        )
    return warnings


def _blocked(backend: RegistryBackend) -> tuple[set[str], list[str]]:
    values = backend.list_values(RegistryRef("HKCU", BLOCKED_KEY, "64"))
    return {k.upper() for k, v in values.items() if v.exists}, list(values)


# ─── Apply ───────────────────────────────────────────────────────────────────


@dataclass
class ApplyResult:
    transaction: Transaction
    applied: int = 0
    failed: list[dict[str, str]] = field(default_factory=list)
    verified: bool = False

    @property
    def status(self) -> str:
        if self.failed:
            # The transaction knows whether the revert also succeeded; the counters
            # alone cannot distinguish "failed and rolled back" from "left partial".
            if self.transaction.status in ("failed", "partial"):
                return self.transaction.status
            return "partial" if self.applied else "failed"
        return "verified" if self.verified else "applied"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "applied": self.applied,
            "failed": self.failed,
            "verified": self.verified,
            "transaction": self.transaction.to_dict(),
        }


@dataclass
class Transaction:
    """A recorded change: what was written, what was there before, and whether it
    was verified afterwards."""

    id: str
    created_at: str
    profile: str
    owner: str
    edits: list[Edit] = field(default_factory=list)
    before: dict[str, dict[str, Any]] = field(default_factory=dict)
    operations: list[Operation] = field(default_factory=list)
    status: str = "planned"
    verified: bool = False
    rollback_of: str = ""
    failures: list[dict[str, str]] = field(default_factory=list)
    recovery_script: str = ""
    snapshot: str = ""
    #: Keys this transaction created and then emptied again (a one-entry unhide deletes
    #: the last value in the override it created). Recorded so the audit trail shows the
    #: cleanup instead of leaving an unexplained key disappearance.
    pruned: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "profile": self.profile,
            "owner": self.owner,
            "status": self.status,
            "verified": self.verified,
            "rollback_of": self.rollback_of,
            "edits": [e.to_dict() for e in self.edits],
            "before": self.before,
            "operations": [o.to_dict() for o in self.operations],
            "failures": self.failures,
            "snapshot": self.snapshot,
            "recovery_script": self.recovery_script,
            "pruned": self.pruned,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Transaction:
        return cls(
            id=str(payload["id"]),
            created_at=str(payload.get("created_at", "")),
            profile=str(payload.get("profile", "")),
            owner=str(payload.get("owner", "")),
            edits=[Edit.from_dict(e) for e in payload.get("edits") or []],
            before=dict(payload.get("before") or {}),
            operations=[],
            status=str(payload.get("status", "unknown")),
            verified=bool(payload.get("verified")),
            rollback_of=str(payload.get("rollback_of") or ""),
            failures=list(payload.get("failures") or []),
            recovery_script=str(payload.get("recovery_script") or ""),
            snapshot=str(payload.get("snapshot") or ""),
            pruned=list(payload.get("pruned") or []),
        )


def apply(
    plan: Plan,
    *,
    backend: RegistryBackend | None = None,
    store: Store | None = None,
    confirm: bool = False,
    force: bool = False,
) -> ApplyResult:
    """Snapshot, apply, verify. Nothing is written before the snapshot exists."""
    backend = backend or default_backend()
    store = store or Store()
    if not plan.edits:
        raise Refused("the plan contains no edits — nothing to apply", code="empty_plan")
    if not confirm:
        raise Refused(
            "apply requires explicit confirmation; run `navig system context-menu apply "
            "--plan <plan.json> --yes` after reviewing the diff",
            code="confirmation_required",
        )

    # The registered icon is a file in the data dir; make sure it is there.
    if any(str(icon_path()) in str(edit.data or '') for edit in plan.edits):
        ensure_icon(store.root)

    live_before = _capture(backend, plan.edits)
    stale = [
        key
        for key, state in plan.before.items()
        if live_before.get(key) != state
    ]
    if stale and not force:
        raise Refused(
            "the registry changed since this plan was built ("
            + ", ".join(stale[:3])
            + "). Re-run `plan` and review the new diff, or pass --force to apply "
            "the plan against the current state.",
            code="stale_plan",
        )

    transaction = Transaction(
        id=_plan_id(),
        created_at=_now(),
        profile=plan.profile,
        owner=_owner(),
        edits=plan.edits,
        before=live_before,
        operations=plan.operations,
        status="applying",
    )
    snapshot_path = store.save_snapshot(
        transaction.id,
        {
            "transaction": transaction.id,
            "created_at": transaction.created_at,
            "profile": plan.profile,
            "edits": [e.to_dict() for e in plan.edits],
            "before": live_before,
        },
    )
    transaction.snapshot = str(snapshot_path)
    script_path = store.save_recovery_script(
        transaction.id, _recovery_script(transaction, live_before)
    )
    transaction.recovery_script = str(script_path)

    result = ApplyResult(transaction=transaction)
    for edit in plan.edits:
        try:
            _write(backend, edit)
            result.applied += 1
        except Exception as exc:  # noqa: BLE001 — report, then undo what we did
            result.failed.append(
                {
                    "registry": f"{edit.ref.display}::{edit.name or '(default)'}",
                    "error": str(exc),
                }
            )
            break

    if result.failed:
        # Partial failure: put back exactly what was already changed, so the
        # registry is never left half-migrated. If the revert itself succeeded the
        # outcome is "failed and rolled back" — reporting that as `partial` would
        # claim a change survived when none did.
        undone = _revert(backend, plan.edits[: result.applied], live_before)
        transaction.status = "failed" if undone else "partial"
        transaction.failures = result.failed
    else:
        result.verified = verify(transaction, backend=backend)["ok"]
        transaction.verified = result.verified
        transaction.status = "verified" if result.verified else "applied"
        # A single-entry unhide removes the last value from the per-user override this
        # manager created, so the key itself is now dead weight. Clean it up — but only
        # when NAVIG is provably the one that created it (see `_navig_created`).
        transaction.pruned = _prune_emptied_overrides(backend, plan.edits, store)
    store.save_transaction(transaction.to_dict())
    return result


def _write(backend: RegistryBackend, edit: Edit) -> None:
    if edit.action is EditAction.SET_VALUE:
        data = thaw(edit.data)
        backend.set_value(edit.ref, edit.name, edit.kind or "string", data)
    elif edit.action is EditAction.DELETE_VALUE:
        backend.delete_value(edit.ref, edit.name)
    elif edit.action is EditAction.CREATE_KEY:
        backend.create_key(edit.ref)
    elif edit.action is EditAction.DELETE_KEY:
        backend.delete_key(edit.ref)
    else:  # pragma: no cover — enum is closed
        raise Refused(f"unknown edit action: {edit.action}")


def _restore_edit(edit: Edit, state: dict[str, Any]) -> Edit:
    """The inverse of *edit*, given its captured pre-state."""
    value = state.get("value") or {}
    if value.get("exists"):
        return Edit(
            EditAction.SET_VALUE,
            edit.ref,
            name=edit.name,
            kind=value.get("kind") or "string",
            data=value.get("data"),
            rationale=f"restore {edit.ref.display}::{edit.name or '(default)'}",
        )
    return Edit(
        EditAction.DELETE_VALUE,
        edit.ref,
        name=edit.name,
        rationale=f"remove {edit.ref.display}::{edit.name or '(default)'} (absent before)",
    )


def _revert(backend: RegistryBackend, edits: list[Edit], before: dict[str, Any]) -> bool:
    """Undo *edits* in reverse order. Returns ``True`` if every revert succeeded."""
    ok = True
    for edit in reversed(edits):
        state = before.get(_state_key(edit.ref, edit.name)) or {}
        try:
            _write(backend, _restore_edit(edit, state))
        except Exception:  # noqa: BLE001
            ok = False
    _prune_created_keys(backend, edits, before)
    return ok


def _prune_created_keys(
    backend: RegistryBackend, edits: list[Edit], before: dict[str, Any]
) -> None:
    """Delete keys this transaction created and left empty.

    Created keys are recognised by ``key_existed: False`` in the captured state, and
    intermediate keys by their ancestor record. Deepest-first, only while both values
    and subkeys are gone, and never a bare top-level key (``Software`` is not a
    candidate even if a view shows it as new).
    """
    candidates: list[RegistryRef] = []
    for edit in edits:
        state = before.get(_state_key(edit.ref, edit.name)) or {}
        if not state.get("key_existed"):
            candidates.append(edit.ref)
        for path, existed in (state.get("ancestors") or {}).items():
            if not existed and path.count("\\") >= 1:
                candidates.append(RegistryRef(edit.ref.hive, path, edit.ref.view))
    unique: dict[tuple[str, str, str], RegistryRef] = {}
    for ref in candidates:
        unique[(ref.hive, ref.view, ref.path)] = ref
    for ref in sorted(unique.values(), key=lambda r: r.path.count("\\"), reverse=True):
        try:
            if backend.list_values(ref) or backend.list_subkeys(ref):
                continue
            backend.delete_key(ref)
        except Exception:  # noqa: BLE001 — pruning is best effort, never corrupting
            continue


def _navig_created(store: Store, ref: RegistryRef) -> bool:
    """True when a recorded transaction captured this key as *not existing* before it.

    Deleting an override key is only safe if NAVIG is the reason it exists. The ledger
    answers that question exactly: a `before` snapshot with ``key_existed: False`` for a
    value in this key means the key appeared because this manager wrote it.
    """
    prefix = f"{ref.hive}|{ref.view}|{ref.path}|"
    for record in store.list_transactions(limit=200):
        try:
            payload = store.load_transaction(str(record["id"]))
        except (KeyError, OSError, ValueError):
            continue
        for key, state in (payload.get("before") or {}).items():
            if key.startswith(prefix) and state.get("key_existed") is False:
                return True
    return False


def _prune_emptied_overrides(
    backend: RegistryBackend, edits: list[Edit], store: Store
) -> list[str]:
    """Remove per-user override keys this transaction emptied and NAVIG had created.

    An unhide deletes the last value in the override, leaving an inert empty key behind
    (no values, no subkeys — it contributes nothing to any menu, but it is litter and it
    hides the fact that the registration is back to its vendor state). Three conditions
    must all hold before a key is deleted: it is per-user, it is empty, and the ledger
    proves NAVIG created it. Anything else is left exactly where it was.
    """
    pruned: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for edit in edits:
        if edit.action is not EditAction.DELETE_VALUE:
            continue
        ref = edit.ref
        identity = (ref.hive, ref.view, ref.path)
        if ref.hive != "HKCU" or identity in seen:
            continue
        seen.add(identity)
        try:
            if backend.list_values(ref) or backend.list_subkeys(ref):
                continue
            if not _navig_created(store, ref):
                continue
            backend.delete_key(ref)
            pruned.append(ref.display)
        except Exception:  # noqa: BLE001 — cleanup must never fail the apply itself
            continue
    return pruned


# ─── Verify ──────────────────────────────────────────────────────────────────


def verify(transaction: Transaction, *, backend: RegistryBackend | None = None) -> dict[str, Any]:
    """Read back every edit and compare with the value the transaction wrote.

    Returns ``{"ok": bool, "checked": n, "mismatches": [...]}``. Nothing is
    written; a mismatch is reported, never "fixed".
    """
    backend = backend or default_backend()
    mismatches: list[dict[str, Any]] = []
    for edit in transaction.edits:
        state = backend.get_value(edit.ref, edit.name)
        if edit.action is EditAction.SET_VALUE:
            expected = thaw(edit.data)
            if not state.exists or thaw(state.data) != expected:
                mismatches.append(
                    {
                        "registry": f"{edit.ref.display}::{edit.name or '(default)'}",
                        "expected": expected,
                        "actual": thaw(state.data) if state.exists else "(absent)",
                    }
                )
        elif edit.action is EditAction.DELETE_VALUE and state.exists:
            mismatches.append(
                {
                    "registry": f"{edit.ref.display}::{edit.name or '(default)'}",
                    "expected": "(absent)",
                    "actual": thaw(state.data),
                }
            )
    return {"ok": not mismatches, "checked": len(transaction.edits), "mismatches": mismatches}


# ─── Rollback ────────────────────────────────────────────────────────────────


def rollback(
    tx_id: str | None = None,
    *,
    backend: RegistryBackend | None = None,
    store: Store | None = None,
    force: bool = False,
    confirm: bool = False,
) -> ApplyResult:
    """Restore the pre-state of a transaction, after proving nothing drifted.

    ``tx_id`` defaults to the most recent applied transaction. Refuses when the live
    registry no longer matches what the transaction left behind: that means the user
    (or another installer) changed it, and replaying an old snapshot would undo
    their change too.
    """
    backend = backend or default_backend()
    store = store or Store()
    if not confirm:
        raise Refused("rollback requires explicit confirmation (--yes)", code="confirmation_required")
    if tx_id:
        payload = store.load_transaction(tx_id)
    else:
        payload = store.latest_transaction()
        if payload is None:
            raise Refused("no applied transaction to roll back", code="nothing_to_rollback")
    transaction = Transaction.from_dict(payload)
    already = _already_rolled_back(store, transaction.id)
    if already:
        raise Refused(
            f"{transaction.id} was already rolled back by {already} — refusing to replay",
            code="already_rolled_back",
        )

    drift = [
        edit
        for edit in transaction.edits
        if not _matches_after(backend, edit)
    ]
    if drift and not force:
        raise Refused(
            "the registry changed since this transaction was applied ("
            + ", ".join(f"{e.ref.display}::{e.name or '(default)'}" for e in drift[:3])
            + "). Re-run with --force only if you intend to overwrite that change.",
            code="drift",
        )

    inverse = [_restore_edit(edit, transaction.before.get(_state_key(edit.ref, edit.name)) or {})
               for edit in reversed(transaction.edits)]
    result = ApplyResult(
        transaction=Transaction(
            id=_plan_id(),
            created_at=_now(),
            profile=transaction.profile,
            owner=_owner(),
            edits=inverse,
            before=_capture(backend, inverse),
            status="rolling_back",
            rollback_of=transaction.id,
        )
    )
    for edit in inverse:
        try:
            _write(backend, edit)
            result.applied += 1
        except Exception as exc:  # noqa: BLE001
            result.failed.append(
                {"registry": f"{edit.ref.display}::{edit.name or '(default)'}", "error": str(exc)}
            )
            break
    _prune_created_keys(backend, transaction.edits, transaction.before)

    result.verified = not result.failed and verify(result.transaction, backend=backend)["ok"]
    result.transaction.verified = result.verified
    result.transaction.status = "rolled_back" if result.verified else "rollback_incomplete"
    store.save_transaction(result.transaction.to_dict())
    return result


def _matches_after(backend: RegistryBackend, edit: Edit) -> bool:
    state = backend.get_value(edit.ref, edit.name)
    if edit.action is EditAction.SET_VALUE:
        return state.exists and thaw(state.data) == thaw(edit.data)
    if edit.action is EditAction.DELETE_VALUE:
        return not state.exists
    return True


def _already_rolled_back(store: Store, tx_id: str) -> str:
    for record in store.list_transactions(limit=200):
        if record.get("rollback_of") == tx_id and record.get("status") == "rolled_back":
            return str(record["id"])
    return ""


# ─── Emergency recovery script ───────────────────────────────────────────────


_PS_KIND = {
    "string": "String",
    "expand_string": "ExpandString",
    "dword": "DWord",
    "qword": "QWord",
    "binary": "Binary",
    "multi_string": "MultiString",
}


def _ps_literal(data: Any) -> str:
    """A PowerShell literal (single-quoted text, byte/multi arrays as typed arrays)."""
    if isinstance(data, bytes):
        return "([byte[]]@(" + ",".join(f"0x{b:02x}" for b in data) + "))"
    if isinstance(data, list):
        return "@(" + ",".join(_ps_literal(item) for item in data) + ")"
    return "'" + str(data).replace("'", "''") + "'"


def _recovery_script(transaction: Transaction, before: dict[str, Any]) -> str:
    """A standalone PowerShell script that restores this transaction's pre-state.

    It is generated from the captured data, contains no NAVIG imports, and works
    with Windows PowerShell 5.1 — so recovery survives NAVIG being uninstalled,
    broken, or unavailable.
    """
    lines = [
        "<#",
        "    NAVIG context-menu recovery",
        f"    transaction : {transaction.id}",
        f"    profile     : {transaction.profile}",
        f"    created     : {transaction.created_at}",
        f"    owner       : {transaction.owner}",
        "",
        "    Restores the registry values this transaction replaced or removed.",
        "    No NAVIG required. Registry *values* only: no key permissions are changed,",
        "    no COM class is unregistered, no application is touched.",
        "",
        "    Run:  pwsh -ExecutionPolicy Bypass -File <this file>",
        "    Undo: every inverse below is itself a plain value write; re-applying the",
        "          NAVIG profile is the way back.",
        "#>",
        "$ErrorActionPreference = 'Stop'",
        "",
        "function Set-RegValue([string]$Path, [string]$Name, [string]$Kind, $Data) {",
        "    if (-not (Test-Path -LiteralPath $Path)) { New-Item -Path $Path -Force | Out-Null }",
        "    $k = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey(",
        "        ($Path -replace '^HKCU:\\\\', ''), $true)",
        "    if ($null -eq $k) { throw \"cannot open $Path\" }",
        "    try {",
        "        $k.SetValue($Name, $Data,",
        "            [Microsoft.Win32.RegistryValueKind]::$Kind)",
        "    } finally { $k.Close() }",
        "}",
        "",
        "function Remove-RegValue([string]$Path, [string]$Name) {",
        "    if (-not (Test-Path -LiteralPath $Path)) { return }",
        "    $k = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey(",
        "        ($Path -replace '^HKCU:\\\\', ''), $true)",
        "    if ($null -eq $k) { return }",
        "    try { if ($null -ne $k.GetValue($Name)) { $k.DeleteValue($Name, $false) } }",
        "    finally { $k.Close() }",
        "}",
        "",
        "function Remove-OwningKey([string]$Path) {",
        "    if (-not (Test-Path -LiteralPath $Path)) { return }",
        "    $k = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey(",
        "        ($Path -replace '^HKCU:\\\\', ''), $true)",
        "    if ($null -ne $k) {",
        "        $values = $k.ValueCount; $subs = $k.SubKeyCount; $k.Close()",
        "        if ($values -eq 0 -and $subs -eq 0) { Remove-Item -LiteralPath $Path -Force }",
        "    }",
        "}",
        "",
        "$restored = 0; $removed = 0",
    ]
    prune: list[str] = []
    for edit in reversed(transaction.edits):
        state = before.get(_state_key(edit.ref, edit.name)) or {}
        value = state.get("value") or {}
        path_literal = _ps_literal(f"HKCU:\\{edit.ref.path}")
        name_literal = _ps_literal(edit.name)
        comment = f"# {edit.rationale or edit.action.value}"
        lines.append("")
        lines.append(comment)
        if edit.ref.hive != "HKCU":
            lines.append(f"# SKIPPED: {edit.ref.display} is machine-wide; restore it from the snapshot")
            continue
        if value.get("exists"):
            kind = _PS_KIND.get(str(value.get("kind") or "string"), "String")
            lines.append(
                f"Set-RegValue {path_literal} {name_literal} {kind} {_ps_literal(thaw(value.get('data')))}"
            )
            lines.append("$restored++")
        else:
            lines.append(f"Remove-RegValue {path_literal} {name_literal}")
            lines.append("$removed++")
            if not state.get("key_existed"):
                prune.append(f"Remove-OwningKey {path_literal}")
    if prune:
        lines.append("")
        lines.append("# keys this transaction created and left empty")
        lines.extend(prune)
    lines.extend(
        [
            "",
            "Write-Host \"Restored $restored value(s); removed $removed.\"",
            "Write-Host 'Open a new Explorer window to see the restored menu.'",
            "",
        ]
    )
    return "\r\n".join(lines)


# ─── History ─────────────────────────────────────────────────────────────────


def history(*, store: Store | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """Recent transactions, newest first (read-only)."""
    return (store or Store()).list_transactions(limit=limit)


def status(*, store: Store | None = None) -> dict[str, Any]:
    """Backup/rollback readiness for the header of the CLI and the OS page."""
    store = store or Store()
    transactions = store.list_transactions(limit=200)
    latest = next((t for t in transactions if t.get("status") in ("verified", "applied")), None)
    rolled = {t.get("rollback_of") for t in transactions if t.get("status") == "rolled_back"}
    return {
        "data_dir": str(store.root),
        "transactions": len(transactions),
        "last_applied": latest,
        "rollback_available": bool(latest) and latest.get("id") not in rolled,
        "snapshots": len(list(store.snapshots.glob("*.json"))),
        "recovery_scripts": len(list(store.recovery.glob("*.ps1"))),
        "custom_profiles": len(store.load_custom_profiles()),
    }
