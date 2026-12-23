"""No `core/tests/<name>/__init__.py` may claim a name the suite imports for real.

`core/tests/` has no `__init__.py` of its own, so pytest walks a test file's package
root only as far as the first directory that HAS one. For
`core/tests/requests/test_x.py` that walk stops at `core/tests/`, the module is named
`requests.test_x`, and pytest loads its parent package — `core/tests/requests/__init__.py`
— into `sys.modules` under the bare top-level name `requests`. From that moment every
later `import requests` in that interpreter reads the cache and gets the TEST package.

Measured 2026-10-27, on the branch that added that (empty) marker: the pair passed when
run alone and reddened the land gate in the suite — the nine
`tests/cli/test_doctor_honesty.py` tests doing a function-local `import requests` failed
with

    AttributeError: <module 'requests' from '.../core/tests/requests/__init__.py'>
        has no attribute 'get'

because collection imports `tests/requests/…` before those tests RUN, so their `import`
hits the poisoned cache. Order decides it — green solo, red under xdist — which is
exactly the shape this repo keeps having to re-derive (see
`test_sys_modules_eviction.py` for the eviction twin of it).

The directory name itself is right — it mirrors `core/navig/requests/` — so the fix was
to drop the package marker: without `__init__.py` the walk stops there, no top-level
name is claimed, and site-packages' regular `requests` wins over the namespace portion.
That leaves nothing in the tree asserting it, which is what this guard is.

One question per `core/tests/*/__init__.py`: does that bare name also resolve to a real
module **in an environment where something imports that bare name**? A namespace package
(a directory with no module behind it) resolves to nothing and cannot hijack anything, so
it is not a finding — and neither is a file that is only reachable from some component's
own private directory (see `_shared_search_path`), because nothing in this suite ever
imports such a name bare.
"""

from __future__ import annotations

import sys
from importlib.machinery import PathFinder
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
CORE = TESTS.parent
REPO = CORE.parent

# With a package marker of its own, `core/tests` stops being the package root: pytest
# then names the same module `tests.<name>.test_x` and claims no top-level name at all.
_ROOT_IS_PACKAGED = (TESTS / "__init__.py").exists()


def _shared_search_path() -> list[str]:
    """The ``sys.path`` entries that define a name this repo actually imports bare.

    A test package only hijacks an import in an interpreter that both collects it and
    imports that bare name for real, so resolution must come from a root both sides
    share:

    * the standard library (also checked by name against ``sys.stdlib_module_names``);
    * anything installed outside the tree — ``site-packages`` wherever it lives (a venv
      inside the repo included), a ``PYTHONPATH`` install. This is the class the
      ``core/tests/requests/`` incident belonged to: real `requests` was installed, and
      the suite did `import requests` for real;
    * this repo's own top-level import roots: ``core/`` (which exposes ``navig``) and
      the repo root, which ``core/conftest.py`` deliberately keeps on ``sys.path``.

    Everything else inside the tree — ``plugins/<name>/``, ``core/tools``,
    ``core/tests`` itself — is residue of *another* component's tests inserting its own
    directory: ``tests/reflex_acceptance/test_architecture_guards.py`` leaves
    ``plugins/navig-tasks`` on ``sys.path`` for the rest of the worker's session, and
    ``test_surfaces_acceptance.py`` does the same for more of them. A module reachable
    only from such a private directory is not a bare name this suite imports. Measured
    2026-10-27: that residue put ``plugins/navig-mini`` on the path and made the
    long-standing ``core/tests/agent/`` package trip this guard, while nothing under
    `core/` or `registry/` contains a top-level `import agent` — only navig-mini's own
    tests do, in their own session where ``core/tests/agent/`` is never collected.
    """
    shared: list[str] = []
    for entry in sys.path:
        if "site-packages" in entry.lower():            # installed, venv in-tree included
            shared.append(entry)
            continue
        try:
            resolved = Path(entry or ".").resolve()
        except OSError:                       # an unreadable entry is not this guard's call
            shared.append(entry)
            continue
        # this repo's own top-level roots, or anything outside the tree (stdlib,
        # installs, PYTHONPATH) — never a component's private directory inside it
        if resolved in (REPO, CORE) or REPO not in resolved.parents:
            shared.append(entry)
    return shared


def _hijacks() -> tuple[list[str], int]:
    """(one line per colliding test package, how many were inspected)."""
    hits: list[str] = []
    markers = sorted(TESTS.glob("*/__init__.py"))
    if _ROOT_IS_PACKAGED:
        return [], len(markers)
    path = _shared_search_path()
    for marker in markers:
        name = marker.parent.name
        if name in sys.stdlib_module_names:    # `import json` gets the test package everywhere
            hits.append(
                f"{name}  <-  core/tests/{name}/  also resolves to the standard library"
            )
            continue
        spec = PathFinder.find_spec(name, path)
        if spec is None or not spec.origin:    # absent, or a namespace package: nothing to take
            continue
        hits.append(f"{name}  <-  core/tests/{name}/  also resolves to {spec.origin}")
    return hits, len(markers)


def test_no_test_package_claims_an_importable_module_name() -> None:
    hits, scanned = _hijacks()

    # Anti-vacuity: a scan that walked nothing reports no hijacks and looks exactly like
    # a clean tree. ~66 package markers exist; the floor is far below that.
    assert scanned >= 40, (
        f"only {scanned} test packages inspected — the walk is broken, so a clean result "
        "here would mean nothing"
    )

    # Anti-vacuity for the narrowed resolution: `core/` must be one of the roots. A
    # broken filter that dropped it would make every in-repo name silently unresolvable.
    assert CORE in {Path(p or ".").resolve() for p in _shared_search_path()}, (
        "the suite's own import root (core/) dropped out of the shared search path, so "
        "no in-repo module could be detected and a clean result here would mean nothing"
    )

    assert not hits, (
        "these test packages occupy a name that also resolves to a real module, so "
        "pytest's import of the test registers the TEST package in sys.modules under "
        "that name and every later `import <name>` in the same interpreter gets it "
        "instead of the library:\n  "
        + "\n  ".join(hits)
        + "\n\nRename the directory, or drop its `__init__.py` — with no marker pytest "
        "never asks for the top-level name, and the real module wins the import."
    )
