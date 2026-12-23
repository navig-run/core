"""A command that says it is NOT IMPLEMENTED must not exit 0.

Companion to `test_command_exit_honesty.py`, which bans `ch.error(...)` + exit 0 across
the whole tree. That ban keys on **`ch.error`** — and every stub in this repo announces
itself with **`ch.warning`**, the one escape hatch that guard cannot see. So twenty stub
commands printed "navig X is not yet implemented in this build." and returned SUCCESS.

Measured before the fix: `navig origin`, `navig node list`, `navig radar list`,
`navig sync status`, `navig watch list`, `navig replay list` and
`navig portable validate` all exited **0**. A script branching on `$?`, or an agent asked
to "check sync status", reads that as done. It is the phantom-success shape the exit-honesty
sweep exists to kill, wearing a different helper.

The rule is narrow on purpose: it fires only on the project's own stub marker, so it makes
no judgement about `ch.warning` in general (a warning followed by real work is fine, and
`test_command_exit_honesty.py`'s exemption list documents why a blanket ban would not
work). Implementing a command removes the marker and the rule stops applying — the guard
cannot become a reason to keep a stub.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from navig.core.click_compat import click_module, is_group

# The click TYPER runs on; a separately installed copy is a different class hierarchy.
click = click_module()

#: The project's own stub marker, plus the phrasings a stub reaches for when someone
#: writes one by hand. Scoped to *announcement* wording so an ordinary warning is untouched.
_MARKERS = (
    "not yet implemented",
    "not implemented",
    "coming soon",
)
#: The sentence `navig/commands/` stubs used to print — the synthetic stub in the
#: detector test below still announces itself with it.
MARKER = "not yet implemented in this build"


def _repo_root() -> Path:
    # core/tests/quality/<this file> → repo root
    return Path(__file__).resolve().parents[3]


def _command_modules() -> list[Path]:
    """Every module that can define a CLI command — core AND plugins.

    Scoped by SURFACE, not by address. The first version of this guard scanned
    `navig/commands/` alone and missed `navig email search`, which printed
    "Searching for: <query>" and then "coming soon" and exited 0 — a plugin command,
    outside the folder, doing exactly what the guard was written to ban. An
    address-scoped guard has hidden a class three separate times in this repo
    (`private/harbor` is the worst case), so plugins and the closed plugin are in scope.
    """
    import navig.commands as pkg

    out = sorted(p for p in Path(pkg.__file__).parent.glob("*.py") if p.name != "__init__.py")
    for root in (_repo_root() / "plugins", _repo_root() / "private" / "harbor"):
        if not root.exists():
            continue
        out += sorted(
            p
            for p in root.rglob("*.py")
            if "__pycache__" not in p.parts and "tests" not in p.parts
        )
    return out


#: Calls that only print. An announcement followed by nothing but these still returns 0.
_PRINTERS = frozenset(
    {"warning", "info", "error", "dim", "print", "success", "hint", "raw_print", "panel"}
)


def _call_text(call: ast.Call) -> str:
    parts: list[str] = []
    for arg in call.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            parts.append(arg.value)
        elif isinstance(arg, ast.JoinedStr):  # `navig email search` used an f-string
            parts += [
                v.value for v in arg.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            ]
    return " ".join(parts).lower()


def _is_print(stmt: ast.stmt) -> bool:
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
        return False
    func = stmt.value.func
    return getattr(func, "attr", getattr(func, "id", None)) in _PRINTERS


def _tail_blocks(body: list[ast.stmt]):
    """Every statement list from which control falls off the END of the function."""
    yield body
    if not body:
        return
    last = body[-1]
    if isinstance(last, ast.If):
        yield from _tail_blocks(last.body)
        yield from _tail_blocks(last.orelse)
    elif isinstance(last, (ast.With, ast.AsyncWith)):
        yield from _tail_blocks(last.body)
    elif isinstance(last, ast.Try):
        yield from _tail_blocks(last.body)
        for handler in last.handlers:
            yield from _tail_blocks(handler.body)
        yield from _tail_blocks(last.orelse)


def _stub_functions(path: Path):
    """Functions that announce "not implemented" and then fall off the end.

    The first version asked for the announcement to be the function's LAST statement, and
    two stubs walked past it for months (found 2026-12-19): `navig install`'s helper printed
    one more line after the warning (a "track progress" link), and `navig ahk install
    --portable` announced inside an `if` branch and then printed a download link. So the
    rule is now: the announcement sits in a block control falls out of — the function body,
    or a branch in tail position — and everything after it in that block only prints.

    Still deliberately narrow: an announcement followed by real work, a `return` or a
    `raise` is not flagged.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not fn.body:
            continue
        for block in _tail_blocks(fn.body):
            hit = next(
                (
                    stmt
                    for i, stmt in enumerate(block)
                    if _is_print(stmt)
                    and any(m in _call_text(stmt.value) for m in _MARKERS)
                    and all(_is_print(later) for later in block[i + 1 :])
                ),
                None,
            )
            if hit is not None:
                yield fn.name, hit.lineno
                break


def _is_marker_warning(call: ast.Call) -> bool:
    """A ``*.warning(...)`` call whose message carries one of the stub ``_MARKERS``."""
    if getattr(call.func, "attr", None) != "warning":
        return False
    first = call.args[0] if call.args else None
    # An f-string announcement counts too — `navig email search` used one.
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        text = first.value
    elif isinstance(first, ast.JoinedStr):
        text = "".join(
            v.value for v in first.values
            if isinstance(v, ast.Constant) and isinstance(v.value, str)
        )
    else:
        text = ""
    return any(m in text.lower() for m in _MARKERS)


def _marker_warnings(path: Path) -> int:
    """How many real stub-announcement warning CALLS ``path`` makes (prose does not count)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return 0
    return sum(1 for n in ast.walk(tree) if isinstance(n, ast.Call) and _is_marker_warning(n))


def test_the_marker_still_exists_somewhere():
    """If every stub is implemented this guard is vacuous — and that is worth noticing
    rather than silently passing forever. Delete it when the count reaches zero.

    Counted from detected warning CALLS, not raw text: a docstring recalling that a
    command "used to say" the marker kept a substring search green with no stub left.
    """
    found = sum(_marker_warnings(p) for p in _command_modules())
    assert found, (
        f"no command still announces itself with any of {_MARKERS} — every stub is "
        "implemented, so this guard has nothing left to protect and should be deleted"
    )


def test_the_vacuity_count_ignores_prose(tmp_path: Path) -> None:
    prose = tmp_path / "prose_cmd.py"
    prose.write_text(
        f'def thing():\n    """It used to say {MARKER!r}."""\n    return 1\n',
        encoding="utf-8",
    )
    assert _marker_warnings(prose) == 0
    stub = tmp_path / "stub_cmd.py"
    stub.write_text(f"def thing(ch):\n    ch.warning('thing is {MARKER}.')\n", encoding="utf-8")
    assert _marker_warnings(stub) == 1


def test_no_unimplemented_command_returns_success() -> None:
    offenders = []
    for path in _command_modules():
        for name, lineno in _stub_functions(path):
            offenders.append(f"{path.name}:{lineno} {name}() announces 'not implemented' then returns 0")
    assert not offenders, (
        "these commands tell the user they do nothing and tell the SHELL they succeeded:\n  "
        + "\n  ".join(offenders)
        + "\n\nEnd the stub with `raise typer.Exit(1)`."
    )


def test_the_guard_actually_detects_the_shape(tmp_path: Path) -> None:
    """Anti-vacuity: prove the AST walk finds the shape it bans, so a zero above means
    'clean' rather than 'the detector is broken'."""
    sample = tmp_path / "stub_cmd.py"
    sample.write_text(
        "import typer\n"
        "app = typer.Typer()\n"
        "@app.command()\n"
        "def thing():\n"
        "    from navig import console_helper as ch\n"
        f"    ch.warning('navig thing is {MARKER}.')\n",
        encoding="utf-8",
    )
    assert [n for n, _ in _stub_functions(sample)] == ["thing"]

    fixed = tmp_path / "fixed_cmd.py"
    fixed.write_text(
        "import typer\n"
        "app = typer.Typer()\n"
        "@app.command()\n"
        "def thing():\n"
        "    from navig import console_helper as ch\n"
        f"    ch.warning('navig thing is {MARKER}.')\n"
        "    raise typer.Exit(1)\n",
        encoding="utf-8",
    )
    assert list(_stub_functions(fixed)) == []


def test_the_guard_sees_the_two_shapes_that_got_past_it(tmp_path: Path) -> None:
    """Both were live until 2026-12-19; neither ended on the announcement itself."""
    helper = tmp_path / "helper_cmd.py"
    helper.write_text(
        "from navig import console_helper as ch\n"
        "def _not_implemented(name):\n"
        "    ch.warning(f\"'{name}' is not yet implemented.\")\n"
        "    ch.info('  Track progress: https://example.invalid/issues')\n",
        encoding="utf-8",
    )
    assert [n for n, _ in _stub_functions(helper)] == ["_not_implemented"]

    branch = tmp_path / "branch_cmd.py"
    branch.write_text(
        "from navig import console_helper as ch\n"
        "def install(portable, console, steps):\n"
        "    if portable:\n"
        "        ch.info('Installing the portable build')\n"
        "        ch.warning('Portable installation not yet implemented')\n"
        "        ch.info('Download it manually')\n"
        "    else:\n"
        "        console.print(steps)\n",
        encoding="utf-8",
    )
    assert [n for n, _ in _stub_functions(branch)] == ["install"]

    worked = tmp_path / "worked_cmd.py"
    worked.write_text(
        "from navig import console_helper as ch\n"
        "def test_channel(kind, run):\n"
        "    if kind == 'discord':\n"
        "        ch.dim('Discord test not yet implemented — verify in the portal.')\n"
        "    return run(kind)\n",
        encoding="utf-8",
    )
    assert list(_stub_functions(worked)) == []


# ── a stub that REDIRECTS must redirect somewhere real ───────────────────────
#
# Several stubs now name the live command that does the job — `navig agents run` points at
# `navig agent run`, `node` at `mesh peers`, `replay` at `history list`/`history replay`,
# `blueprint` at `block list`/`apply`. That is the right fix for a dead duplicate (this
# repo bans parallel systems), but it creates the exact hazard the rest of this session
# was spent closing: printed advice naming a command, which rots when a verb is renamed.
# So the advice is resolved through the real Click tree, flags included.

_ADVICE = re.compile(r"navig ((?:[a-z][a-z0-9-]*)(?: [a-z][a-z0-9-]*){0,2})")


def _redirect_targets():
    """(file, line, command words) for every `navig …` named inside a stub's message."""
    for path in _command_modules():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            if not any(m in node.value.lower() for m in _MARKERS):
                continue
            for match in _ADVICE.finditer(node.value):
                words = match.group(1).split()
                # The stub naming ITSELF is not advice — skip the leading self-reference.
                if words and words[0] == path.stem.replace("_cmd", ""):
                    continue
                if words:
                    yield path.name, node.lineno, words


def test_stub_redirects_name_commands_that_exist() -> None:
    from typer.main import get_command

    from navig.cli import app
    from navig.cli.registration import _register_external_commands

    _register_external_commands(register_all=True, target_app=app)
    root = get_command(app)

    def resolve(words):
        cur = root
        for i, word in enumerate(words):
            if not is_group(cur):
                return cur, []  # leaf command — the rest are arguments
            nxt = cur.get_command(click.Context(cur), word)
            if nxt is None:
                return None, words[i:]
            cur = nxt
        return cur, []

    broken = []
    for name, lineno, words in _redirect_targets():
        if resolve(words[:1])[0] is None:
            continue  # a group absent from THIS interpreter (an uninstalled plugin)
        command, tail = resolve(words)
        if command is None:
            broken.append(f"{name}:{lineno} points at `navig {' '.join(words)}` — no verb `{tail[0]}`")
    assert not broken, (
        "a stub redirects the user to a command that does not exist:\n  " + "\n  ".join(broken)
    )
