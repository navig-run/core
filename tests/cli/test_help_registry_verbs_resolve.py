"""Every verb the built-in help advertises must be a command the CLI can run.

``HELP_REGISTRY`` is what ``navig <group>`` and ``navig help <group>`` print. It is a
hand-written table beside the real command tree, and nothing compared the two. Measured
2026-12-19 over 366 advertised verbs: five named commands that do not exist —
``mcp uninstall``, ``mcp stop``, ``mcp restart``, ``mcp config`` and ``scaffold list`` — so
the help for those two groups sent the operator to "No such command".

Notation entries are not verbs and are skipped: ``(default)``, ``<name>``, ``*``.
"""

from __future__ import annotations

import pytest
from typer.main import get_command

from navig.cli.help_dictionaries import HELP_REGISTRY
from navig.core.click_compat import click_module, is_group

# The click Typer runs on, never a bare `import click`: Typer 0.27 vendors its own, and
# `isinstance(cmd, click.Group)` is False for every command there.
click = click_module()


@pytest.fixture(scope="module")
def root():
    from navig.cli import app
    from navig.cli.registration import _register_external_commands

    _register_external_commands(register_all=True, target_app=app)
    return get_command(app)


def _is_notation(verb: str) -> bool:
    return verb[:1] in "(<*["


def _advertised() -> list[tuple[str, str]]:
    return [
        (group, verb)
        for group, info in HELP_REGISTRY.items()
        for verb in (info.get("commands") or {})
        if not _is_notation(verb)
    ]


def _resolves(group_cmd, verb: str) -> bool:
    cur = group_cmd
    for word in verb.split():
        if _is_notation(word) or word.startswith("-"):
            break  # an argument or a flag: the command path ended before it
        if not is_group(cur):
            break
        nxt = cur.get_command(click.Context(cur), word)
        if nxt is None:
            return False
        cur = nxt
    return True


def test_the_table_is_large_enough_to_mean_something() -> None:
    """An emptied table, or a changed shape, would make the check below pass vacuously."""
    assert len(_advertised()) > 250


def test_every_advertised_verb_is_a_real_command(root) -> None:
    ctx = click.Context(root)
    dead: list[str] = []
    checked = 0
    for group, verb in _advertised():
        group_cmd = root.get_command(ctx, group)
        if group_cmd is None:
            # A group owned by a plugin that is not installed in this environment. The
            # floor below keeps "nothing was installed" from reading as "nothing is wrong".
            continue
        checked += 1
        if not _resolves(group_cmd, verb):
            dead.append(f"navig {group} {verb}")
    assert checked > 200, f"only {checked} advertised verbs could be checked"
    assert not dead, (
        "the built-in help advertises commands that do not exist — fix the entry in "
        "navig/cli/help_dictionaries.py:\n  " + "\n  ".join(dead)
    )
