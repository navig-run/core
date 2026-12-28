"""Modules documented as NOT WIRED must stay that way — or the documentation is a lie.

Three modules in core are fully implemented, heavily tested, and connected to nothing:
``core/model_routing.py`` (222 lines, 158 tests across four files),
``connectors/smart_linker.py``, and ``agent/delegate.py``. Each carries a "NOT WIRED"
warning in its docstring explaining the consequences and the decision still to be made.

A "not wired" note is only useful while it is true, and it goes stale in the dangerous
direction: a reader who believes a live path is dormant will reason about the system
incorrectly. Worse, the dormancy is *why* certain known-odd behaviour inside these
modules was deliberately left alone — `model_routing._coerce_bool` is blacklist-falsy,
`smart_linker.find_related` calls connectors without hydrating their vault token, and
`delegate._run_child` drops the `depth` it is handed so `MAX_AGENT_DEPTH` cannot hold.
Those are safe only while nothing calls them.

So the claim is asserted rather than merely written. If one of these gets wired, this
fails and names the file that did it; the fix is to remove the entry here, delete the
warning block from the module docstring, and revisit what the dormancy was excusing.

Registry-only reachability is deliberately NOT attempted in general. A repo-wide
"module with no non-test importer" scan flags 483 of 1286 modules under core/navig —
registry self-registration, CLI entry points and dynamic imports are invisible to an
AST scan. Precision here comes from naming the two modules explicitly.
"""

from __future__ import annotations

import ast
import functools
import os
from pathlib import Path

import pytest

pytestmark = [pytest.mark.xdist_group("whole_tree_ast_2"), pytest.mark.timeout(300)]

_CORE_NAVIG = Path(__file__).resolve().parents[2] / "navig"

# module path (relative to core/navig) -> public names that would signal a live caller
_DORMANT: dict[str, set[str]] = {
    "core/model_routing.py": {
        "choose_cheap_model_route",
        "get_routing_config",
        "is_simple_turn",
    },
    "connectors/smart_linker.py": {"SmartLinker"},
    # Third of the same shape, and the one whose dormancy is load-bearing for a
    # SAFETY property rather than a quirk: `_run_child` accepts a `depth` argument
    # and never uses it, and `run_agentic` has no depth parameter to carry it, so a
    # child would register its own delegate_task at parent_depth=0 and
    # MAX_AGENT_DEPTH could not hold — delegation would recurse without bound, each
    # level holding a semaphore slot and spending tokens. Nothing calls
    # `register_delegate_tool`, and `register_all_tools` does not include it, so the
    # `delegation` toolset resolves to zero tools today (also pinned, from the other
    # direction, by tests/agent/test_toolset_registry_parity.py's KNOWN_EMPTY entry).
    "agent/delegate.py": {"DelegateTool", "register_delegate_tool", "AgentDepthError"},
    # Fourth: a bridge to a daemon that does not exist. It POSTs to /api/v1/browser/task on
    # port 7421, which nothing in the repository serves -- the "Go browser executor" it was
    # written against was never part of this Python-only core. Its only caller (`navig
    # links open`) silently fell to a plain webbrowser.open on every credentialed link
    # until it was ported onto cdp_actions. Five test files exercise the helpers here, so
    # it stays until an owner decides between deleting it and building its daemon.
    "integrations/browser_orchestrator.py": {"run_browser_task"},
}


def _module_stem(rel_path: str) -> str:
    """``core/model_routing.py`` -> ``model_routing`` (what an import mentions)."""
    return Path(rel_path).stem


_REPO = _CORE_NAVIG.parents[1]
# Every shipped Python root, not just the kernel: a plugin, an app's Python, core/tools or
# private/harbor wiring one of these makes the NOT WIRED warning just as false.
_PRODUCTION_ROOTS = ("core/navig", "core/tools", "plugins", "private", "apps")
_NOT_PRODUCTION = frozenset({
    "tests", "test", "build", "dist", "node_modules", ".venv", "venv", "__pycache__", ".lab",
})


def _production_files(repo: Path) -> list[Path]:
    out: list[Path] = []
    for rel in _PRODUCTION_ROOTS:
        for dirpath, dirnames, filenames in os.walk(repo / rel):
            dirnames[:] = [d for d in dirnames if d not in _NOT_PRODUCTION]
            out += [Path(dirpath) / f for f in filenames if f.endswith(".py")]
    return out


def _package_of(path: Path) -> list[str]:
    """The dotted package a file lives in, by climbing while `__init__.py` exists."""
    parts: list[str] = []
    cur = path.parent
    while (cur / "__init__.py").is_file():
        parts.insert(0, cur.name)
        cur = cur.parent
    return parts


def _import_hits(tree: ast.AST, package: list[str], target: str, public: set[str]) -> list[str]:
    """Imports in ``tree`` that reach dotted module ``target`` or its public names.

    Resolved, not pattern-matched: ``from navig.core import model_routing`` and
    ``from . import model_routing`` import the module through its PARENT package, and a
    public name only counts when it comes from the module itself or that parent (a
    re-export) — ``from navig.other import get_routing_config`` is somebody else's.
    """
    parent, _, stem = target.rpartition(".")
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
                module = ".".join([*base, *([node.module] if node.module else [])])
            else:
                module = node.module or ""
            names = {a.name for a in node.names}
            if module == target or module.startswith(target + "."):
                hits.append(f"from {module} import …")
            elif module == parent and stem in names:
                hits.append(f"from {module} import {stem}")
            elif module == parent and public & names:
                hits.append(f"imports {sorted(public & names)} from {module}")
        elif isinstance(node, ast.Import):
            if any(a.name == target or a.name.startswith(target + ".") for a in node.names):
                hits.append(f"import {target}")
    return hits


def _references(rel_path: str, public: set[str], repo: Path = _REPO) -> list[str]:
    """Production files that import the module or any of its public names."""
    target_path = (repo / "core" / "navig" / rel_path).resolve()
    target = "navig." + rel_path.removesuffix(".py").replace("/", ".")
    found: list[str] = []
    for path, package, imports in _parsed_imports(repo):
        hits = _import_hits(imports, package, target, public)
        # Resolve only a file that matched: a disk lookup per scanned file cost ~35 s an entry.
        if not hits or path.resolve() == target_path:
            continue
        rel = path.relative_to(repo).as_posix()
        found += [f"{rel}: {hit}" for hit in hits]
    return found


@functools.lru_cache(maxsize=2)
def _parsed_imports(repo: Path) -> list[tuple[Path, list[str], ast.Module]]:
    """Parse the tree ONCE for every parametrized module, keeping only import statements
    (a whole-tree AST per entry was 4 x 3,000 parses and far more memory than needed)."""
    out: list[tuple[Path, list[str], ast.Module]] = []
    for path in _production_files(repo):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):  # a template / relic, not shipped code
            continue
        imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
        out.append((path, _package_of(path), ast.Module(body=imports, type_ignores=[])))
    return out


@pytest.mark.parametrize("rel_path", sorted(_DORMANT))
def test_documented_dormant_module_is_still_unreferenced(rel_path: str):
    callers = _references(rel_path, _DORMANT[rel_path])
    assert not callers, (
        f"{rel_path} is documented as NOT WIRED but production code now references it:\n  "
        + "\n  ".join(callers)
        + f"\n\nIf that is intentional, drop it from _DORMANT here, remove the warning "
        f"block from the module docstring, and re-check what the dormancy was excusing "
        f"(see the module's own notes)."
    )


@pytest.mark.parametrize("rel_path", sorted(_DORMANT))
def test_the_module_still_exists_and_still_carries_the_warning(rel_path: str):
    """Guard the guard: a deleted or silently un-warned module must not pass quietly."""
    path = _CORE_NAVIG / rel_path
    assert path.is_file(), (
        f"{rel_path} is listed as dormant but no longer exists — if it was deleted, "
        "remove its entry here too."
    )
    assert "NOT WIRED" in path.read_text(encoding="utf-8"), (
        f"{rel_path} is listed here as dormant but its docstring no longer says so; "
        "the two must agree or one of them is misleading."
    )


def _hits(src: str, package: str = "navig.core") -> list[str]:
    return _import_hits(
        ast.parse(src),
        package.split("."),
        "navig.core.model_routing",
        _DORMANT["core/model_routing.py"],
    )


def test_import_detection_sees_every_wiring_form():
    """The parent-package and relative forms used to slip past the scan."""
    assert _hits("from navig.core import model_routing\n")
    assert _hits("from . import model_routing\n")
    assert _hits("from .model_routing import is_simple_turn\n")
    assert _hits("from ..core import model_routing\n", package="navig.agent")
    assert _hits("from navig.core.model_routing import choose_cheap_model_route\n")
    assert _hits("import navig.core.model_routing\n")
    assert _hits("from navig.core import get_routing_config\n")  # a re-export


def test_a_same_named_import_from_elsewhere_is_not_a_caller():
    """A generic public name from another module is somebody else's function."""
    assert _hits("from navig.other import get_routing_config, is_simple_turn\n") == []
    assert _hits("from navig.other import model_routing\n") == []
    assert _hits("from . import model_routing\n", package="navig.agent") == []


def test_callers_outside_core_navig_are_found(tmp_path: Path):
    """A plugin, core/tools or an app wiring the module makes the warning false too."""
    (tmp_path / "core" / "navig" / "core").mkdir(parents=True)
    (tmp_path / "core" / "navig" / "core" / "model_routing.py").write_text("", encoding="utf-8")
    pkg = tmp_path / "plugins" / "navig-x" / "navig_x"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "route.py").write_text(
        "from navig.core.model_routing import choose_cheap_model_route\n", encoding="utf-8"
    )
    tests = tmp_path / "plugins" / "navig-x" / "tests"
    tests.mkdir()
    (tests / "test_route.py").write_text("from navig.core import model_routing\n", encoding="utf-8")
    (tmp_path / "core" / "tools").mkdir()
    (tmp_path / "core" / "tools" / "probe.py").write_text(
        "import navig.core.model_routing\n", encoding="utf-8"
    )

    found = _references("core/model_routing.py", _DORMANT["core/model_routing.py"], tmp_path)
    assert sorted(f.split(":")[0] for f in found) == [
        "core/tools/probe.py",
        "plugins/navig-x/navig_x/route.py",
    ], found


def _fake_connectors_repo(tmp_path: Path, importer: str, source: str) -> Path:
    root = tmp_path / "core" / "navig"
    for rel in ("connectors/smart_linker.py", importer):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        for pkg in [path.parent, *path.parent.parents]:
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            if pkg == root:
                break
    (root / "connectors" / "smart_linker.py").write_text("class SmartLinker: ...\n", "utf-8")
    (root / importer).write_text(source, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "importer,source",
    [
        ("agent/runner.py", "from navig.connectors import smart_linker\n"),
        ("connectors/hub.py", "from . import smart_linker\n"),
        ("connectors/sub/deep.py", "from .. import smart_linker\n"),
    ],
)
def test_a_module_imported_by_name_from_its_package_is_seen(
    tmp_path: Path, importer: str, source: str
):
    """The module name sits in ``node.names`` (``node.module`` is the package, or None for
    a relative import) — a detector reading only ``node.module`` missed every one."""
    repo = _fake_connectors_repo(tmp_path, importer, source)

    assert _references("connectors/smart_linker.py", {"SmartLinker"}, repo=repo), source


def test_a_same_named_module_in_another_package_is_not_a_reference(tmp_path: Path):
    repo = _fake_connectors_repo(tmp_path, "other/user.py", "from . import smart_linker\n")

    assert not _references("connectors/smart_linker.py", {"SmartLinker"}, repo=repo)
