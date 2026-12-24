"""A hardcoded ``Path.home() / ".navig"`` ignores the configured NAVIG dir.

Everything a navig install owns — config, vault, license, spaces, sessions, the agent's
pid — hangs off :func:`navig.platform.paths.config_dir`, which honours ``NAVIG_CONFIG_DIR``.
Code that reaches for ``Path.home() / ".navig"`` instead silently bypasses that, and the
result is a **split brain**: one half of a feature writes to the configured dir, the other
half reads from the real home.

That is not theoretical. The agent wrote its pid to ``Path.home()/".navig"/"agent"`` while
all three readers (``navig agent stop``, ``navig agent status``, the MCP agent tool) read
``config_dir()/"agent"``. Under a custom ``NAVIG_CONFIG_DIR`` the agent became
**unstoppable and invisible**. It is the same assumption — "there is only ever one navig,
at ~/.navig" — that let ``navig gateway start`` force-kill an unrelated brain (PR #173).

The default install is unaffected either way (``config_dir()`` *is* ``~/.navig``), which is
exactly why these survive: they look correct on the only machine anyone tests on.

This test pins the remaining sites. Adding a new one fails; fixing one and leaving a stale
entry also fails, so the list cannot rot into a rubber stamp.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest

import navig

pytestmark = [pytest.mark.xdist_group("whole_tree_ast_1"), pytest.mark.timeout(300)]

PKG = Path(navig.__file__).resolve().parent


def _is_home_navig(node: ast.AST) -> bool:
    """`Path.home() / ".navig"` — matched on the AST, not the text.

    A regex over source also matches the pattern inside comments and docstrings (it flagged
    the very comment explaining the fix), so it would force authors to avoid *writing about*
    the bug. The AST only sees code.
    """
    if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)):
        return False
    right = node.right
    if not (isinstance(right, ast.Constant) and right.value == ".navig"):
        return False
    # Any `<something>.home() / ".navig"`. Deliberately NOT pinned to the name `Path`:
    # main.py imports it as `_Path`, and pinning the receiver made the detector miss it —
    # caught only because the stale-allowlist check flagged the entry as unmatched.
    left = node.left
    return (
        isinstance(left, ast.Call)
        and isinstance(left.func, ast.Attribute)
        and left.func.attr == "home"
        and not left.args
    )


def _is_home_navig_literal(node: ast.AST) -> bool:
    """A ``~/.navig`` path built from a STRING LITERAL — the spelling ``_is_home_navig`` misses.

    Catches the two direct constructions:
      * ``os.path.expanduser("~/.navig/…")`` / ``expanduser("~/.navig/…")``
      * ``Path("~/.navig/…")`` / ``pathlib.Path("~/.navig/…")``

    #192 fixed eight ``debug.log`` readers but LEFT ``os.path.expanduser("~/.navig/debug.log")``
    in ``telegram_commands.py`` — invisible to both that sweep's grep and this guard's original
    ``Path.home()`` matcher. Only matches a literal that STARTS with ``~/.navig`` (a hardcoded
    navig path), never a variable (``Path(user_cfg).expanduser()`` is a user path, left alone),
    never text in a docstring/comment (the AST sees calls, not prose).
    """
    if not isinstance(node, ast.Call) or not node.args:
        return False
    func = node.func
    # `os.path.expanduser(...)` (Attribute) or a bare `expanduser(...)` imported via
    # `from os.path import expanduser` (Name) — both spellings.
    is_expanduser = (isinstance(func, ast.Attribute) and func.attr == "expanduser") or (
        isinstance(func, ast.Name) and func.id == "expanduser"
    )
    is_path_ctor = (isinstance(func, ast.Name) and func.id == "Path") or (
        isinstance(func, ast.Attribute) and func.attr == "Path"
    )
    if not (is_expanduser or is_path_ctor):
        return False
    arg = node.args[0]
    if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
        return False
    return arg.value.startswith("~/.navig") or arg.value.startswith("~\\.navig")


def _home_bound_names(tree: ast.AST) -> set[str]:
    """Locals assigned straight from ``<x>.home()`` — ``home = Path.home()``.

    Binding it to a name first evaded the detector entirely, because
    :func:`_is_home_navig` requires the left operand to BE the call. Three real split-brains
    were sitting behind that one-line dodge, including `navig gateway stop` reading a
    hardcoded ``~/.navig/gateway.pid`` whose writer uses ``config_dir()`` — so under
    NAVIG_CONFIG_DIR it read the OPERATOR'S pid and force-killed their live daemon.

    Module-scoped on purpose: a name bound to ``.home()`` anywhere in a module and then
    joined with ``".navig"`` is the bug regardless of which function does the joining, and
    keeping it coarse avoids pretending to do scope analysis the AST alone cannot do.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)):
            continue
        func = node.value.func
        if isinstance(func, ast.Attribute) and func.attr == "home" and not node.value.args:
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return names


def _is_bound_home_navig(node: ast.AST, home_names: set[str]) -> bool:
    """``home / ".navig"`` where *home* was bound from ``.home()`` earlier in the module."""
    return (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.right, ast.Constant)
        and node.right.value == ".navig"
        and isinstance(node.left, ast.Name)
        and node.left.id in home_names
    )


# Sites that may legitimately reach for the real home, and why. Everything else must use
# navig.platform.paths (config_dir / store_dir / log_dir / …).
ALLOWED: dict[str, str] = {
    # The uv-managed runtime is installed to ~/.navig/runtime by install.ps1 / install.sh,
    # BEFORE any config exists and regardless of NAVIG_CONFIG_DIR. It is an installer
    # contract, not config-scoped state.
    "cli/providers.py": "~/.navig/runtime — the bundled uv runtime (installer contract)",
    "commands/doctor.py": "~/.navig/runtime — the bundled uv runtime (installer contract)",
    "commands/quickstart.py": "~/.navig/runtime/venv — the bundled uv runtime",
    "commands/update.py": "~/.navig/runtime — locating the bundled uv for self-update",
    "contextmenu/toolkit.py": "~/.navig/runtime/venv — the bundled runtime a menu entry launches (installer contract)",
    # The heavy-job slot dir is a cross-tool contract with scripts/heavy-slot-lib.mjs, which
    # locates it at homedir()/.navig/slots (NAVIG_SLOT_DIR overrides, read first). config_dir()
    # would diverge from the JS writers, so `navig repo gates` would read the wrong directory.
    "commands/repo.py": "~/.navig/slots/heavy — cross-tool contract with heavy-slot-lib.mjs (NAVIG_SLOT_DIR overrides)",
    # Defensive last resort, only after paths.* and the config manager have both failed —
    # the logger must never be the thing that raises.
    "debug_logger.py": "last-resort fallback after paths.debug_log_path() and the config manager both fail",
    # An exemption is a CLAIM, and two of them were wrong — see
    # test_the_startup_migration_targets_the_configured_dir below. Both read plausibly:
    #   * main.py — "migrating the pre-spaces layout, which by definition lived in the real
    #     home". It did not: the legacy layout lived at `<config_dir>/workspace`, and the
    #     migration rewrites `<root>/config.yaml` + `<root>/cache/active_space.txt`, which
    #     are config-dir files by definition. Hardcoding the home split ONE function across
    #     two roots and conjured `~/.navig` on machines that do not use it.
    #   * eve_log.py — "reads NAVIG_CONFIG_DIR first; home is the documented default". True
    #     but incomplete: the hand-rolled `environ.get(...) or home` misses the
    #     system-service case (`/etc/navig`) that `config_dir()` handles.
    # When adding an entry, state the reason as a FACT about the file, then check the file
    # says the same thing.
    #
    # The TODO backlog is CLOSED — every remaining entry below is deliberate, and each one
    # was resolved by the same method: find the WRITER, make the reader agree. Fixed and
    # removed from this list: commands/service.py · commands/wire.py ·
    # gateway/deck/routes/{apps,catalog,remote}.py · scheduler/habit_store.py's gateway.json
    # read. (A stale entry fails this suite, so none of them can be quietly left behind.)
    #
    # `legacy_store_path()` must point at the DEAD pre-fix location by definition — that is
    # the whole job of the function: recognise the store the old habit surfaces wrote to and
    # never executed. Resolving it through config_dir() would make it stop finding the very
    # thing it exists to find. The LIVE path next to it (live_store_path) is config-scoped.
    "scheduler/habit_store.py": (
        "legacy_store_path() — the dead pre-fix cron store, which by definition lived at "
        "~/.navig/daemon/cron_jobs.json; the live store is config-scoped"
    ),
    # The migration SOURCE is the old literal default by definition: resolving it through
    # config_dir() would make it equal the target, so nothing would ever be migrated.
    "gateway/server.py": (
        "_legacy_gateway_storage() — the old storage_dir default, read once to copy state "
        "into the configured dir; the live storage_dir is config-scoped"
    ),
    # A read-only probe of a file this codebase never writes. The producer is an external
    # bridge process, so ~/.navig is ITS contract, not ours to relocate unilaterally.
    "gateway/channels/telegram_commands.py": (
        "bridge-registry.json — read-only probe of a file with NO writer in core; an external "
        "bridge produces it, so the ~/.navig location is that bridge's contract"
    ),
}


def _offenders() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for py in sorted(PKG.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        except (OSError, UnicodeDecodeError, SyntaxError):  # pragma: no cover
            continue
        home_names = _home_bound_names(tree)
        hits = sorted({
            getattr(n, "lineno", 0)
            for n in ast.walk(tree)
            if _is_home_navig(n)
            or _is_home_navig_literal(n)
            or _is_bound_home_navig(n, home_names)
        })
        if hits:
            found[py.relative_to(PKG).as_posix()] = hits
    return found


# How many hits each ALLOWED module is reviewed for. The allowlist is per MODULE, so
# without a count a second `Path.home() / ".navig"` added to an already-exempt file (the
# large commands/doctor.py or commands/repo.py) would ride in on the first one's reason.
ALLOWED_HITS: dict[str, int] = {
    "cli/providers.py": 1,
    "commands/doctor.py": 2,
    "commands/quickstart.py": 1,
    "commands/update.py": 1,
    "contextmenu/toolkit.py": 2,
    "commands/repo.py": 1,
    "debug_logger.py": 1,
    "scheduler/habit_store.py": 1,
    "gateway/channels/telegram_commands.py": 1,
    "gateway/server.py": 1,
}


def _unexpected_hits(
    found: dict[str, list[int]], allowed: dict[str, str], budget: dict[str, int]
) -> dict[str, list[int]]:
    """Modules not allowed at all, or with more hits than their reviewed count."""
    return {
        m: h for m, h in found.items()
        if m not in allowed or len(h) > budget.get(m, 0)
    }


def test_no_new_hardcoded_home_path() -> None:
    found = _offenders()
    unexpected = _unexpected_hits(found, ALLOWED, ALLOWED_HITS)
    assert not unexpected, (
        "These modules hardcode `Path.home() / \".navig\"`, bypassing NAVIG_CONFIG_DIR.\n"
        "Use navig.platform.paths (config_dir / store_dir / log_dir / …) — it resolves to\n"
        "~/.navig by default, so the default install is unchanged, but it follows a custom\n"
        "config dir instead of splitting the feature across two homes.\n"
        "If the real home is genuinely correct (an installer contract), add the module to\n"
        "ALLOWED with a reason.\n\n"
        + "\n".join(f"  {m}: line(s) {h}" for m, h in sorted(unexpected.items()))
    )


def test_allowlist_has_no_stale_entries() -> None:
    """Fixed one? Remove its entry, so the list can't become a rubber stamp."""
    stale = sorted(set(ALLOWED) - set(_offenders()))
    assert not stale, (
        "These modules no longer hardcode the home path — delete their ALLOWED entries:\n"
        + "\n".join(f"  {m}" for m in stale)
    )


def test_allowed_hit_counts_are_pinned_and_current() -> None:
    """Every exemption carries a count, and a fixed hit lowers it (no slack to reuse)."""
    assert set(ALLOWED_HITS) == set(ALLOWED), (
        "ALLOWED and ALLOWED_HITS must name the same modules: "
        f"{sorted(set(ALLOWED) ^ set(ALLOWED_HITS))}"
    )
    found = _offenders()
    slack = sorted(
        f"{m}: pinned {n}, found {len(found.get(m, []))}"
        for m, n in ALLOWED_HITS.items()
        if len(found.get(m, [])) < n
    )
    assert not slack, "Lower these ALLOWED_HITS counts:\n" + "\n".join(f"  {s}" for s in slack)


def test_a_new_hit_inside_an_allowed_module_is_reported() -> None:
    """The per-module allowlist must not swallow a second hit in an exempt file."""
    found = {"commands/doctor.py": [10, 20, 30], "debug_logger.py": [89]}
    assert _unexpected_hits(found, ALLOWED, ALLOWED_HITS) == {"commands/doctor.py": [10, 20, 30]}
    assert _unexpected_hits({"debug_logger.py": [89]}, ALLOWED, ALLOWED_HITS) == {}


# ─────────────────────────────────────────────────────────────────────────────
# The SAME hazard, in the test tree. The `_offenders()` scan above covers only the
# shipped package; a TEST that reaches for `Path.home() / ".navig"` writes to the
# operator's REAL config dir, because `Path.home()` ignores NAVIG_CONFIG_DIR just as
# thoroughly in a test as in production. That is not theoretical either — it went
# undetected for weeks and passed green the whole time:
#   • test_hierarchical_config wrote a host into ~/.navig/hosts and DELETED it (#204),
#   • the debug-cmd tests ran `debug clear` against the real path, TRUNCATING the
#     operator's actual debug.log on every run (#199).
# Both looked correct on the only machine anyone runs the suite on — the default
# install, where config_dir() *is* ~/.navig — which is exactly why they survived.
#
# The correct pattern for a test that needs the home path is to be HERMETIC: patch
# `pathlib.Path.home` so it resolves inside the tmp sandbox (see
# test_autonomous_agent_hermetic). Such hits are exempt below, scoped to the patching
# test, class or fixture — never the whole file. A test that only
# READS the real path (an assertion or a skip-guard, never a write) is benign and is
# pinned in ALLOWED_TESTS with its reason.

TESTS_ROOT = Path(__file__).resolve().parents[1]  # core/tests

# The string a hermetic test patches to sandbox Path.home. Its presence in the scope that
# encloses a `Path.home()` (or a fixture that scope requests) means it resolves into tmp.
_HOME_PATCH_TARGET = "pathlib.Path.home"

# Test files that reference `Path.home() / ".navig"` but only READ it (== assertions,
# is_dir()/exists() skip-guards) — they never write or delete, so they cannot damage the
# operator's real config. A test that WRITES must be hermetic (patch pathlib.Path.home)
# instead of being added here.
ALLOWED_TESTS: dict[str, str] = {
    "wave/test_wave10_paths.py":
        "asserts the default global_config_dir equals ~/.navig — read-only",
    "workspace/test_workspace.py":
        "path-classification assertions (is_project_workspace_path) — never writes",
    "core/test_tmp_dir_repo_boundary.py":
        "is_dir() skip-guard: skips when the machine has no ~/.navig — never writes",
    "agent/test_autonomous_agent.py":
        "exists()/stat() E2E smoke over the real workspace — never writes",
    "commands/test_commands_paths_cmd.py":
        "asserts the logs row is NOT ~/.navig/logs (i.e. uses log_dir()) — read-only",
    "benchmarks/test_gateway_latency.py":
        "`live` probe of the RUNNING gateway: reads gateway.json + config.yaml from the "
        "real install (the isolated sandbox has no daemon) — never writes",
}


def _patches_home(tree: ast.AST) -> bool:
    """True if *tree* (a module, function or class node) patches ``pathlib.Path.home``.
    Detected on the AST (a Constant string), so a comment or docstring mentioning the
    target does not count."""
    return any(
        isinstance(n, ast.Constant) and n.value == _HOME_PATCH_TARGET
        for n in ast.walk(tree)
    )


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _is_autouse_fixture(node: ast.AST) -> bool:
    """``@pytest.fixture(autouse=True)`` (any spelling of the decorator name)."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    for dec in node.decorator_list:
        if isinstance(dec, ast.Call) and any(
            kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True
            for kw in dec.keywords
        ):
            return True
    return False


def _unpatched_home_hits(tree: ast.Module) -> list[int]:
    """Lines of ``Path.home() / ".navig"`` NOT covered by a ``pathlib.Path.home`` patch.

    The exemption is SCOPED: a hit is hermetic only when an enclosing function/class
    patches the target, a same-module fixture the enclosing test requests patches it, or a
    module-level autouse fixture does. One patched test must not exempt an unpatched
    neighbour in the same file — that would let the neighbour write the real ~/.navig.
    """
    fixtures = {
        n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    if any(_is_autouse_fixture(n) and _patches_home(n) for n in fixtures.values()):
        return []
    hits: set[int] = set()

    def visit(node: ast.AST, scopes: tuple[ast.AST, ...]) -> None:
        if _is_home_navig(node):
            requested = {
                a.arg
                for s in scopes
                if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
                for a in s.args.args + s.args.kwonlyargs
            }
            covered = any(_patches_home(s) for s in scopes) or any(
                name in fixtures and _patches_home(fixtures[name]) for name in requested
            )
            if not covered:
                hits.add(getattr(node, "lineno", 0))
        inner = (*scopes, node) if isinstance(node, _SCOPES) else scopes
        for child in ast.iter_child_nodes(node):
            visit(child, inner)

    visit(tree, ())
    return sorted(hits)


def _test_offenders() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for py in sorted(TESTS_ROOT.rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        except (OSError, UnicodeDecodeError, SyntaxError):  # pragma: no cover
            continue
        hits = _unpatched_home_hits(tree)
        if hits:
            found[py.relative_to(TESTS_ROOT).as_posix()] = hits
    return found


def test_one_patched_test_does_not_exempt_its_unpatched_neighbour() -> None:
    """REGRESSION: the exemption used to cover the whole FILE once any test patched
    ``pathlib.Path.home``, so an unpatched sibling could write the real ~/.navig unseen."""
    src = textwrap.dedent("""\
        from pathlib import Path
        from unittest.mock import patch
        def test_patched(tmp_path):
            with patch('pathlib.Path.home', return_value=tmp_path):
                a = Path.home() / '.navig'
        def test_unpatched():
            b = Path.home() / '.navig'
    """)
    assert _unpatched_home_hits(ast.parse(src)) == [7]


def test_a_patching_fixture_covers_the_tests_that_request_it() -> None:
    """Precision: a requested or autouse fixture that patches the home sandboxes the test."""
    requested = textwrap.dedent("""\
        import pytest
        from pathlib import Path
        @pytest.fixture
        def fake_home(monkeypatch, tmp_path):
            monkeypatch.setattr('pathlib.Path.home', lambda: tmp_path)
        def test_x(fake_home):
            Path.home() / '.navig'
        def test_y():
            Path.home() / '.navig'
    """)
    assert _unpatched_home_hits(ast.parse(requested)) == [9]
    autouse = requested.replace("@pytest.fixture", "@pytest.fixture(autouse=True)")
    assert _unpatched_home_hits(ast.parse(autouse)) == []


def test_no_new_hardcoded_home_in_tests() -> None:
    """A test must not write to the operator's REAL ~/.navig.

    Two tests that did — deleting host configs (#204) and truncating debug.log (#199) —
    passed green for weeks. A new test that reaches for ``Path.home()/".navig"`` must
    either be HERMETIC (patch ``pathlib.Path.home`` so it lands in the tmp sandbox) or, if
    it only READS the real path, be added to ALLOWED_TESTS with a reason.
    """
    unexpected = {m: h for m, h in _test_offenders().items() if m not in ALLOWED_TESTS}
    assert not unexpected, (
        "These TESTS hardcode `Path.home() / \".navig\"`, so they operate on the\n"
        "operator's REAL config dir instead of the isolated NAVIG_CONFIG_DIR sandbox.\n"
        "A test that WRITES there can delete real host configs or truncate real logs.\n"
        "Fix: patch `pathlib.Path.home` to return tmp_path (be hermetic). If it only\n"
        "READS the real path, add it to ALLOWED_TESTS with a reason.\n\n"
        + "\n".join(f"  {m}: line(s) {h}" for m, h in sorted(unexpected.items()))
    )


def test_allowed_tests_has_no_stale_entries() -> None:
    """Made one hermetic (or removed the reference)? Delete its ALLOWED_TESTS entry, so
    the list cannot rot into a rubber stamp."""
    stale = sorted(set(ALLOWED_TESTS) - set(_test_offenders()))
    assert not stale, (
        "These tests no longer reference the raw home path — delete their ALLOWED_TESTS "
        "entries:\n" + "\n".join(f"  {m}" for m in stale)
    )


def test_the_agent_pid_is_written_where_it_is_read() -> None:
    """THE REGRESSION: the writer used Path.home(), all three readers use config_dir().

    Under a custom NAVIG_CONFIG_DIR the agent became unstoppable — `navig agent stop` and
    `navig agent status` looked in a directory the running agent never wrote to.
    """
    from navig.commands.agent import _get_agent_config_dir
    from navig.platform.paths import config_dir

    assert "agent/runner.py" not in _offenders(), (
        "the agent pid path hardcodes the real home again — `navig agent stop` would go blind"
    )
    # writer target == reader target
    assert _get_agent_config_dir() == config_dir() / "agent"


def test_gateway_json_reader_agrees_with_the_writer(tmp_path, monkeypatch) -> None:
    """REGRESSION: the gateway WRITES gateway.json to config_dir() (gateway/server.py) and
    gateway_client.py reads it from there — but scheduler/habit_store.py read it from
    `Path.home()/".navig"`. Under a custom NAVIG_CONFIG_DIR the scheduler could never find
    the live gateway, so every habit/cron surface silently lost its HTTP path to it.
    """
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    import json

    from navig.platform.paths import config_dir
    from navig.scheduler import habit_store

    (config_dir() / "gateway.json").write_text(
        json.dumps({"url": "http://127.0.0.1:55555"}), encoding="utf-8")
    assert habit_store._gateway_url() == "http://127.0.0.1:55555", (
        "habit_store reads gateway.json from somewhere the gateway does not write it"
    )


def test_deck_navig_dir_follows_the_configured_dir(tmp_path, monkeypatch) -> None:
    """REGRESSION: the deck's `_navig_dir()` feeds tasks.json AND the spaces list, but spaces
    are written to config_dir()/spaces (commands/install.py). Hardcoding the home meant the
    deck listed a different set of spaces than the CLI had installed.
    """
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    from navig.gateway.deck.routes.apps import _navig_dir
    from navig.platform.paths import config_dir

    assert _navig_dir() == config_dir() == tmp_path


def test_spaces_root_is_the_same_dir_everywhere(tmp_path, monkeypatch) -> None:
    """`navig install` writes spaces to config_dir()/spaces; `navig wire` classified a space
    as "root" vs "external" by comparing against ~/.navig/spaces. Under a custom config dir a
    space the CLI had just installed was mis-registered as external.
    """
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    from navig.commands.install import _dest_for
    from navig.platform.paths import config_dir

    assert _dest_for("space", "demo") == config_dir() / "spaces" / "demo"


def test_literal_detector_catches_the_expanduser_and_path_spellings() -> None:
    """The #192 leftover was `os.path.expanduser("~/.navig/debug.log")` — invisible to the
    original `Path.home()` matcher. Prove the literal detector sees both direct spellings and
    ignores user paths + prose."""
    import ast as _ast

    def _hits(src: str) -> bool:
        return any(_is_home_navig_literal(n) for n in _ast.walk(_ast.parse(src)))

    # caught — hardcoded ~/.navig literals
    assert _hits('import os\np = os.path.expanduser("~/.navig/debug.log")')
    assert _hits('from pathlib import Path\np = Path("~/.navig/flows/x.jsonl")')
    assert _hits('import pathlib\np = pathlib.Path("~/.navig")')
    assert _hits('p = expanduser("~/.navig/scripts")')

    # NOT caught — a user-supplied path (variable), never a hardcoded navig literal
    assert not _hits('from pathlib import Path\np = Path(user_cfg).expanduser()')
    assert not _hits('import os\np = os.path.expanduser(some_path)')
    # NOT caught — a different ~/ path
    assert not _hits('from pathlib import Path\np = Path("~/incident.navbox")')
    # NOT caught — the literal only appears in a docstring / comment (AST sees calls, not prose)
    assert not _hits('"""Config lives in ~/.navig/config.yaml."""\nx = 1')
    assert not _hits('x = 1  # reads ~/.navig/debug.log')


def test_the_192_debug_log_leftover_is_gone() -> None:
    """REGRESSION: telegram_commands.py had two `os.path.expanduser("~/.navig/debug.log")`
    reads (the #192 decoy) that the earlier sweep and the pre-hardening guard both missed.
    They must resolve through debug_log_path()/log_dir() now, not a home literal."""
    import ast as _ast

    src = (PKG / "gateway" / "channels" / "telegram_commands.py").read_text(encoding="utf-8")
    tree = _ast.parse(src)
    bad = [
        n for n in _ast.walk(tree)
        if _is_home_navig_literal(n)
        and isinstance(n.args[0], _ast.Constant)
        and "debug.log" in str(n.args[0].value)
    ]
    assert not bad, "a ~/.navig/debug.log literal is back in telegram_commands.py"


# ── the detector must see the dodge that hid three real bugs ─────────────────


def test_binding_home_to_a_local_does_not_evade_the_detector() -> None:
    """`home = Path.home()` then `home / ".navig"` — the exact shape the guard used to miss.

    Green over a real offender is worse than no guard: `navig gateway stop` read a hardcoded
    ~/.navig/gateway.pid for months while this suite passed.
    """
    src = 'home = Path.home()\nf = home / ".navig" / "gateway.pid"\n'
    tree = ast.parse(src)
    names = _home_bound_names(tree)
    assert names == {"home"}
    assert any(_is_bound_home_navig(n, names) for n in ast.walk(tree))


def test_the_direct_spelling_is_still_caught() -> None:
    """Anti-vacuity for the widening: the original shape must not have been lost."""
    tree = ast.parse('f = Path.home() / ".navig" / "x"\n')
    assert any(_is_home_navig(n) for n in ast.walk(tree))


def test_an_unrelated_local_joined_with_navig_is_not_flagged() -> None:
    """Precision: only names actually bound from .home() count, or the guard cries wolf."""
    src = 'base = Path(user_supplied)\nf = base / ".navig" / "x"\n'
    tree = ast.parse(src)
    names = _home_bound_names(tree)
    assert names == set()
    assert not any(_is_bound_home_navig(n, names) for n in ast.walk(tree))


def test_a_home_bound_name_joined_with_something_else_is_not_flagged() -> None:
    """`home / "Documents"` is an ordinary home path, not a navig split-brain."""
    src = 'home = Path.home()\nf = home / "Documents"\n'
    tree = ast.parse(src)
    assert not any(_is_bound_home_navig(n, _home_bound_names(tree)) for n in ast.walk(tree))


# ─────────────────────────────────────────────────────────────────────────────
# THE REGRESSION the two removed ALLOWED entries were hiding.
#
# `_run_startup_migrations()` runs on EVERY `navig` invocation and passed
# `Path.home() / ".navig"` as the migration root. The root is not a home path — it is
# the config root: the migration rewrites `<root>/config.yaml`, writes
# `<root>/cache/active_space.txt` (the active-space pointer that `config.py`'s
# `active_space_file` docstring calls "the single location that all three agree on"),
# and `shutil.move`s `<root>/workspace` into `<root>/spaces/default/legacy-workspace`.
#
# Under a custom NAVIG_CONFIG_DIR that hardcoded home produced three distinct faults:
#   1. It split ONE function across two roots — the payload moved into
#      `~/.navig/spaces/default/`, while `_ensure_default_space()`, called inside the
#      same function, scaffolds `config_dir()/spaces/default/`.
#   2. It rewrote a `config.yaml` this install does not own, and derived the active
#      space by reading that foreign file.
#   3. On a machine with no `~/.navig` at all it CREATED one (`mkdir(parents=True)` for
#      the config file and the cache dir) — a startup path conjuring a config tree the
#      operator does not use. Same shape as `navig init` creating a vault in the user's
#      project (34002599a).
# The configured dir, meanwhile, was never migrated: it kept the legacy layout forever.


def test_the_startup_migration_targets_the_configured_dir(tmp_path, monkeypatch) -> None:
    """The root handed to the migration must be `config_dir()`, never the raw home."""
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))

    import navig.main as main_mod
    from navig.migrations import workspace_to_spaces
    from navig.platform.paths import config_dir

    seen: list[Path] = []
    monkeypatch.setattr(
        workspace_to_spaces, "migrate_workspace_to_spaces",
        lambda root, **kw: seen.append(Path(root)),
    )
    monkeypatch.setattr(
        workspace_to_spaces, "ensure_no_stale_spaces_registration", lambda: None
    )

    main_mod._run_startup_migrations()

    # Anti-vacuity: `_run_startup_migrations` swallows every exception at DEBUG level, so a
    # wrong patch target (or an import error) would leave `seen` empty and the equality
    # assertions below would never run.
    assert seen, "the migration was never invoked — this test proved nothing"
    assert seen[0] == config_dir() == tmp_path, (
        f"startup migration targets {seen[0]}, but this install's config dir is {config_dir()}"
    )


def test_the_migration_never_touches_the_real_home(tmp_path, monkeypatch) -> None:
    """End to end: with a custom config dir, `~/.navig` is neither read nor created.

    Hermetic — `pathlib.Path.home` is redirected into the sandbox, so "the real home" here
    is an empty tmp dir. Before the fix this test found `<home>/.navig/config.yaml` and
    `<home>/.navig/cache/active_space.txt` conjured out of nothing.
    """
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    cfg_dir = tmp_path / "configured"
    cfg_dir.mkdir()

    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(cfg_dir))

    from navig.config import reset_config_manager

    reset_config_manager()
    monkeypatch.setattr(
        "navig.migrations.workspace_to_spaces.ensure_no_stale_spaces_registration",
        lambda: None,
    )

    # A legacy payload in the CONFIGURED dir — the layout that actually needs migrating.
    legacy = cfg_dir / "workspace"
    legacy.mkdir()
    (legacy / "SOUL.md").write_text("identity", encoding="utf-8")

    try:
        import navig.main as main_mod

        main_mod._run_startup_migrations()

        moved = cfg_dir / "spaces" / "default" / "legacy-workspace" / "SOUL.md"
        assert moved.is_file(), (
            "the configured dir's legacy workspace was not migrated — the migration ran "
            "against some other root"
        )
        assert not (fake_home / ".navig").exists(), (
            "startup created a ~/.navig tree on a machine that uses a different config dir: "
            f"{sorted(p.name for p in (fake_home / '.navig').rglob('*'))}"
        )
    finally:
        reset_config_manager()


def test_the_migration_uses_one_root_for_payload_and_scaffolding(tmp_path, monkeypatch) -> None:
    """Payload move and `_ensure_default_space()` must land in the SAME spaces root.

    `migrate_workspace_to_spaces` moves the payload under `<root>/spaces/…` from its
    argument, but calls `_ensure_default_space()`, which resolves through
    `config_dir()`. Those agree only when the argument IS the config dir — otherwise one
    "default" space is scaffolded in one tree while the migrated payload lands in another.
    """
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    cfg_dir = tmp_path / "configured"
    cfg_dir.mkdir()

    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(cfg_dir))

    from navig.config import reset_config_manager

    reset_config_manager()
    monkeypatch.setattr(
        "navig.migrations.workspace_to_spaces.ensure_no_stale_spaces_registration",
        lambda: None,
    )

    legacy = cfg_dir / "workspace"
    legacy.mkdir()
    (legacy / "notes.md").write_text("x", encoding="utf-8")

    try:
        import navig.main as main_mod
        from navig.commands.space import _spaces_dir

        main_mod._run_startup_migrations()

        scaffold_root = _spaces_dir(create=False) / "default"
        payload_root = cfg_dir / "spaces" / "default"
        assert scaffold_root == payload_root, (
            f"the default space is scaffolded at {scaffold_root} but the migrated payload "
            f"lands at {payload_root} — one migration, two roots"
        )
        assert (payload_root / "legacy-workspace" / "notes.md").is_file()
    finally:
        reset_config_manager()
