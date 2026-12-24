"""Git-checkout detection must never use `(x / ".git").exists()` again.

`(src_dir / ".git").exists()` answers "is `.git` a direct child of *src_dir*" — which is
False the moment *src_dir* is a repo SUBDIRECTORY, and (in this monorepo) it is ALSO False
for navig's own source because `.git` lives at the repo ROOT, not inside `core/`. That one
assumption made `navig update` / `navig upgrade` / the update checker silently take the pip
path and NEVER pull the editable install — the root cause behind the whole "merged but not
live" saga (#521 → #533 → #536), and it made `navig context init` skip gitignoring `.navig/`
from a subdir (#539). The correct detection is:

  * navig's OWN source  → `navig.commands.update._is_navig_git_checkout` (`git ls-files
    --error-unmatch navig/__init__.py` — True only when git actually tracks navig here);
  * a user's repo       → `git rev-parse --show-toplevel` (walks UP to the repo root).

This guard is the lock on that door. It flags any NEW `(x / ".git").exists()` / `.is_dir()`
CALL in `core/navig`. The remaining legitimate uses — walk-UP loops (which stop at the first
`.git` and so correctly find the root from any depth) and checks of a path that IS a repo
root/clone by construction — are an explicit ALLOWLIST. A new detection that reaches for the
trap fails the build with a pointer to the right helper.

Precision over reach: the detector matches the AST *call*, so the same string in the
docstrings/comments that fixed files use to WARN about the anti-pattern is not flagged.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = [pytest.mark.xdist_group("whole_tree_ast_2"), pytest.mark.timeout(300)]

# Locate sources by path, never import them (fast; usable as a pre-push gate even when the
# tree does not import cleanly). core/tests/quality/<this> -> parents[2] == core.
_CORE_ROOT = Path(__file__).resolve().parents[2] / "navig"

_EXCLUDE_DIRS = {"tests", "test", ".venv", "node_modules", ".dev", "build", "dist", "__pycache__"}

# The ONLY places `(x / ".git").exists()` is correct. Keyed "navig/<relpath>" -> reason.
# Every entry is proven still-live by test_allowlist_has_no_stale_entries.
#
# A FILE is too coarse a unit on its own: a second trap call added next to a legitimate
# walk-up would hide behind the file's entry. `_ALLOWED_CALLS` pins each file's calls to
# their enclosing function and count, so any added, moved or removed call fails the guard.
_ALLOWLIST: dict[str, str] = {
    # Walk-UP loops: iterate [dir, *dir.parents] and stop at the first `.git`, so they
    # correctly find the repo root from ANY depth — the right pattern, not the trap.
    "navig/agent/tools/git_tools.py": "_find_git_root walks up the parents",
    "navig/recall/projects.py": (
        "_nearest_marked_root walks up the parents of a transcript's cwd (which may no longer "
        "exist, so git cannot be asked); in-repo worktrees are folded to their repo first"
    ),
    "navig/gateway/server.py": (
        "_migration_target_is_real walks up the parents and refuses any checkout, a linked "
        "worktree's `.git` file included; it runs inside the gateway constructor, so it "
        "spawns no git"
    ),
    "navig/core/code_source.py": (
        "_enclosing_checkout walks up the parents; it is the NO-GIT fallback for when git "
        "itself timed out, so a git-based helper cannot replace it; site-packages excluded"
    ),
    # navig/guard/{agent_lock,session_start}.py used to be here. Their walk-up now tests
    # `.is_dir()` (the main tree) and `.is_file()` (a linked worktree's gitdir pointer,
    # which it READS to find the main tree) — a linked worktree's `.git` is a file, and
    # `.exists()` accepting it is exactly how both hooks mistook a worktree for the repo.
    # Checks of a path that IS a repo root / clone / worktree by construction (never a
    # possible subdirectory) — 'is THIS dir a git repo' is the correct question there.
    "navig/commands/contribute.py": "checks a freshly-cloned repo root",
    "navig/commands/repo.py": "checks a worktree checkout dir",
    "navig/commands/doctor.py": (
        "twin probes: HEAVY_SLOT_TWIN_REPO and the twin computed from git-common-dir are "
        "checkout roots by construction (env override / sibling of the main checkout), "
        "never a possible subdirectory"
    ),
    "navig/commands/project_inspect.py": "reports has_git for the inspected project root",
    "navig/projects/gitinfo.py": (
        "has_own_repo: a project shows its OWN repo, never an enclosing one, so the root "
        "check is the intent; git_state confirms with rev-parse --show-toplevel"
    ),
    "navig/spaces/registry.py": (
        "one-identity model: _claim_id / canonical_row_for_id ask whether a registry row's "
        "path IS the real checkout (`.git` dir) or a worktree instance (`.git` file) — rows "
        "are project checkout roots by construction, never arbitrary subdirectories; "
        "same_repo/gitinfo confirm anything non-nested via rev-parse"
    ),
    "navig/selfheal/git_manager.py": "checks the managed clone dir (~/.navig/core-repo)",
    "navig/inbox/destinations.py": (
        "_looks_like_repo asks whether a candidate destination folder IS a repo (so the "
        "inbox never files into one); it is the folder itself by construction, and a bare "
        "git dir is caught by the HEAD/config/objects marker check that follows"
    ),
}

#: "navig/<relpath>" -> {enclosing qualname: number of trap calls the reason above covers}.
_ALLOWED_CALLS: dict[str, dict[str, int]] = {
    "navig/gateway/server.py": {"_migration_target_is_real": 1},
    "navig/agent/tools/git_tools.py": {"_find_git_root": 1},
    "navig/recall/projects.py": {"_nearest_marked_root": 1},
    "navig/core/code_source.py": {"_enclosing_checkout": 1},
    "navig/commands/contribute.py": {"status_cmd": 1},
    "navig/commands/repo.py": {"orphan_worktree_dirs": 1},
    "navig/commands/doctor.py": {"_twin_checkout": 2},
    "navig/commands/project_inspect.py": {"_detect_stack": 1},
    "navig/projects/gitinfo.py": {"has_own_repo": 1},
    "navig/spaces/registry.py": {"_claim_id": 2, "canonical_row_for_id": 1},
    "navig/selfheal/git_manager.py": {"clone_or_update": 1},
    "navig/inbox/destinations.py": {"_looks_like_repo": 1},
}


# ── detection ───────────────────────────────────────────────────────────────


def _git_exists_calls(tree: ast.AST) -> list[int]:
    """Line numbers of `(X / ".git").exists()` / `.is_dir()` CALLS in *tree*.

    Matches the AST call only, so the anti-pattern spelled out in a comment or docstring
    (as the fixed files do, to warn readers) is never a false positive.
    """
    out: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr in ("exists", "is_dir")):
            continue
        obj = fn.value  # the receiver of .exists()/.is_dir()
        if (
            isinstance(obj, ast.BinOp)
            and isinstance(obj.op, ast.Div)
            and isinstance(obj.right, ast.Constant)
            and obj.right.value == ".git"
        ):
            out.append(node.lineno)
    return out


def _calls_by_function(tree: ast.AST) -> dict[str, list[int]]:
    """{enclosing qualname: [linenos]} of the trap calls in *tree* (``<module>`` at top)."""
    lines = set(_git_exists_calls(tree))
    out: dict[str, list[int]] = {}

    def visit(node: ast.AST, stack: tuple[str, ...]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stack = (*stack, node.name)
        if isinstance(node, ast.Call) and node.lineno in lines:
            if _git_exists_calls(ast.Module(body=[ast.Expr(node)], type_ignores=[])):
                out.setdefault(".".join(stack) or "<module>", []).append(node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child, stack)

    visit(tree, ())
    return out


def _unlisted(found: dict[str, dict[str, list[int]]]) -> list[str]:
    """`file:line (function)` for every trap call the allowlist does not cover by count."""
    out: list[str] = []
    for rel, by_fn in found.items():
        allowed = _ALLOWED_CALLS.get(rel, {}) if rel in _ALLOWLIST else {}
        for fn, lines in by_fn.items():
            if len(lines) > allowed.get(fn, 0):
                out.extend(f"{rel}:{ln} ({fn})" for ln in sorted(lines))
    return out


def _scan_by_function() -> dict[str, dict[str, list[int]]]:
    found: dict[str, dict[str, list[int]]] = {}
    for py in _CORE_ROOT.rglob("*.py"):
        rel = py.relative_to(_CORE_ROOT)
        if set(rel.parts) & _EXCLUDE_DIRS:
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        by_fn = _calls_by_function(tree)
        if by_fn:
            found[f"navig/{rel.as_posix()}"] = by_fn
    return found


def _scan() -> dict[str, list[int]]:
    """{ 'navig/<rel>': [linenos] } for every core file with a `(X/".git").exists()` call."""
    return {
        rel: sorted(ln for lines in by_fn.values() for ln in lines)
        for rel, by_fn in _scan_by_function().items()
    }


# ── the guard ───────────────────────────────────────────────────────────────


def test_no_unlisted_dotgit_exists_detection():
    """No NEW `(x / ".git").exists()` git detection — it is False from a subdir and when
    `.git` is at the repo root. Everything remaining is an allowlisted walk-up / known-root,
    matched per enclosing function and count, so a new call in a listed file still fails."""
    offenders = _unlisted(_scan_by_function())
    assert not offenders, (
        "git-checkout detection via `(x/'.git').exists()` reintroduced — it is False from a "
        "repo subdirectory and when `.git` is at the repo root (this monorepo). Use "
        "`navig.commands.update._is_navig_git_checkout` for navig's own source, or "
        "`git rev-parse --show-toplevel` for a user repo — or add an ALLOWLIST entry with a "
        "reason if the path is a repo root by construction:\n  " + "\n  ".join(offenders)
    )


def test_allowlist_has_no_stale_entries():
    """Every ALLOWLIST file must still exist AND still contain a `(x/".git").exists()` call —
    a stale entry rots the guard into a blind spot."""
    found = _scan_by_function()
    stale = [rel for rel in _ALLOWLIST if rel not in found]
    assert not stale, (
        "stale ALLOWLIST entries (file gone or no longer uses `(x/'.git').exists()`) — "
        f"remove them: {stale}"
    )
    assert set(_ALLOWED_CALLS) == set(_ALLOWLIST), "every file needs a reason AND its calls"
    drift = {
        f"{rel}::{fn}": (n, len(found[rel].get(fn, [])))
        for rel, by_fn in _ALLOWED_CALLS.items()
        for fn, n in by_fn.items()
        if len(found[rel].get(fn, [])) < n
    }
    assert not drift, f"_ALLOWED_CALLS overstates these (allowed, found) — lower them: {drift}"


def test_a_second_trap_call_in_an_allowlisted_file_is_flagged():
    """Teeth: the allowlist covers the CALLS it names, not the whole file."""
    src = (
        "def _find_git_root(p):\n"
        "    for d in [p, *p.parents]:\n"
        "        if (d / '.git').exists():\n"
        "            return d\n"
        "def is_repo(src_dir):\n"
        "    return (src_dir / '.git').exists()\n"
    )
    by_fn = _calls_by_function(ast.parse(src))
    assert by_fn == {"_find_git_root": [3], "is_repo": [6]}
    found = {"navig/agent/tools/git_tools.py": by_fn}
    assert _unlisted(found) == ["navig/agent/tools/git_tools.py:6 (is_repo)"]
    # A second call inside the SAME allowlisted function is over its count, too.
    twice = {"navig/agent/tools/git_tools.py": {"_find_git_root": [3, 4]}}
    assert _unlisted(twice) == [
        "navig/agent/tools/git_tools.py:3 (_find_git_root)",
        "navig/agent/tools/git_tools.py:4 (_find_git_root)",
    ]


# ── the detector must keep its teeth (a blind guard is worse than none) ───────


def test_guard_flags_a_new_dotgit_exists_call():
    src = "from pathlib import Path\ndef f(p):\n    return (p / '.git').exists()\n"
    assert _git_exists_calls(ast.parse(src)) == [3]


def test_guard_flags_is_dir_too():
    src = "def f(p):\n    return (p / '.git').is_dir()\n"
    assert _git_exists_calls(ast.parse(src)) == [2]


def test_guard_ignores_the_helper_and_rev_parse():
    src = (
        "def f(p):\n"
        "    from navig.commands.update import _is_navig_git_checkout\n"
        "    return _is_navig_git_checkout(p)\n"
    )
    assert _git_exists_calls(ast.parse(src)) == []


def test_guard_ignores_the_pattern_in_a_docstring():
    # The fixed files describe the anti-pattern in prose — a string, not a call.
    src = 'def f():\n    """NOT (src / \\".git\\").exists() — use rev-parse."""\n    return 1\n'
    assert _git_exists_calls(ast.parse(src)) == []
