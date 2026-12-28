"""Hard-dependency floors must name the release core actually needs.

pip's default upgrade strategy is `only-if-needed`: `pip install -U navig` keeps any
installed dependency that still satisfies the declared floor. So a floor that lags the
version core relies on is not cosmetic — an upgraded install keeps the old package, and
whatever the newer one provides is simply missing (or, for a security fix, still
vulnerable). These tests pin the floor to the first release that has what core needs.
"""

from __future__ import annotations

from pathlib import Path

import tomllib
from packaging.requirements import Requirement
from packaging.version import Version

CORE = Path(__file__).resolve().parents[2]
REPO = CORE.parent


def _floors() -> dict[tuple[str, str], Version]:
    """``(name, marker) -> minimum`` for every `>=` in `[project.dependencies]`."""
    project = tomllib.loads((CORE / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    out: dict[tuple[str, str], Version] = {}
    for dep in project["dependencies"]:
        req = Requirement(dep)
        for spec in req.specifier:
            if spec.operator == ">=":
                out[(req.name.lower(), str(req.marker or ""))] = Version(spec.version)
    return out


# First navig-contacts release that ships `navig contacts resolve`.
FIRST_WITH_CONTACTS_RESOLVE = Version("0.3.0")


def test_navig_contacts_floor_covers_contacts_resolve() -> None:
    source = (REPO / "plugins/navig-contacts/navig_contacts/commands/contacts.py").read_text(
        encoding="utf-8"
    )
    assert '@app.command("resolve")' in source, "the verb this floor protects has moved"
    floor = _floors()[("navig-contacts", "")]
    assert floor >= FIRST_WITH_CONTACTS_RESOLVE, (
        f"core declares navig-contacts>={floor}, but `navig contacts resolve` needs "
        f"{FIRST_WITH_CONTACTS_RESOLVE}; `pip install -U navig` keeps the older package"
    )


# Security floors: the first release carrying the fix requirements.lock pins for.
# aiohttp below CPython 3.14 only — the 3.14 branch is capped <3.13 by a documented
# trade-off (pyproject.toml) and cannot reach the fix.
SECURITY_FLOORS = {
    ("aiohttp", 'python_version < "3.14"'): Version("3.14.3"),  # GHSA-cq5v-8q36-5273
    ("cryptography", ""): Version("50.0.0"),  # the >=44.0.0,<50.0.0 advisory
    ("pypdf", ""): Version("7.2.0"),  # GHSA-vxwm-8m4v-3m2w
}


def test_security_fixes_reach_upgraded_installs() -> None:
    floors = _floors()
    for key, needed in SECURITY_FLOORS.items():
        assert key in floors, f"no `>=` floor for {key} in [project.dependencies]"
        assert floors[key] >= needed, (
            f"{key[0]}>={floors[key]} lets `pip install -U navig` keep a vulnerable "
            f"{key[0]}; the patched release is {needed}"
        )
