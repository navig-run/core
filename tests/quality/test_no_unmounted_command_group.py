"""Guard: a command group that nothing mounts is a feature no user can reach.

A ``commands/`` module can define a Typer app, decorate commands onto it, ship tests for
it, and still be **invisible** — because nothing ever mounts the app onto the CLI. The code
looks wired from the inside: the decorators are there, the functions are referenced by
Typer itself, and a reader scanning the file sees a finished command group.

Measured 2026-09-05 across every ``commands/`` module in core and every plugin:

    navig contribute      `contribute_app`, 2 commands   -> MOUNTED
    navig tools           `tools_app`, 3 commands        -> MOUNTED
    navig tailscale       `tailscale_app`, 3 commands    -> MOUNTED
    navig space context   `spaces_context_app`, 2 cmds   -> DELETED, see below

**Ten commands no user can invoke.** All four were confirmed at runtime: every one of
`navig contribute|tools|tailscale|space context --help` answers "No such command".
`contribute.py` is not abandoned either — 4 commits, last touched five weeks before this
was written, and TWO test files exercise it. Written, tested, and never wired: the shape a
passing suite cannot see, because the tests import the module directly and never ask
whether the CLI mounts it.

**The fourth was DELETED, and it is the one that pays for this guard.** `spaces.py` was
not an unwired feature — it was a *removed* module still on disk. Three independent
signals agreed, and no single one of them was visible from the file itself:

  * `migrations/workspace_to_spaces.ensure_no_stale_spaces_registration` **aborts
    startup** if any command routes to `navig.commands.spaces`, calling it the "removed
    module" and saying to route to `navig.commands.space` instead;
  * `registration.py` **already does** — `"spaces": ("navig.commands.space", "space_app")`
    — so `navig spaces` has been reaching the canonical app all along;
  * every verb was already superseded: `space switch` (the canonical writer, via
    `set_active_working_dir`), `space use` ("compatibility alias for switch"), `space list`.

So mounting it — the fix applied to the other three — would have **bricked the CLI on
boot**. Its own code showed the same story: `use` wrote `spaces.active`, the legacy key
`space switch` actively REMOVES; the callback read that dead key back with a default of
`"personal"`; and its help promised "personal, workspace, and studio" while validating
against `CANONICAL_SPACES`, which contains **none of those three** — so all three
advertised values would have been rejected by the command advertising them.

⚠ The lesson for the next entry: **an unmounted group is not automatically an unwired
feature.** Ask what the tree says about the module before deciding, because "mount it"
and "delete it" are opposite fixes and the file alone cannot tell you which applies.

⚠ The detector took FIVE measured corrections, and each one matters if you edit it:

1. **A decorated function needs no reference.** Typer registers by decorator, so
   ``@photos_app.command("events")`` wires ``photos_events_cmd`` with zero mentions of that
   name anywhere. A "is this function referenced?" rule reported 9 dead commands, 6 of them
   perfectly live.
2. **A sub-app is mounted inside its OWN module.** `flow_template_app` is mounted by
   ``flow_app.add_typer(flow_template_app, ...)`` in the same file, so requiring an
   EXTERNAL reference reported 30 unreachable apps — including `navig flow template list`,
   which demonstrably works.
3. **A plugin app is mounted by an ENTRY POINT**, not by `add_typer`:
   ``[project.entry-points."navig.commands"] social = "…:social_app"``. Sixteen plugin
   pyprojects declare them; ignoring those reported every plugin's command group as dead.
4. **A reference from a TEST is not a mount** — and this guard's own docstring names the
   apps it reports, so counting tests made it suppress its own findings. Excluding tests
   surfaced two MORE real ones (`tailscale`, `spaces context`) that had been hidden by
   their own test files. The write-up must never change the verdict.
5. Only after all four does the answer come down to 4 — each confirmed by actually running
   the CLI, which is the ground truth a static rule only approximates.
6. **A mount names a MODULE, not just an attribute.** Matching bare names let one
   registered `app` claim every command module whose group is called `app`, and wiki.py's
   `links_app` hid the legacy `commands/links.py`. Mounts are keyed by (module, attr) now,
   following imports, `sys.modules` shims and same-file rebindings; an `add_typer`
   argument whose origin cannot be resolved still matches by name, toward silence.

So the rule errs toward SILENCE: any of `add_typer`, an external reference, or an entry
point counts as mounted. A group this guard flags is one that three independent mounting
mechanisms all failed to claim.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

REPO = Path(__file__).resolve().parents[3]

SKIP_DIRS = {"node_modules", "venv", "site-packages", "__pycache__", "dist", "build", ".archive"}
SEARCH_ROOTS = ("core", "plugins", "private")

# Command groups that are deliberately not mounted, each with the reason. An entry here is
# a PRODUCT decision left open (wire it, or delete it) — not a suppression, and not a place
# to park a group someone forgot about. `test_allowlist_entries_are_still_unmounted` deletes
# any entry that becomes reachable, so wiring one of these fails until the entry goes too.
NOT_MOUNTED_ON_PURPOSE: dict[str, str] = {
    # Surfaced once mounts were keyed by module: wiki.py's own `links_app` had been
    # claiming it by name. Superseded by `navig.commands.links_alias` (-> navig-bookmarks)
    # and kept one release only because its tests pin behaviour the plugin re-implements;
    # it goes with `navig.memory.links_db`.
    "core/navig/commands/links.py:links_app": "legacy, replaced by links_alias; one release",
}

# Vacuity floors. Measured today: 197 command apps, 71 distinct add_typer targets,
# 16 plugin pyprojects declaring navig.commands entry points.
MIN_APPS = 150
MIN_ADD_TYPER_TARGETS = 40
MIN_ENTRY_POINT_APPS = 10


# Every pass parses the same ~2k files; one parse per distinct text keeps the guard cheap.
_parse = lru_cache(maxsize=None)(ast.parse)


@lru_cache(maxsize=1)
def _source_files() -> Mapping[Path, str]:
    """Every .py/.toml under the search roots, read once per process (read-only view)."""
    found: dict[Path, str] = {}
    for root in SEARCH_ROOTS:
        base = REPO / root
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in SKIP_DIRS]
            for name in filenames:
                if not name.endswith((".py", ".toml")):
                    continue
                path = Path(dirpath, name)
                try:
                    found[path] = path.read_text(encoding="utf-8", errors="replace")
                except OSError:  # pragma: no cover - unreadable file is another guard's job
                    continue
    return MappingProxyType(found)


def _is_typer_call(value: ast.expr) -> bool:
    """``Typer(...)`` under any import style: bare, ``typer.Typer`` or an alias (``_t.Typer``)."""
    if not isinstance(value, ast.Call):
        return False
    func = value.func
    return (isinstance(func, ast.Name) and func.id == "Typer") or (
        isinstance(func, ast.Attribute) and func.attr == "Typer"
    )


def _command_apps(sources: Mapping[Path, str]) -> list[tuple[Path, str, int]]:
    """Every ``X = typer.Typer(...)`` in a commands/ module that has commands on it."""
    apps: list[tuple[Path, str, int]] = []
    for path, text in sources.items():
        if path.suffix != ".py" or path.parent.name != "commands":
            continue
        try:
            tree = _parse(text)
        except SyntaxError:  # pragma: no cover
            continue
        counts: dict[str, int] = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and _is_typer_call(node.value):
                    counts[target.id] = 0
        if not counts:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                src = ast.unparse(dec)
                for app in counts:
                    if src.startswith(f"{app}.command"):
                        counts[app] += 1
        apps += [(path, app, n) for app, n in counts.items() if n]
    return apps


def _is_test_path(path: Path) -> bool:
    return "tests" in path.parts or path.name.startswith("test_")


def _product_sources(sources: dict[Path, str]) -> dict[Path, str]:
    """Sources minus tests: an ``add_typer`` in a test harness mounts nothing a user can run."""
    return {p: t for p, t in sources.items() if not _is_test_path(p)}


def _module_name(path: Path) -> str:
    """The dotted import name of ``path``: relative to the nearest directory holding a
    ``pyproject.toml`` (its ``src/`` when it has one). Walking ``__init__.py`` files would
    stop short at an implicit namespace package such as ``navig_voice/commands/``."""
    root = path.parent
    while not (root / "pyproject.toml").is_file() and root != root.parent:
        root = root.parent
    if (root / "src").is_dir() and (root / "src") in path.parents:
        root = root / "src"
    rel = path.relative_to(root).with_suffix("").parts
    if rel and rel[-1] == "__init__":
        rel = rel[:-1]
    return ".".join(rel)


def _resolve_from(path: Path, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    package = _module_name(path).split(".")
    if path.stem != "__init__":
        package = package[:-1]
    base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
    return ".".join([*base, *([node.module] if node.module else [])])


# A mount is (defining module, attribute). Mounting one module's `app` mounts THAT `app`,
# not every module that happens to call its group `app` -- a bare-name match let one
# registered `app` hide every unregistered one. `ANY` is the fallback for an add_typer
# argument whose origin cannot be resolved: it matches the name in any module, so an
# unresolvable mount still errs toward silence.
ANY = "*"
Mount = tuple[str, str]


def _imports(path: Path, tree: ast.AST) -> tuple[dict[str, Mount], dict[str, str]]:
    """``(names, modules)``: local name -> (module, attr) and local alias -> module."""
    names: dict[str, Mount] = {}
    modules: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = _resolve_from(path, node)
            for alias in node.names:
                local = alias.asname or alias.name
                names[local] = (source, alias.name)
                # `from navig.commands import space` binds a MODULE too.
                modules.setdefault(local, f"{source}.{alias.name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    modules[alias.asname] = alias.name
    return names, modules


def _add_typer_targets(sources: dict[Path, str]) -> set[Mount]:
    mounts: set[Mount] = set()
    for path, text in _product_sources(sources).items():
        if path.suffix != ".py" or "add_typer" not in text:
            continue
        try:
            tree = _parse(text)
        except SyntaxError:  # pragma: no cover
            continue
        here = _module_name(path)
        names, modules = _imports(path, tree)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_typer"
                and node.args
            ):
                continue
            arg = node.args[0]
            if isinstance(arg, ast.Name):
                mounts.add(names.get(arg.id, (here, arg.id)))
            elif isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
                module = modules.get(arg.value.id)
                mounts.add((module, arg.attr) if module else (ANY, arg.attr))
            elif isinstance(arg, ast.Attribute):
                mounts.add((ANY, arg.attr))
    return mounts


def _entry_point_apps(sources: dict[Path, str]) -> set[Mount]:
    """Apps a pyproject exposes as ``navig.commands`` — the plugin mounting mechanism."""
    mounts: set[Mount] = set()
    for path, text in _product_sources(sources).items():
        if path.name != "pyproject.toml" or "navig.commands" not in text:
            continue
        for match in re.finditer(r'=\s*"([A-Za-z0-9_.]+):([A-Za-z_][A-Za-z0-9_]*)"', text):
            mounts.add((match.group(1), match.group(2)))
    return mounts


def _referenced(sources: dict[Path, str]) -> set[Mount]:
    """(module, attr) pairs product code names: a lazy ``("mod", "attr")`` registration
    tuple, a ``"mod:attr"`` string, an import of the attr, or ``mod.attr`` on an imported
    module -- each one names the defining MODULE, not just the attribute."""
    refs: set[Mount] = set()
    for path, text in _product_sources(sources).items():
        if path.suffix != ".py":
            continue
        for match in re.finditer(
            r"""\(\s*["']([A-Za-z0-9_.]+)["']\s*,\s*["']([A-Za-z_][A-Za-z0-9_]*)["']""", text
        ):
            refs.add((match.group(1), match.group(2)))
        for match in re.finditer(r"""["']([A-Za-z0-9_.]+):([A-Za-z_][A-Za-z0-9_]*)["']""", text):
            refs.add((match.group(1), match.group(2)))
        try:
            tree = _parse(text)
        except SyntaxError:  # pragma: no cover
            continue
        names, modules = _imports(path, tree)
        refs.update(names.values())
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                module = modules.get(node.value.id)
                if module:
                    refs.add((module, node.attr))
    return refs


def _module_aliases(sources: dict[Path, str]) -> dict[str, set[str]]:
    """module -> every module name that resolves to it.

    A core shim that does ``import navig_matrix.commands.matrix as _impl`` and then
    ``sys.modules[__name__] = _impl`` makes ``navig.commands.matrix`` the SAME module as the
    plugin's, so a registration under the shim's name mounts the plugin's app."""
    aliases: dict[str, set[str]] = {}
    for path, text in _product_sources(sources).items():
        if path.suffix != ".py" or "modules[__name__]" not in text:
            continue
        try:
            tree = _parse(text)
        except SyntaxError:  # pragma: no cover
            continue
        _names, modules = _imports(path, tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Subscript)
                and ast.unparse(node.targets[0]).endswith("modules[__name__]")
                and isinstance(node.value, ast.Name)
                and node.value.id in modules
            ):
                aliases.setdefault(modules[node.value.id], set()).add(_module_name(path))
    return aliases


def _local_aliases(text: str, app: str) -> set[str]:
    """``app`` plus every module-level ``other = app`` rebinding (``crash_app = app``)."""
    names = {app}
    try:
        tree = _parse(text)
    except SyntaxError:  # pragma: no cover
        return names
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Name)
            and node.value.id == app
        ):
            names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    return names


def _is_mounted(modules: set[str], apps: set[str], mounts: set[Mount]) -> bool:
    return any(
        (module, app) in mounts or (ANY, app) in mounts for module in modules for app in apps
    )


def _unmounted(sources: dict[Path, str] | None = None) -> list[str]:
    sources = _source_files() if sources is None else sources
    apps = _command_apps(sources)
    # A reference from TEST code is not a mount — and this guard's own docstring names the
    # apps it reports, so counting tests made it suppress its own findings. Same shape as a
    # guard tripping on prose: the write-up must not change the verdict.
    mounted = _add_typer_targets(sources) | _entry_point_apps(sources) | _referenced(sources)
    aliases = _module_aliases(sources)

    findings: list[str] = []
    for path, app, count in apps:
        module = _module_name(path)
        modules = {module, *aliases.get(module, ())}
        if _is_mounted(modules, _local_aliases(sources[path], app), mounted):
            continue
        rel = path.relative_to(REPO).as_posix() if path.is_relative_to(REPO) else path.as_posix()
        findings.append(f"{rel}:{app} ({count} command(s))")
    return findings


def _key(finding: str) -> str:
    return finding.split(" (")[0]


def test_every_command_group_is_mounted_somewhere() -> None:
    findings = _unmounted()
    unexplained = sorted(f for f in findings if _key(f) not in NOT_MOUNTED_ON_PURPOSE)
    assert not unexplained, (
        "these command groups define commands that NOTHING mounts — the code reads as "
        "finished and the CLI has no such verb:\n  "
        + "\n  ".join(unexplained)
        + "\n\nMount it (`add_typer`, or a `navig.commands` entry point for a plugin), "
        "delete it, or record it in NOT_MOUNTED_ON_PURPOSE with the reason."
    )


def test_the_detector_still_sees_the_mounting_mechanisms() -> None:
    """Anti-vacuity, one assertion per mechanism.

    Each of the three has already produced a wave of false positives on its own (see the
    module docstring). If one silently stops matching, this guard does not go quiet — it
    goes LOUD, reporting every group that mechanism was mounting. That is the failure mode
    that gets a guard deleted rather than fixed, so catch it here instead.
    """
    sources = _source_files()
    apps = _command_apps(sources)
    assert len(apps) >= MIN_APPS, (
        f"only {len(apps)} command apps found (expected >= {MIN_APPS}) — the Typer idiom "
        "changed, or the walk narrowed."
    )
    discovered = {(p.name, app) for p, app, _ in apps}
    assert ("docker.py", "docker_app") in discovered, (
        "`docker_app = _t.Typer(...)` was not recognised — an aliased typer import hides "
        "its command group from this guard."
    )
    assert len(_add_typer_targets(sources)) >= MIN_ADD_TYPER_TARGETS, (
        "almost no add_typer targets parsed — every sub-app would be reported unmounted."
    )
    assert len(_entry_point_apps(sources)) >= MIN_ENTRY_POINT_APPS, (
        "no navig.commands entry points parsed — every PLUGIN command group would be "
        "reported unmounted."
    )


def test_an_add_typer_in_a_test_file_mounts_nothing() -> None:
    """A test (or this guard's docstring) quoting ``add_typer(x_app, ...)`` is not a mount."""
    sources = {
        REPO / "core" / "navig" / "cli" / "main.py": "app.add_typer(real_app, name='real')",
        REPO / "core" / "tests" / "test_x.py": "app.add_typer(ghost_app, name='ghost')",
    }
    mounted = {app for _module, app in _add_typer_targets(sources)}
    assert "real_app" in mounted
    assert "ghost_app" not in mounted


def test_allowlist_entries_are_still_unmounted() -> None:
    """An entry that became reachable must be deleted, or it grants itself forever."""
    live = {_key(f) for f in _unmounted()}
    stale = sorted(k for k in NOT_MOUNTED_ON_PURPOSE if k not in live)
    assert not stale, (
        f"these are mounted now (or gone) — remove them from NOT_MOUNTED_ON_PURPOSE: {stale}"
    )


def _fixture(tmp_path: Path, files: dict[str, str]) -> dict[Path, str]:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'fx'\n", encoding="utf-8")
    sources: dict[Path, str] = {}
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        sources[path] = text
    return sources


_GROUP = "import typer\napp = typer.Typer()\n\n@app.command('x')\ndef x():\n    pass\n"


def test_an_add_typer_in_a_test_harness_is_not_a_mount(tmp_path: Path) -> None:
    sources = _fixture(
        tmp_path,
        {
            "pkg/commands/task.py": _GROUP.replace("app", "task_app"),
            "tests/test_task.py": (
                "from pkg.commands.task import task_app\nroot.add_typer(task_app)\n"
            ),
        },
    )
    assert [f.split(":")[-1] for f in _unmounted(sources)] == ["task_app (1 command(s))"]


def test_mounting_one_modules_app_does_not_mount_another_same_named_app(tmp_path: Path) -> None:
    sources = _fixture(
        tmp_path,
        {
            "pkg/commands/diagnose.py": _GROUP,
            "pkg/commands/scale.py": _GROUP,
            "pkg/cli.py": 'MAP = {"scale": ("pkg.commands.scale", "app")}\n',
        },
    )
    findings = _unmounted(sources)
    assert len(findings) == 1 and "pkg/commands/diagnose.py:app" in findings[0], findings

