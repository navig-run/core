"""The speculative executor is PROCESS-GLOBAL — no test may leak it to the next.

`navig.agent.speculative.get_speculative_executor()` builds ONE executor per process and
binds it to whatever `_AGENT_REGISTRY.dispatch` is live at that moment. A test that runs
the agent loop against a fake registry therefore leaves that fake wired into every later
tool dispatch in the same worker — monkeypatch restores the registry attribute, not the
bound method the executor captured.

Measured 2026-12-13: `test_agent_parallel_tool_dispatch.py` received `"ok"` for every tool
call (`test_agent_modules.py`'s `_FakeRegistry`) and failed with `assert 'read_file' in []`
inside the land gate only — blocking lands since 2026-10-26 — while it passed alone and
across all of `tests/agent`. The reset existed, in `tests/agent/conftest.py`, but in the
gate's targeted selection (explicit mixed-directory files, `--import-mode=importlib`) that
directory conftest's autouse fixture attached to 0 of 269 agent items. The two files below
are the minimal collection that detaches it.

The containment now lives in `tests/conftest.py::_reset_speculative_executor_global`. This
pins it end-to-end: it replays an in-file polluter and victim INSIDE that collection, in a
subprocess, so the guard fails if the reset ever moves back to a conftest that can detach.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

CORE_ROOT = Path(__file__).resolve().parents[2]
THIS_FILE = "tests/agent/test_speculative_executor_isolation.py"

# Collecting these two together (with any tests/agent file) detached the agent directory
# conftest's autouse fixtures — measured by collect-only, minimised from the 61-file gate run.
TRIGGER_FILES = (
    "tests/agent/tools/test_repo_search_tools.py",
    "tests/test_registry_repo.py",
)


class _LeakedDispatcher:
    def dispatch(self, name, args, vault_injector=None):  # noqa: ARG002
        return "leaked"


def test_a_stale_executor_can_be_left_behind() -> None:
    """Creates the PROCESS-GLOBAL executor bound to a fake and leaves it there.

    On its own it proves the singleton captures the dispatcher it was built with. Run
    before the victim by the subprocess guard below, it is the leak that must be contained.
    """
    from navig.agent.speculative import get_speculative_executor, reset_speculative_executor

    reset_speculative_executor()
    executor = get_speculative_executor(dispatch_fn=_LeakedDispatcher().dispatch)
    if executor is None:
        pytest.skip("speculative execution is disabled in this environment's config")
    assert get_speculative_executor() is executor, "the singleton must be reused"


def test_a_test_starts_with_no_executor() -> None:
    """The victim: whatever an earlier test built must be gone before this one starts."""
    import navig.agent.speculative as spec

    leaked = vars(spec).get("_speculative_executor")
    assert leaked is None, (
        f"a speculative executor survived from an earlier test: {leaked!r} — every tool "
        "call in this test would be dispatched to that test's dead fake"
    )


@pytest.mark.integration
def test_the_reset_holds_in_the_collection_that_detached_it(tmp_path: Path) -> None:
    for rel in (*TRIGGER_FILES, THIS_FILE):
        assert (CORE_ROOT / rel).exists(), (
            f"{rel} is gone — this guard replays a measured collection, and a renamed file "
            "would make it pass having reproduced nothing. Re-point it at the moved file."
        )

    env = dict(os.environ)
    # Pin the subprocess to THIS tree: the editable install may resolve `navig` to the
    # main checkout, which would validate main's conftest instead of the change under test.
    env["PYTHONPATH"] = str(CORE_ROOT)
    home = tmp_path / "home"
    home.mkdir()
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["NAVIG_CONFIG_DIR"] = str(home / ".navig")
    env["NAVIG_DATA_DIR"] = str(tmp_path / "data")

    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", *TRIGGER_FILES, THIS_FILE,
            # Collect all three (the collection IS the trigger), run only the pair.
            "-k", "a_stale_executor_can_be_left_behind or a_test_starts_with_no_executor",
            "-q", "-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:randomly",
        ],
        cwd=CORE_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )

    assert proc.returncode == 0, (
        "A speculative executor leaked from one test into the next in the gate-shaped "
        "collection. The reset lives in tests/conftest.py::_reset_speculative_executor_global."
        f"\n\n{proc.stdout[-4000:]}\n{proc.stderr[-2000:]}"
    )
    # Both must actually RUN — a `-k` that matches nothing exits 5, but a skip would pass.
    assert "2 passed" in proc.stdout, (
        f"expected the polluter and the victim to run and pass\n{proc.stdout[-4000:]}"
    )
