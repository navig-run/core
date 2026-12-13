"""A sub-group mounted with ``add_typer(sub_app)`` is a command tree, name or no name.

``parent.add_typer(air_app)`` (no ``name=``) leaves ``group_info.name`` as a falsy
``DefaultPlaceholder``; the group's real name lives on ``air_app``'s own
``typer.Typer(name="air")``. The manifest walker used to read only ``group_info.name`` and
silently dropped every such tree - 25 ``navig obs <group>`` trees, ``obs air`` among them -
from the manifest, the completions and the docs, though each runs fine.
"""

from __future__ import annotations

import typer

from navig.registry.manifest import _group_name, _iter_typer_commands


def _tree() -> typer.Typer:
    child = typer.Typer(name="air")

    @child.command("take")
    def take() -> None:  # pragma: no cover - never invoked
        """Take the air."""

    named = typer.Typer()

    @named.command("ping")
    def ping() -> None:  # pragma: no cover - never invoked
        """Ping."""

    parent = typer.Typer()
    parent.add_typer(child)  # name comes from the sub-app
    parent.add_typer(named, name="net")  # explicit name wins
    parent.add_typer(typer.Typer())  # no name anywhere: not a command tree
    return parent


def test_group_name_prefers_explicit_then_the_sub_apps_own_name() -> None:
    groups = _tree().registered_groups
    assert [_group_name(g) for g in groups] == ["air", "net", None]


def test_unnamed_add_typer_subgroup_is_walked() -> None:
    paths = {c["path"] for c in _iter_typer_commands(_tree(), ["navig", "obs"])}
    assert paths == {"navig obs air take", "navig obs net ping"}
