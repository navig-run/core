"""No test may `importlib.reload` a navig module that defines an Enum.

`importlib.reload` rebinds a module's globals **in place**: every class defined
there is replaced by a fresh object, while every name already imported elsewhere
still holds the original. For a plain class that is survivable — a stale
`AuditLog` still instantiates and behaves. For an **Enum** it is not: members are
compared by identity, so a pre-reload member stops equalling its post-reload twin
and the failure prints as nonsense::

    assert <CommandState.FAILED: 'failed'> == <CommandState.FAILED: 'failed'>

`RemoteResult.success` — ``state == CommandState.COMPLETED and return_code == 0``
— went **False for a completed, zero-exit result**, because the property resolves
`CommandState` out of the reloaded globals while the caller holds an old member.
Nine sibling tests went red whenever the relevance-ranked gate ordered the
reloading file first; alphabetically it sorted second, so it read as flake (#829).

**This guard is deliberately narrow, and the narrowness is measured.** All twelve
reload sites in the suite were audited and every risky pair run in hostile order
(reloading file first):

    navig.remote            -> 19 siblings, 142 tests   PASS
    navig.gateway.audit_log
      + billing_emitter     ->  9 siblings, 202 tests   PASS
    navig.cli.selector      ->  2 siblings,  44 tests   PASS
    navig.agent.remote_agent                            9 FAILED  <- the only one

The discriminator is exact: `remote_agent` was the **only** reloaded module that
defines an Enum. Banning reload outright would churn eleven legitimate sites that
re-read an env var at import time and demonstrably harm nothing; banning the Enum
case closes the bug class at its real cause.

The fix when this trips: extract the value the test wants into a plain function
the module itself calls, and pass it a value — see
`navig.agent.remote_agent.resolve_command_timeout`.
"""
from __future__ import annotations

import ast
import importlib
from enum import Enum
from pathlib import Path

CORE_TESTS = Path(__file__).resolve().parents[1]


def _dotted(node: ast.expr) -> str | None:
    """``navig.x.y`` / ``mod`` as text; anything else -> None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _reload_calls(tree: ast.AST) -> list[tuple[int, str]]:
    """(line, argument text) for every ``reload(...)`` that is importlib's.

    Matches ``importlib.reload(m)``, an aliased module (``import importlib as il``;
    ``il.reload(m)``) and the bare-function form (``from importlib import reload
    [as r]``; ``r(m)``) — a text match on ``importlib.reload(`` missed the last two.
    """
    module_names = {"importlib"}
    func_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "importlib":
                    module_names.add(a.asname or a.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "importlib":
            for a in node.names:
                if a.name == "reload":
                    func_names.add(a.asname or a.name)

    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.args):
            continue
        func = node.func
        is_reload = (
            isinstance(func, ast.Attribute)
            and func.attr == "reload"
            and isinstance(func.value, ast.Name)
            and func.value.id in module_names
        ) or (isinstance(func, ast.Name) and func.id in func_names)
        if not is_reload:
            continue
        arg = _dotted(node.args[0])
        if arg:
            out.append((node.lineno, arg))
    return sorted(out)


def _resolve_alias(tree: ast.AST, alias: str) -> str | None:
    """Map the local name inside `importlib.reload(...)` back to a dotted module."""
    root = alias.split(".")[0]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if (a.asname or a.name.split(".")[0]) == root:
                    # `import navig.x.y as mod`  ->  navig.x.y
                    # `import navig` + reload(navig.x.y)  ->  the full dotted text
                    return a.name if a.asname else alias
        elif isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                if (a.asname or a.name) == root:
                    return f"{node.module}.{a.name}"

    # `mod = importlib.import_module("navig.x.y")`
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not (isinstance(target, ast.Name) and target.id == root):
                continue
            call = node.value
            if isinstance(call, ast.Call):
                fname = getattr(call.func, "attr", getattr(call.func, "id", ""))
                if fname == "import_module" and call.args:
                    first = call.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        return first.value
    return None


def _defines_an_enum(module_name: str) -> tuple[bool, str | None]:
    """(module defines its own Enum, name) — or (False, reason) if unimportable."""
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001
        return False, f"UNIMPORTABLE: {type(exc).__name__}: {exc}"

    # Private Enums (``_Transport``) are rebound by a reload exactly like public ones;
    # only dunders are skipped. ``__module__ == module_name`` keeps imported Enums out.
    for name in dir(module):
        if name.startswith("__"):
            continue
        value = getattr(module, name, None)
        if (
            isinstance(value, type)
            and getattr(value, "__module__", "") == module_name
            and issubclass(value, Enum)
        ):
            return True, name
    return False, None


def _reload_targets() -> list[tuple[str, int, str]]:
    """(test file, line, dotted module) for every reload of a navig module."""
    found: list[tuple[str, int, str]] = []
    for path in sorted(CORE_TESTS.rglob("test_*.py")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if "reload" not in text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue

        found += _reload_sites(path.relative_to(CORE_TESTS.parent).as_posix(), text, tree)
    return found


def _reload_sites(rel: str, text: str, tree: ast.AST) -> list[tuple[str, int, str]]:
    """(rel, line, dotted module) for each reload of a navig module in one file."""
    found: list[tuple[str, int, str]] = []
    for lineno, alias in _reload_calls(tree):
        module_name = _resolve_alias(tree, alias)
        if module_name and module_name.split(".")[0] == "navig":
            found.append((rel, lineno, module_name))
    return found


def test_no_test_reloads_a_module_that_defines_an_enum() -> None:
    offenders: list[str] = []
    unverifiable: list[str] = []

    for rel, lineno, module_name in _reload_targets():
        defines_enum, detail = _defines_an_enum(module_name)
        if defines_enum:
            offenders.append(f"{rel}:{lineno}: reloads {module_name} (defines Enum {detail})")
        elif detail:
            # Could-not-check is not a pass: say so rather than going quietly green.
            unverifiable.append(f"{rel}:{lineno}: {module_name} — {detail}")

    assert not offenders, (
        "`importlib.reload` replaces every class the module defines while callers keep the "
        "originals. For an Enum that breaks identity comparison, and the failure surfaces in "
        "an UNRELATED test file as `assert <X.A: 'a'> == <X.A: 'a'>` — order-dependently, so "
        "it reads as flake. Extract what the test needs into a plain function the module "
        "itself calls and pass it a value (see "
        "navig.agent.remote_agent.resolve_command_timeout):\n"
        + "\n".join(f"  {o}" for o in offenders)
    )

    assert not unverifiable, (
        "these reloaded modules could not be imported, so this guard could not check them — "
        "an unknown is not a pass:\n" + "\n".join(f"  {u}" for u in unverifiable)
    )


def test_the_scan_still_finds_the_reload_sites_it_is_meant_to_police() -> None:
    """Anti-vacuity. The suite legitimately reloads several Enum-free modules; if
    the resolver ever stops recognising them this guard would pass having checked
    nothing. It does NOT assert an exact count — that would break on every
    unrelated test edit."""
    targets = _reload_targets()

    assert targets, (
        "no `importlib.reload(<navig module>)` found anywhere — either the suite stopped "
        "reloading entirely (then delete this guard deliberately) or the alias resolver broke"
    )
    assert len({m for _, _, m in targets}) >= 3, (
        f"only {len({m for _, _, m in targets})} distinct module(s) resolved; the resolver "
        "handles `import x.y as m`, `from x import y` and `m = import_module('x.y')` — a "
        "regression there would silently shrink this guard's scope"
    )


def test_a_reload_imported_from_importlib_is_seen_too() -> None:
    """`from importlib import reload` then `reload(mod)` is the same operation — the
    suite already uses it (tests/mcp/test_mcp_tools_windows_new.py)."""
    text = (
        "from importlib import reload\n"
        "from importlib import reload as rl\n"
        "import navig.remote as mod\n"
        "def test_a():\n"
        "    reload(mod)\n"
        "    rl(mod)\n"
        "    obj.reload(mod)\n"
        "    my_reload(mod)\n"
    )
    sites = _reload_sites("t.py", text, ast.parse(text))
    assert sites == [("t.py", 5, "navig.remote"), ("t.py", 6, "navig.remote")], sites


def test_reload_is_recognised_in_every_import_form() -> None:
    """``from importlib import reload [as r]`` and an aliased module are reloads too."""
    tree = ast.parse(
        "import importlib\n"
        "import importlib as il\n"
        "from importlib import reload\n"
        "from importlib import reload as r\n"
        "import navig.a as a\n"
        "importlib.reload(a)\n"
        "il.reload(a)\n"
        "reload(a)\n"
        "r(navig.b)\n"
        "other.reload(a)\n"
    )
    assert _reload_calls(tree) == [(6, "a"), (7, "a"), (8, "a"), (9, "navig.b")]


def test_a_private_enum_counts() -> None:
    """``navig.commands.mcp_cmd`` defines only private Enums (``_Transport`` …)."""
    defines_enum, name = _defines_an_enum("navig.commands.mcp_cmd")
    assert defines_enum, f"private module-level Enum not detected ({name})"
