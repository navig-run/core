"""`mkdtemp()` hands you a DIRECTORY. Removing only the files in it is a leak.

Measured on the operator's machine, three separate subsystems, all the same shape:

* **TikTok actions** — 25 empty `navig_tiktok_*` dirs, one per action ever run.
* **Deck deploy** — 91 `navig-deck-deploy-*` dirs; the bake copies the whole
  bundle in and hands the path back, and nothing removed it.
* **navig-dedupe** — the video signature path unlinked its frames and left the
  directory, once *per video*, so a library scan leaves one per file.

Nothing errors, nothing is slow, nobody notices; the temp dir just fills up. Two
of the three shipped after the first was found and fixed, which is why this is a
guard and not three patches.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

_REPO = pathlib.Path(__file__).resolve().parents[3]

#: Functions (``path::name``) allowed to call `mkdtemp()` with no rmtree() or
#: TemporaryDirectory in their own body, each with a reason. The rule is ownership:
#: a function that DELIBERATELY hands the directory to its caller is not leaking —
#: the caller owns it — and one that delegates removal to a named helper says so here.
#: Anything else must clean up in the same function that allocated it.
_ALLOWED = {
    "plugins/navig-download/navig_download/tiktok/engine.py::fetch_file": (
        "fetch_file() returns a path INTO the directory and documents that the "
        "caller owns it; every in-tree caller now passes an explicit dest_dir "
        "(navig.telegram.tiktok_actions._fetched, navig_pipeline._do_acquire)."
    ),
    "plugins/navig-browser/navig_browser/system_chrome.py::capture_existing_cookies": (
        "removes the copy in its `finally:` through _remove_copy(), which retries "
        "rmtree while the browser it launched releases its file locks."
    ),
}


def _is_mkdtemp(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and (
        getattr(node.func, "attr", getattr(node.func, "id", None)) == "mkdtemp"
    )


def _removes_a_directory(scope: ast.AST) -> bool:
    """``scope`` calls/references rmtree or TemporaryDirectory (a NAME, not prose)."""
    for n in ast.walk(scope):
        if isinstance(n, ast.Attribute) and n.attr in ("rmtree", "TemporaryDirectory"):
            return True
        if isinstance(n, ast.Name) and n.id in ("rmtree", "TemporaryDirectory"):
            return True
    return False


def _uncleaned_mkdtemps(tree: ast.Module) -> dict[str, list[int]]:
    """``function name -> mkdtemp lines`` for allocations whose own function never removes.

    Judged per enclosing function (``<module>`` for a top-level call), not per file: an
    unrelated rmtree elsewhere in the module must not vouch for a leaking allocation.
    """
    found: dict[str, list[int]] = {}

    def visit(node: ast.AST, scope: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else scope
            if _is_mkdtemp(child) and not _removes_a_directory(scope):
                found.setdefault(getattr(scope, "name", "<module>"), []).append(child.lineno)
            visit(child, inner)

    visit(tree, tree)
    return found


def _roots() -> list[pathlib.Path]:
    roots = [_REPO / "core" / "navig"]
    roots += sorted((_REPO / "plugins").glob("navig-*/navig_*"))
    return [r for r in roots if r.is_dir()]


def _python_files() -> list[pathlib.Path]:
    out: list[pathlib.Path] = []
    for root in _roots():
        out += [f for f in root.rglob("*.py") if "build" not in f.parts]
    return out


def _rel(path: pathlib.Path) -> str:
    return path.relative_to(_REPO).as_posix()


@pytest.fixture(scope="module")
def offenders() -> dict[str, list[int]]:
    """``path::function`` for each function that calls `mkdtemp()` and never removes a dir."""
    found: dict[str, list[int]] = {}
    scanned = 0
    for f in _python_files():
        src = f.read_text(encoding="utf-8", errors="replace")
        scanned += 1
        if "mkdtemp" not in src:
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for func, lines in _uncleaned_mkdtemps(tree).items():
            found[f"{_rel(f)}::{func}"] = lines
    assert scanned > 500, (
        f"only scanned {scanned} files — the roots are wrong, so a pass here "
        "would mean nothing"
    )
    return found


def test_mkdtemp_callers_remove_the_directory(offenders):
    unexplained = {k: v for k, v in offenders.items() if k not in _ALLOWED}
    assert not unexplained, (
        "mkdtemp() without rmtree()/TemporaryDirectory() — removing the FILES "
        f"and leaving the directory is the leak this guards: {unexplained}"
    )


def test_the_allowlist_does_not_outlive_its_reason(offenders):
    """An entry that no longer offends is a stale claim — drop it."""
    stale = sorted(set(_ALLOWED) - set(offenders))
    assert not stale, (
        f"{stale} no longer calls mkdtemp() without cleanup — remove the "
        "_ALLOWED entry so the list keeps meaning what it says"
    )


def test_an_unrelated_rmtree_does_not_vouch_for_a_leaking_mkdtemp():
    """The deck-bake leak: the file had an rmtree, just not in the allocating function."""
    leaking = (
        "import shutil, tempfile\n"
        "def bake():\n"
        "    staging = tempfile.mkdtemp()\n"
        "    return staging\n"
        "def other(p):\n"
        "    shutil.rmtree(p)\n"
    )
    assert _uncleaned_mkdtemps(ast.parse(leaking)) == {"bake": [3]}
    cleaned = leaking.replace("    return staging\n", "    shutil.rmtree(staging)\n")
    assert _uncleaned_mkdtemps(ast.parse(cleaned)) == {}
    prose = "import tempfile\n# rmtree it later\nd = tempfile.mkdtemp()\n"
    assert _uncleaned_mkdtemps(ast.parse(prose)) == {"<module>": [3]}


def test_every_allowlist_entry_carries_a_reason():
    for name, reason in _ALLOWED.items():
        assert len(reason) > 40, f"{name}: an exemption needs a written rationale"
