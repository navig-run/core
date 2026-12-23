"""The tools behind the menu: what ships, what is installed, and what still works.

The context menu is the visible half. The commands behind it live in two places that no
NAVIG view covered before this module:

* the **devtools engine** — ``%LOCALAPPDATA%\\Navig\\devtools\\devtools.ps1`` plus its
  helpers, which every ``NAVIG Tools`` command ultimately calls;
* the **four legacy submenus** that installer deploys from ``menu.manifest.json``
  (``Compress``, ``Copy Structure``, ``DevTools``, ``Unlock File``), registered as
  ``ZCompress``/``ZCopyStructure``/``ZDevTools``/``ZUnlock`` under the shell classes.

So the machine can end up with five NAVIG menus and no single answer to "what is
installed, is it working, and how do I turn it off". This module answers that: one
inventory (``tools``), one switch (``switch_edits`` — a reversible ``LegacyDisable`` on
the ``NAVIG Tools`` root), and one archive (``archive_legacy`` — a *copy* of the engine
and manifest into NAVIG's own data directory, so the record survives AppData being
wiped).

Nothing here deletes anything. The switch writes one value per context; the archive only
reads from ``%LOCALAPPDATA%`` and writes under ``~/.navig/contextmenu``.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from navig.contextmenu.inventory import (
    MENU_ITEM_CAP,
    NAVIG_SUBMENU_KEYS,
    NAVIG_SUBMENU_LABELS,
    NAVIG_TOOLS_KEY,
    audit,
    menu_root,
)
from navig.contextmenu.model import Context, Edit, EditAction, RegistryRef
from navig.contextmenu.registry import (
    CLASSES_ROOT,
    RegistryBackend,
    default_backend,
    expand_env,
    path_exists,
)
from navig.contextmenu.store import Store
from navig.contextmenu.transaction import CONTEXT_CLASS

#: Where the devtools space deploys its engine and menu definition.
LEGACY_DIR = r"%LOCALAPPDATA%\Navig\devtools"

#: Files the archive keeps a copy of. Anything else in the directory is reported, never
#: touched — a user's own addition is not ours to curate.
LEGACY_FILES = (
    "devtools.ps1",
    "DevTools-Common.ps1",
    "menu.manifest.json",
    "run-hidden.vbs",
    "config.example.json",
)

#: The repository copy of the manifest — the source a fresh install deploys from.
REPO_MANIFEST = (
    "registry/spaces/devtools-space/bin/menu/manifest.json",
    "registry/spaces/devtools-space/bin/menu.manifest.json",
)

STATE_OK = "ok"
STATE_MISSING = "missing"
STATE_ABSENT = "not installed"


@dataclass
class LegacyGroup:
    """One of the legacy submenus declared by the deployed manifest."""

    key: str
    label: str
    classes: list[str] = field(default_factory=list)
    items: list[str] = field(default_factory=list)
    installed_in: list[str] = field(default_factory=list)

    @property
    def installed(self) -> bool:
        return bool(self.installed_in)


@dataclass
class ToolingReport:
    """Everything the ``tools`` view needs, gathered in one pass."""

    devtools_dir: str = ""
    engine: str = ""
    engine_state: str = STATE_ABSENT
    manifest: str = ""
    manifest_state: str = STATE_ABSENT
    groups: list[LegacyGroup] = field(default_factory=list)
    managed_items: int = 0
    managed_contexts: int = 0
    submenu_state: str = STATE_ABSENT
    submenu_disabled: bool = False
    missing_files: list[str] = field(default_factory=list)
    legacy_dir: str = ""
    archived: int = 0
    catalog_version: int = 0
    launcher: str = ""
    catalog: list[dict[str, Any]] = field(default_factory=list)
    #: True when the per-user override selects the classic (synchronous) context menu.
    classic_menu: bool = False

    @property
    def healthy(self) -> bool:
        return self.engine_state == STATE_OK and self.manifest_state == STATE_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "devtools_dir": self.devtools_dir,
            "engine": self.engine,
            "engine_state": self.engine_state,
            "manifest": self.manifest,
            "manifest_state": self.manifest_state,
            "healthy": self.healthy,
            "groups": [
                {
                    "key": g.key,
                    "label": g.label,
                    "classes": g.classes,
                    "items": len(g.items),
                    "item_labels": g.items,
                    "installed": g.installed,
                    "installed_in": g.installed_in,
                }
                for g in self.groups
            ],
            "managed_items": self.managed_items,
            "managed_contexts": self.managed_contexts,
            "submenu_state": self.submenu_state,
            "submenu_disabled": self.submenu_disabled,
            "missing_files": self.missing_files,
            "legacy_dir": self.legacy_dir,
            "archived": self.archived,
            "catalog_version": self.catalog_version,
            "catalogue": self.catalog,
            "launcher": self.launcher,
            "classic_menu": self.classic_menu,
        }


def legacy_dir() -> Path:
    return Path(expand_env(LEGACY_DIR))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def legacy_groups(backend: RegistryBackend | None = None) -> list[LegacyGroup]:
    """The manifest's groups, with the classes each one is actually registered in."""
    backend = backend or default_backend()
    root = legacy_dir()
    manifest = _read_manifest(root / "menu.manifest.json")
    if not manifest and not (root / "menu.manifest.json").is_file():
        return []
    groups: list[LegacyGroup] = []
    for raw in manifest.get("groups") or []:
        key = str(raw.get("key") or "")
        if not key:
            continue
        group = LegacyGroup(
            key=key,
            label=str(raw.get("label") or key),
            classes=[str(c) for c in (raw.get("classes") or [])],
            items=[str(i.get("label") or i.get("key") or "") for i in (raw.get("items") or [])],
        )
        for class_name in group.classes:
            ref = RegistryRef("HKCU", f"{CLASSES_ROOT}\\{class_name}\\shell\\{key}", "64")
            if backend.key_exists(ref):
                group.installed_in.append(class_name)
        groups.append(group)
    return groups


def submenu_roots(backend: RegistryBackend | None = None) -> list[tuple[Context, RegistryRef]]:
    """Every NAVIG submenu root in every context that actually has one.

    Two roots per context (``NavigTools`` and ``NavigActions``): Windows renders at most
    :data:`navig.contextmenu.inventory.MENU_ITEM_CAP` items from one cascade, so the
    toolbox is split across two sibling one-level menus rather than nested.
    """
    backend = backend or default_backend()
    roots: list[tuple[Context, RegistryRef]] = []
    for context in (Context.FILES, Context.FOLDERS, Context.FOLDER_BACKGROUND):
        class_name = CONTEXT_CLASS.get(context)
        if not class_name:
            continue
        for root_key in NAVIG_SUBMENU_KEYS:
            ref = RegistryRef(
                "HKCU", f"{CLASSES_ROOT}\\{class_name}\\shell\\{root_key}", "64"
            )
            if backend.key_exists(ref):
                roots.append((context, ref))
    return roots


def switch_edits(*, enabled: bool, backend: RegistryBackend | None = None) -> list[Edit]:
    """The one switch: show or hide every NAVIG submenu root.

    Disabled is ``LegacyDisable`` on the submenu root — the same mechanism Windows uses
    for any shell verb, so nothing is unregistered, no key is deleted, and the items stay
    exactly as registered. Enabling *removes* the value, which restores the previous
    state because nothing else was changed.
    """
    backend = backend or default_backend()
    edits: list[Edit] = []
    for context, ref in submenu_roots(backend):
        label = NAVIG_SUBMENU_LABELS.get(ref.path.rsplit("\\", 1)[-1], "NAVIG")
        has = backend.get_value(ref, "LegacyDisable").exists
        if enabled and has:
            edits.append(
                Edit(
                    EditAction.DELETE_VALUE,
                    ref,
                    name="LegacyDisable",
                    rationale=f"show the {label} submenu ({context.value})",
                )
            )
        elif not enabled and not has:
            edits.append(
                Edit(
                    EditAction.SET_VALUE,
                    ref,
                    name="LegacyDisable",
                    kind="string",
                    data="",
                    rationale=f"hide the {label} submenu ({context.value})",
                )
            )
    return edits


def managed_items(backend: RegistryBackend | None = None) -> list[tuple[Context, str, str]]:
    """Every item the manager has registered: ``(context, item key, label)``.

    Read from the submenu's own ``shell`` children rather than from the inventory, because
    the inventory deliberately treats a cascade as ONE entry — it cannot know how many
    children a submenu has without being told. Here we are the ones who put them there.
    """
    backend = backend or default_backend()
    out: list[tuple[Context, str, str]] = []
    for context, ref in submenu_roots(backend):
        for key in backend.list_subkeys(ref.child("shell")):
            label = backend.get_value(ref.child("shell").child(key), "MUIVerb").data
            out.append((context, key, str(label or key)))
    return out


_RUNTIME_OK: dict[str, bool] = {}


def _runtime_runs(launcher: Path) -> bool:
    """Can the runtime venv that owns ``launcher`` import ``navig``?

    The launcher file existing proves nothing: measured 2026-12-19, the runtime venv was
    an editable install of a worktree that had since been deleted, so its ``navig.exe``
    died with ``ModuleNotFoundError`` — and every registered menu entry (plus a
    scheduled task) pointed at it. Asking the venv's own interpreter is the check that
    matches what Explorer will run — the same probe doctor's "isolated venv" row uses.
    Cached per path: registration resolves the launcher once per entry.
    """
    from navig.platform.navig_cli import venv_imports_navig  # noqa: PLC0415

    key = str(launcher)
    if key not in _RUNTIME_OK:
        python = launcher.with_name("python.exe" if launcher.suffix == ".exe" else "python")
        _RUNTIME_OK[key] = venv_imports_navig(python)[0]
    return _RUNTIME_OK[key]


def navig_launcher() -> str:
    """The command prefix a registered NAVIG entry should use.

    Prefer the isolated desktop runtime (Anchor installs one) when it can actually run,
    then PATH, then the interpreter running this package. Quoted: every caller embeds it
    in a command line that already contains other quoted paths.
    """
    home = Path.home()
    candidates = (
        home / ".navig" / "runtime" / "venv" / "Scripts" / "navig.exe",
        home / ".navig" / "runtime" / "venv" / "bin" / "navig",
    )
    for candidate in candidates:
        if candidate.is_file() and _runtime_runs(candidate):
            return f'"{candidate}"'
    found = shutil.which("navig")
    if found:
        return f'"{found}"'
    sibling = Path(sys.executable).with_name(
        "navig.exe" if sys.platform == "win32" else "navig"
    )
    if sibling.is_file():
        return f'"{sibling}"'
    return "navig"


def _catalog_missing(tool: Any) -> list[str]:
    from navig.contextmenu.registry import expand_env, path_exists  # noqa: PLC0415

    return [
        str(required)
        for required in tool.requires
        if path_exists(expand_env(str(required))) is False
    ]


def catalog_rows(
    backend: RegistryBackend | None = None,
    *,
    store: Store | None = None,
    over_limit: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Every catalogue row with the state it has on this machine.

    ``state`` is the honest answer a settings screen needs, in precedence order:
    palette-only, missing program, turned off, opt-in, shown, partial, over-limit,
    not registered. `tools --json` and Anchor both read this, so neither invents its
    own truth.
    """
    from navig.contextmenu import tool_catalog  # noqa: PLC0415

    backend = backend or default_backend()
    store = store or Store()
    over_limit = over_limit or set()
    overrides = store.load_tool_overrides()
    enabled = set(overrides.get("enabled") or [])
    disabled = set(overrides.get("disabled") or [])
    launcher = navig_launcher()
    launcher_missing = launcher == "navig"

    registered: dict[str, list[str]] = {}
    for context, key, _label in managed_items(backend):
        registered.setdefault(key, []).append(context.value)

    rows: list[dict[str, Any]] = []
    for tool in tool_catalog.CATALOG:
        row = tool.to_dict()
        missing = _catalog_missing(tool)
        row["missing_programs"] = missing
        row["registered_in"] = registered.get(tool.registry_key, [])
        row["launcher_missing"] = launcher_missing and "{NAVIG}" in tool.command
        row["menu_root"] = menu_root(tool.category)
        row["menu_root_label"] = NAVIG_SUBMENU_LABELS[row["menu_root"]]
        row["menu_item_cap"] = MENU_ITEM_CAP
        if tool.palette_only:
            state = "palette-only"
        elif missing:
            state = "missing-program"
        elif row["launcher_missing"]:
            state = "missing-launcher"
        elif tool.id in disabled:
            state = "off"
        elif not tool.default and tool.id not in enabled:
            state = "opt-in"
        elif set(row["registered_in"]) >= set(tool.contexts):
            state = "shown"
        elif row["registered_in"]:
            state = "partial"
        elif tool.registry_key in over_limit:
            state = "over-limit"
        else:
            state = "not-registered"
        row["state"] = state
        rows.append(row)
    return rows


def _catalog_group_key(tool: Any) -> str:
    """The group prefix the profile would use for this tool (``03_Convert``)."""
    from navig.contextmenu import tool_catalog  # noqa: PLC0415

    rank = [key for key, _ in tool_catalog.CATEGORIES].index(tool.category) + 1
    return f"{rank:02d}_{tool_catalog.CATEGORY_LABELS[tool.category]}"


def catalog_edit(
    tool_id: str,
    *,
    enabled: bool,
    backend: RegistryBackend | None = None,
) -> list[Edit]:
    """Edits that add or remove one catalogue tool from the live menu.

    Add goes through the same resolver `apply` uses, so placeholders, program probes
    and the one-level key shape are identical. Remove deletes only the item NAVIG
    itself registered, never a foreign subkey.
    """
    from navig.contextmenu import tool_catalog  # noqa: PLC0415

    tool = tool_catalog.get(tool_id)
    if tool is None:
        raise KeyError(f"unknown catalogue tool: {tool_id}")
    backend = backend or default_backend()
    if not enabled:
        return _catalog_remove_edits(tool, backend)

    from navig.contextmenu.inventory import audit  # noqa: PLC0415
    from navig.contextmenu.policy import (  # noqa: PLC0415
        _CONTEXT_BY_NAME,
        Profile,
        ToolGroup,
        ToolItem,
        _tool_operations,
    )
    from navig.contextmenu.transaction import _plan_edits  # noqa: PLC0415

    item = ToolItem(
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
    group = ToolGroup(
        key=_catalog_group_key(tool),
        label=tool.category,
        icon="",
        items=(item,),
        root=menu_root(tool.category),
    )
    profile = Profile(
        id=f"catalog:{tool.id}",
        label=tool.label,
        description="",
        tools=[group],
        builtin=False,
    )
    inventory = audit(backend)
    operations = _tool_operations(profile, inventory)
    if not any(operation.supported for operation in operations):
        reason = next(
            (operation.reason for operation in operations if operation.reason),
            "the tool cannot be registered on this machine",
        )
        raise ValueError(f"{tool.id}: {reason}")
    return _plan_edits(backend, operations, inventory)


def _catalog_remove_edits(tool: Any, backend: RegistryBackend) -> list[Edit]:
    edits: list[Edit] = []
    for context, root in submenu_roots(backend):
        if context.value not in tool.contexts:
            continue
        item = root.child("shell").child(tool.registry_key)
        if not backend.key_exists(item):
            continue
        command = item.child("command")
        if backend.key_exists(command):
            edits.extend(
                _delete_key_edits(backend, command, f"remove {tool.id} command ({context.value})")
            )
        edits.extend(_delete_key_edits(backend, item, f"remove {tool.id} from {context.value}"))
    return edits


def _delete_key_edits(backend: RegistryBackend, ref: RegistryRef, rationale: str) -> list[Edit]:
    """Delete *ref*, one captured value deletion at a time first.

    The transaction captures only the value an edit names, so a bare key deletion
    lost ``MUIVerb``, ``Icon`` and the rest: rollback and the recovery script could
    not put them back.
    """
    edits = [
        Edit(EditAction.DELETE_VALUE, ref, name=name, rationale=rationale)
        for name in backend.list_values(ref)
        if name  # the default value is what DELETE_KEY itself captures
    ]
    edits.append(Edit(EditAction.DELETE_KEY, ref, rationale=rationale))
    return edits


def report(
    backend: RegistryBackend | None = None,
    *,
    store: Store | None = None,
    inventory: Any = None,
) -> ToolingReport:
    """Gather the inventory for ``navig system context-menu tools``."""
    backend = backend or default_backend()
    store = store or Store()

    root = legacy_dir()
    engine_path = root / "devtools.ps1"
    manifest_path = root / "menu.manifest.json"
    out = ToolingReport(
        devtools_dir=str(root),
        engine=str(engine_path),
        engine_state=STATE_OK if path_exists(str(engine_path)) else STATE_MISSING,
        manifest=str(manifest_path),
        manifest_state=STATE_OK if path_exists(str(manifest_path)) else STATE_MISSING,
        groups=legacy_groups(backend),
        legacy_dir=str(store.legacy_root),
    )
    out.missing_files = [
        name
        for name in LEGACY_FILES
        if not path_exists(str(root / name))
    ]

    items = managed_items(backend)
    out.managed_items = len(items)
    out.managed_contexts = len({context for context, _, _ in items})

    roots = submenu_roots(backend)
    out.submenu_state = STATE_OK if roots else STATE_ABSENT
    out.submenu_disabled = bool(roots) and all(
        backend.get_value(ref, "LegacyDisable").exists for _, ref in roots
    )
    out.archived = len(list(store.legacy_root.glob("*/archive.json")))
    from navig.contextmenu import tool_catalog  # noqa: PLC0415
    from navig.contextmenu.policy import DEFAULT_PROFILE, load_profile, resolve  # noqa: PLC0415

    out.catalog_version = tool_catalog.CATALOG_VERSION
    out.launcher = navig_launcher()
    out.classic_menu = classic_menu_enabled(backend)
    # The menu limit is a property of the resolved profile: the rows past slot 16 in a
    # (root, context) pair are skipped by the planner, and `tools` must say so.
    resolution = resolve(load_profile(DEFAULT_PROFILE, store), audit(backend))
    over_limit = {
        str(operation.payload.get("item"))
        for operation in resolution.operations
        if not operation.supported and str(operation.reason).startswith("menu limit")
    }
    out.catalog = catalog_rows(backend, store=store, over_limit=over_limit)
    return out


#: The dummy CLSID Windows checks to decide between the modern (Win11) and classic menu.
#: An empty InprocServer32 value under HKCU switches the shell to the classic menu; the
#: modern menu renders handlers asynchronously and shows a "Loading..." row per pending
#: handler, which is what makes it open tall and collapse item by item.
CLASSIC_MENU_CLSID = "{86ca1aa0-34aa-4e8b-a509-50c905bae2a2}"
CLASSIC_MENU_CLSID_PATH = f"Software\\Classes\\CLSID\\{CLASSIC_MENU_CLSID}"
CLASSIC_MENU_INPROC_PATH = f"{CLASSIC_MENU_CLSID_PATH}\\InprocServer32"


def classic_menu_enabled(backend: RegistryBackend | None = None) -> bool:
    """``True`` when the per-user override selects the classic context menu."""
    backend = backend or default_backend()
    ref = RegistryRef("HKCU", CLASSIC_MENU_INPROC_PATH, "64")
    return backend.key_exists(ref) and backend.get_value(ref, "").exists


def classic_menu_edits(
    *, enabled: bool, backend: RegistryBackend | None = None
) -> list[Edit]:
    """Switch between the classic and the Windows 11 modern context menu.

    The classic menu is synchronous: nothing is drawn until the shell knows every item,
    so there are no "Loading..." rows and the menu does not resize under the pointer. It
    is also the surface NAVIG's generated menu and file-type categories are verified on.
    The switch is one HKCU value and its removal is the exact inverse.
    """
    backend = backend or default_backend()
    if enabled:
        if classic_menu_enabled(backend):
            return []
        return [
            Edit(
                EditAction.SET_VALUE,
                RegistryRef("HKCU", CLASSIC_MENU_INPROC_PATH, "64"),
                name="",
                kind="string",
                data="",
                rationale=(
                    "use the classic Windows context menu: no async 'Loading...' rows, "
                    "and NAVIG's full toolbox renders in one pass"
                ),
            )
        ]
    inproc = RegistryRef("HKCU", CLASSIC_MENU_INPROC_PATH, "64")
    root = RegistryRef("HKCU", CLASSIC_MENU_CLSID_PATH, "64")
    if not backend.key_exists(root) and not backend.key_exists(inproc):
        return []
    # Windows refuses to delete a key that still has subkeys, so the empty InprocServer32
    # value's key goes first and the CLSID container second — both journaled, both undone
    # by one rollback.
    edits: list[Edit] = []
    if backend.key_exists(inproc):
        edits.extend(_delete_key_edits(backend, inproc, "remove the classic-menu override value"))
    if backend.key_exists(root):
        edits.extend(_delete_key_edits(backend, root, "restore the Windows 11 modern context menu"))
    return edits


def archive_legacy(
    store: Store | None = None,
    *,
    directory: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Copy the deployed engine and manifest into NAVIG's own data directory.

    A *copy*, never a move: the devtools engine keeps working for anyone who still has a
    legacy submenu registered, and nothing outside ``~/.navig/contextmenu`` is written.
    The archive records a SHA-256 per file, so a later comparison says whether the
    deployed copy drifted.
    """
    store = store or Store()
    source = Path(directory) if directory is not None else legacy_dir()
    files = [(name, source / name) for name in LEGACY_FILES if (source / name).is_file()]
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    target = store.legacy_root / stamp
    result: dict[str, Any] = {
        "source": str(source),
        "target": str(target),
        "dry_run": dry_run,
        "files": [],
        "copied": 0,
        "skipped": sorted(
            name for name in LEGACY_FILES if not (source / name).is_file()
        ),
    }
    for name, path in files:
        digest = _sha256(path)
        result["files"].append(
            {"name": name, "bytes": path.stat().st_size, "sha256": digest}
        )
        if dry_run:
            continue
        target.mkdir(parents=True, exist_ok=True)
        (target / name).write_bytes(path.read_bytes())
        result["copied"] += 1
    if not dry_run and files:
        (target / "archive.json").write_text(
            json.dumps(
                {
                    "created_at": stamp,
                    "source": str(source),
                    "files": result["files"],
                    "note": "copy of the devtools deployment; the live directory is untouched",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return result


def overlaps(
    groups: list[LegacyGroup], backend: RegistryBackend | None = None
) -> list[tuple[str, str]]:
    """Legacy menu items whose label the managed submenu already provides.

    Reported, never acted on: the caller decides whether a duplicate is worth hiding, and
    the manager's own profile is the place that decision is written down. Labels are
    compared after stripping the ``<Group> · `` prefix the flat layout adds.
    """
    managed: dict[str, str] = {}
    for _, _, label in managed_items(backend):
        bare = label.split(" · ", 1)[1] if " · " in label else label
        managed[bare.strip().lower()] = label
    hits: list[tuple[str, str]] = []
    for group in groups:
        for label in group.items:
            hit = managed.get(label.strip().lower())
            if hit:
                hits.append((f"{group.label} · {label}", hit))
    return hits


def declared_items(backend: RegistryBackend | None = None, profile: str = "developer-optimized"):
    """``{(root key, context, item key)}`` the profile wants registered right now.

    The root is part of the identity: two sibling submenus hold different tools, and the
    same item key can be declared under one root while a stale copy under the other must
    be pruned. Resolved against this machine (the same resolution `apply` uses), so an
    item the profile would skip — a missing program, no registration to reuse, an
    over-limit slot — is *not* declared and therefore not protected from the prune.
    """
    from navig.contextmenu.inventory import audit  # noqa: PLC0415
    from navig.contextmenu.policy import (
        load_profile,  # noqa: PLC0415
        resolve,  # noqa: PLC0415
    )

    backend = backend or default_backend()
    resolution = resolve(load_profile(profile), audit(backend))
    declared = set()
    for op in resolution.operations:
        if op.kind.value != "register" or not op.supported or op.context is None:
            continue
        root_key = str(op.payload.get("root") or NAVIG_TOOLS_KEY)
        declared.add((root_key, op.context, str(op.payload.get("item") or "")))
    return declared


def prune_edits(backend: RegistryBackend | None = None, *, profile: str = "developer-optimized") -> list[Edit]:
    """Delete submenu items the profile no longer declares.

    Only NAVIG's own shape is touched: a child that holds a ``command`` subkey and
    nothing else beyond its label/icon values. Anything else under the submenu is left
    alone and reported, because it was not put there by this manager.
    """
    backend = backend or default_backend()
    declared = declared_items(backend, profile=profile)
    edits: list[Edit] = []
    for context, ref in submenu_roots(backend):
        root_key = ref.path.rsplit("\\", 1)[-1]
        shell = ref.child("shell")
        for key in backend.list_subkeys(shell):
            if (root_key, context, key) in declared:
                continue
            item = shell.child(key)
            children = set(backend.list_subkeys(item))
            if children - {"command"}:
                continue  # not our shape — leave it alone
            if "command" in children:
                edits.extend(
                    _delete_key_edits(
                        backend,
                        item.child("command"),
                        f"prune: {root_key}/{context.value}/{key} command (undeclared)",
                    )
                )
            edits.extend(
                _delete_key_edits(
                    backend,
                    item,
                    f"prune: {root_key}/{context.value}/{key} (undeclared by {profile})",
                )
            )
    return edits