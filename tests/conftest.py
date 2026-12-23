"""
Shared pytest fixtures for NAVIG test suite.

This module provides common fixtures used across all test files:
- Mock configurations
- Console mocks
- Temporary directories
- Sample data factories
"""

import asyncio
import gc
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock, Mock

import pytest
import yaml

# ── Forced colour ──────────────────────────────────────────────────────────
# Typer forces a colour terminal for help and usage output when GITHUB_ACTIONS,
# FORCE_COLOR or PY_COLORS is set, and it decides once, at import time
# (typer.rich_utils.FORCE_TERMINAL). Every Actions job sets GITHUB_ACTIONS, so on
# the self-hosted runners `--help` came back full of ANSI codes and every
# `assert "--heal" in result.output` failed there while passing locally. Clear them
# before anything imports typer; tests that need colour set it themselves.
for _forced_colour in ("GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS"):
    os.environ.pop(_forced_colour, None)

# ── Git repository overrides ───────────────────────────────────────────────
# A git hook (or any caller inside one) exports GIT_DIR / GIT_INDEX_FILE /
# GIT_WORK_TREE. Inherited by a fixture's `git init` + `git config user.name` in a
# tmp dir, they re-target the OUTER repository: its .git/config came back with
# user.name=navig-test / test@navig.local, and 534 local commits were authored
# that way before anyone read the log (2026-12-15). scripts/ci-local.mjs drops the
# same list before it runs anything; a direct pytest run needs it here too.
for _git_override in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX"):
    os.environ.pop(_git_override, None)

# ── Console width ──────────────────────────────────────────────────────────
# Rich hard-wraps to the console width, and when stdout is not a tty it assumes
# **80** — a width the operator never actually uses (CLAUDE.md: "piping to a
# subprocess falsely reports 80"; the real PowerShell width is 120). At 80 a
# perfectly correct message gets a newline inserted mid-sentence, so
# `assert "nothing recorded yet" in result.output` fails on output that reads
# exactly right in a terminal.
#
# It bites intermittently, which is the expensive part: the wrap column moves
# with the message length, and these views print PATHS — under `-n auto` xdist
# lengthens tmp_path with the worker id (`popen-gw6`), so the same assert passes
# solo, passes for its directory, and fails only in the full run. Three separate
# tests were debugged this way (ledger, reversibility, audit-tail) before the
# pattern was recognised, and 215 more asserts across 75 files are exposed to it.
#
# Setting it once here removes the variable instead of teaching 215 asserts to
# tolerate it. Verified: those 75 files give 1832 passed / 1 skipped both with
# and without this, so no assertion depends on the 80-column wrap.
#
# Assigned, not `setdefault`: inheriting a narrow COLUMNS from the operator's
# shell is the very failure being removed. A test that genuinely cares about
# layout must pass its own width to the subprocess or CliRunner env it drives —
# `test_help_md_pages.py` (120) and `test_doctor_heal.py` (`_WIDE` = 160)
# already do exactly that, and still work because each builds a fresh Console.
os.environ["COLUMNS"] = "200"

# ── Timeouts fail the test, not the worker ───────────────────────────────────
# pytest-timeout's thread method os._exit()s the whole xdist worker, and under
# `--dist loadgroup` the replaced worker deadlocked main-integration at 99% until its
# 60-minute cap (2026-12-01). The soft timer fails just the slow test, by name; see
# `_timeout_soft.py`. Loaded by path because `--import-mode=importlib` keeps `tests/`
# off sys.path; conftest hooks are found by name, so re-exporting them registers them.
def _load_timeout_soft():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "navig_tests_timeout_soft", Path(__file__).with_name("_timeout_soft.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


try:
    import pytest_timeout as _pytest_timeout  # noqa: F401 - the hook only exists with it
except ImportError:  # pragma: no cover - the plugin is a declared test dependency
    pass
else:
    pytest_timeout_set_timer = _load_timeout_soft().pytest_timeout_set_timer


@pytest.fixture(autouse=True)
def _brain_process_lease_does_not_leak():
    """Forget any Brain lease a test acquired: the token is process-global.

    A test that acquires one (directly, or by booting a gateway) and keeps it fences every
    later mission on the same xdist worker out as "no longer owns the Brain" — three
    missions tests went red that way on main-integration (2026-12-02). Only touches the
    module when a test already imported it.
    """
    yield
    import sys

    guard = sys.modules.get("navig.brain.guard")
    if guard is not None:
        guard.reset_process_lease()


@pytest.hookimpl(optionalhook=True)
def pytest_handlecrashitem(crashitem, report, sched):
    """Name the test a worker died on the moment it dies (xdist controller side).

    xdist only names it in the final summary, which a run that then hangs or hits its
    step cap never prints: main-integration lost two workers ("node down: Not properly
    terminated") and said nothing about which tests (2026-12-02).
    """
    import sys

    sys.stderr.write(f"\n[xdist] a worker crashed while running {crashitem}\n")
    sys.stderr.flush()


@pytest.fixture(scope="session", autouse=True)
def _shared_console_created_at_suite_width():
    """Create the shared console NOW, while COLUMNS is the pinned 200.

    The env pin above is necessary but not sufficient: Rich reads COLUMNS once, when a
    Console is CREATED, and pins it. `navig.console_helper.console` is lazy, so the console
    was created by whichever test touched it first in each xdist worker — and a test that
    narrowed COLUMNS (to check a narrow terminal) and printed first pinned the whole worker
    narrow. Every later test there wrapped at 80 and failed a correct substring assert:
    three land gates went red on 2026-10-15, each on a different `tests/repo` test, all
    passing solo. Creating it here, once per worker, takes "who touches it first" out of
    the ordering lottery. Reproduce the old leak with the two node ids in this order:
    `test_repo_gates.py::test_a_narrow_terminal_...` then `test_repo_sweep.py::
    test_stale_flags_a_worktree_holding_main`.
    """
    try:
        from navig.console_helper import console

        _ = console.width  # materialise under COLUMNS=200
    except ImportError:  # a suite run without navig installed has no console to pin
        pass
    yield

# ── Vault crypto guard ─────────────────────────────────────────────────────
# Two platform operations hang indefinitely in fresh subprocesses on this
# Windows / Python 3.14 environment:
#   1. argon2-cffi DLL load  (argon2.low_level) — fixed by pre-setting probe flag
#   2. _machine_fingerprint  (platform.node / DNS) — fixed by patching derive_key
#
# Patch CryptoEngine.derive_key at conftest *import* time (before any test
# module is loaded or any fixture runs) so that the vault always uses a fast,
# deterministic test key — no KDF iteration, no platform calls.
try:
    import hashlib as _hashlib

    import navig.vault.crypto as _vc  # noqa: PLC0415

    # Disable argon2 probe (belt-and-suspenders — derive_key is patched anyway)
    _vc._argon2_probed = True
    _vc._argon2_funcs = None

    def _test_derive_key(self, passphrase=None):  # noqa: ANN001
        """Test-only key derivation: SHA-256, no KDF, no platform calls."""
        material = passphrase if passphrase is not None else b"navig-test-machine"
        return _hashlib.sha256(b"navig-test-vault-" + material).digest()

    _vc.CryptoEngine.derive_key = _test_derive_key  # type: ignore[method-assign]
    del _test_derive_key  # prevent it from leaking into fixture namespace

    # Also patch _machine_fingerprint so the new _stable_machine_uuid() helper
    # (subprocess / file / registry calls) never runs during test collection.
    _vc.CryptoEngine._machine_fingerprint = staticmethod(  # type: ignore[method-assign]
        lambda: b"navig-test-machine"
    )
    _vc.CryptoEngine._legacy_fingerprint = staticmethod(  # type: ignore[method-assign]
        lambda: b"navig-test-machine"
    )
except Exception:  # noqa: BLE001
    pass  # best-effort; if crypto module can't be imported, tests will still collect


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """Close the navig.debug logger's file handlers at the end of the test
    session to prevent ResourceWarning: unclosed file at GC finalisation."""
    import logging

    debug_log = logging.getLogger("navig.debug")
    for h in list(debug_log.handlers):
        try:
            h.close()
        except Exception:  # noqa: BLE001
            pass
        debug_log.removeHandler(h)


def _group_collection_args_by_directory(config) -> None:
    """Order the command-line paths so every directory's files are contiguous.

    Measured on pytest 9.1.1 with ``--import-mode=importlib`` (2026-12-14): when a
    file directly under ``tests/`` sits BETWEEN two files of the same package
    directory on the command line — ``tests/llm/a.py tests/test_x.py tests/llm/b.py``
    — the files collected after the interloper lose that directory conftest's
    autouse fixtures. Every one of the 11 autouse fixtures in the 9 directory
    conftests detached this way (auth-store, claim-store, client-link and
    telegram state isolation among them), so those tests could run against real
    state. The gate passes a RANKED file list, which produces exactly that
    sandwich; this is how ``tests/agent/conftest.py``'s reset reached 0 of 269
    items (#2136).

    A stable sort on the path components keeps every directory subtree
    contiguous, so no ancestor-level file can split one. Node ids of one file
    keep their relative order. Run order across files carries no meaning here
    (xdist redistributes it anyway). Guarded by
    ``tests/test_collection_args_grouping.py``.
    """
    args = getattr(config, "args", None)
    if not args or len(args) < 2:
        return
    base = Path(config.invocation_params.dir)

    def _key(arg: str) -> tuple[str, ...]:
        path_part = arg.split("::", 1)[0]
        try:
            resolved = (base / path_part).resolve()
        except (OSError, ValueError):
            return (path_part,)
        return tuple(part.casefold() for part in resolved.parts)

    args[:] = sorted(args, key=_key)


def pytest_configure(config):  # noqa: ARG001
    """Pre-disable the argon2-cffi probe in navig.vault.crypto.

    On Windows / Python 3.14 the argon2-cffi C extension (argon2.low_level)
    blocks indefinitely when the DLL is first loaded, which causes every test
    that triggers key derivation (vault add/unlock) to hang.

    Since navig.vault.crypto now probes argon2 lazily (on the first _kdf
    call), we can pre-set the probe variables here — at pytest startup, before
    any fixture or test runs — so that _kdf always uses the PBKDF2-HMAC-SHA256
    fallback throughout the test session without ever touching the broken DLL.

    This does NOT affect production behaviour; only the test session.
    """
    _group_collection_args_by_directory(config)

    try:
        import navig.vault.crypto as _vc  # noqa: PLC0415

        _vc._argon2_probed = True
        _vc._argon2_funcs = None
    except Exception:  # noqa: BLE001
        pass  # best-effort; if the module can't be imported, skip silently

    # A config load starts daemon threads (a shadow re-read of config.yaml, deferred schema
    # validation) that outlive the test that triggered them and run on into LATER tests —
    # where the shadow re-read's `config_load_failed` incident failed an unrelated test's
    # exact assertion under -n auto. Tests call the loaders directly; nothing needs these.
    try:
        import navig.config as _navig_config  # noqa: PLC0415

        _navig_config.BACKGROUND_THREADS_ENABLED = False
    except Exception:  # noqa: BLE001
        pass

    # Two workers killed by the per-test timeout used to abort the whole run with an xdist
    # INTERNALERROR — see the module. Only the controller schedules; installing it in
    # workers too is harmless and lets the suite assert it is wired.
    from tests.fixtures.xdist_reschedule_guard import install  # noqa: PLC0415

    install()


def pytest_collection_modifyitems(config, items):  # noqa: ARG001
    """Skip ``@pytest.mark.live`` tests unless explicitly opted in.

    Live tests hit a running gateway on ``http://localhost:8789`` and can MUTATE
    it (add/delete cron jobs, trigger heartbeats). They already skip when the
    gateway is unreachable, but on a dev machine with a real daemon running an
    unguarded ``pytest tests/`` would mutate live state. Require
    ``NAVIG_TEST_LIVE=1`` to run them; CI (no daemon) never needs them.
    """
    if os.environ.get("NAVIG_TEST_LIVE") == "1":
        return
    skip_live = pytest.mark.skip(reason="live test — set NAVIG_TEST_LIVE=1 to run")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


# A FULL `gc.collect()` here cost 46% of the suite's wall clock. This helper runs from an
# autouse fixture BEFORE AND AFTER every test — 27,456 tests, so ~55,000 full gen-2 sweeps of
# a heap holding the entire collected suite. Measured on tests/config (219 tests), idle,
# back-to-back: full 61.7s · gen-0 33.0s · no gc at all 31.5s. Gen-0 recovers 28.7s of the
# 30.3s theoretically available, i.e. essentially all of it, while still collecting.
#
# The point of collecting is to run `__del__` on unreferenced Popen handles so
# `subprocess._cleanup()` can reap them and no "unraisable" warning leaks into the next test.
# Such a handle is created DURING the test, so it is young — gen-0/1 is the right window.
# But automatic GC during a long test can promote it, and gen-2 objects are only examined by
# a full sweep, so a purely gen-0 policy could let one linger and surface the warning later
# against an unrelated test. Hence: cheap sweep every drain, full sweep every _FULL_GC_EVERY
# drains, which bounds the lingering while amortising the 13ms+ cost to well under 1ms.
_FULL_GC_EVERY = 50
_drain_count = 0


def _drain_orphan_subprocesses() -> None:
    """Best-effort cleanup of orphan child processes/subprocess handles."""
    try:
        subprocess._cleanup()
    except Exception:  # noqa: BLE001
        pass

    try:
        loop = asyncio.get_event_loop_policy().get_event_loop()
    except Exception:  # noqa: BLE001
        loop = None

    if loop is not None:
        subprocesses = getattr(loop, "_subprocesses", None)
        if isinstance(subprocesses, dict):
            for transport in list(subprocesses.values()):
                try:
                    transport.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                subprocesses.clear()
            except Exception:  # noqa: BLE001
                pass

    global _drain_count
    _drain_count += 1
    gc.collect(2 if _drain_count % _FULL_GC_EVERY == 0 else 1)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):  # noqa: ARG001
    """Run cleanup before pytest's unraisable-collection setup hooks."""
    _drain_orphan_subprocesses()

    try:
        active = list(getattr(subprocess, "_active", []))
    except Exception:  # noqa: BLE001
        active = []

    for proc in active:
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=1)
        except Exception:  # noqa: BLE001
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=1)
            except Exception:  # noqa: BLE001
                pass

    try:
        import psutil

        parent = psutil.Process()
        for child in parent.children(recursive=True):
            try:
                if child.is_running():
                    child.terminate()
            except Exception:  # noqa: BLE001
                pass

        _, alive = psutil.wait_procs(parent.children(recursive=True), timeout=1)
        for child in alive:
            try:
                if child.is_running():
                    child.kill()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture(autouse=True)
def _cleanup_orphan_subprocesses():
    """Drain subprocess leftovers before and after each test.

    Running pre-test cleanup avoids strict unraisable warnings leaking into the
    next test's call phase when previous tests leave dangling subprocess objects.
    """
    _drain_orphan_subprocesses()
    yield
    _drain_orphan_subprocesses()


@pytest.fixture(autouse=True)
def _cleanup_orphan_asyncio_tasks():
    """Best-effort cleanup for leaked asyncio tasks/transports between tests."""
    yield

    try:
        loop = asyncio.get_event_loop_policy().get_event_loop()
    except Exception:  # noqa: BLE001
        return

    # Explicitly close loop-tracked subprocess transports (Windows proactor).
    subprocesses = getattr(loop, "_subprocesses", None)
    if isinstance(subprocesses, dict):
        for transport in list(subprocesses.values()):
            try:
                transport.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            subprocesses.clear()
        except Exception:  # noqa: BLE001
            pass

    # Cancel pending tasks when possible. In running loops (pytest-asyncio),
    # cancellation is still useful even if we cannot synchronously await here.
    try:
        pending = [task for task in asyncio.all_tasks(loop=loop) if not task.done()]
    except Exception:  # noqa: BLE001
        pending = []

    for task in pending:
        try:
            task.cancel()
        except Exception:  # noqa: BLE001
            pass

    if pending and not loop.is_running():
        try:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(autouse=True)
def _clear_dispatch_credential_cache():
    """Never leak a resolved dispatch credential from one test into another.

    navig.providers.inference keeps a short-TTL cache of successful credential
    resolutions (the parallel fan-out hardening). Tests that resolve through
    patched seams would otherwise poison later tests within the TTL window.
    Guarded by sys.modules so this never force-imports the providers package.
    """
    import sys as _sys

    def _clear() -> None:
        inf = _sys.modules.get("navig.providers.inference")
        if inf is not None:
            try:
                inf.invalidate_credential_cache()
            except Exception:  # noqa: BLE001 — cache hygiene must never fail a test
                pass

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _reset_approval_gate_globals():
    """Never leak approval state from one test into another.

    `navig.tools.approval` keeps BOTH the ApprovalGate singleton and the active
    policy in module globals, and `bind_approval_manager` writes a backend into
    that singleton. The gateway binds one during `_init_autonomous_modules`, so a
    test that exercises that path installs its backend for every later test in the
    same xdist worker — and a `dangerous` tool never fast-paths, it always asks the
    gate.

    Reproduced exactly (2026-08-06): `test_autonomous_init_and_comms` installs a
    FAKE ApprovalManager, and the next test to gate a dangerous tool called
    `request_approval` on that fake — a method it does not define — so the backend
    raised, failed closed, and `test_agent_component_restart_and_retry` failed with
    `not approved by the approval gate (denied)`. It passed alone (6) and across all
    of tests/mcp (408); only the full suite saw it. Ordering-dependent, so it moved
    between runs and never looked like a real defect.

    `reset_approval_gate()` alone is NOT enough — it clears the instance and leaves
    `_policy` untouched, so a leaked policy survives it. Both are reset here.

    Guarded by sys.modules so this never force-imports the approval package, and
    silent on failure: gate hygiene must never be the thing that fails a test.
    """
    import sys as _sys

    def _reset() -> None:
        appr = _sys.modules.get("navig.tools.approval")
        if appr is None:
            return
        try:
            appr.reset_approval_gate()
            appr.set_approval_policy(appr.ApprovalPolicy.CONFIRM_DESTRUCTIVE)
        except Exception:  # noqa: BLE001 — gate hygiene must never fail a test
            pass

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _reset_speculative_executor_global():
    """Never leak the speculative executor (and the dispatch_fn it holds) between tests.

    `navig.agent.speculative` keeps ONE process-wide `SpeculativeExecutor`, created on the
    first tool dispatch with whatever `_AGENT_REGISTRY.dispatch` was live at that moment —
    a test's fake included. Every later test in the worker then dispatches tools to that
    dead fake: measured 2026-12-13, `test_agent_parallel_tool_dispatch.py` got `"ok"` back
    for every call (`test_agent_modules.py`'s `_FakeRegistry`) and failed with
    `assert 'read_file' in []`, blocking lands since 2026-10-26.

    This reset used to live in `tests/agent/conftest.py`, and that was the bug: in the
    gate's targeted selection (an explicit, mixed-directory file list under
    `--import-mode=importlib`) that directory conftest's autouse fixture attached to 0 of
    269 `tests/agent` items, while the full suite attached it everywhere. The minimal
    trigger was collecting `tests/agent/tools/test_repo_search_tools.py` together with
    `tests/test_registry_repo.py`. This root conftest is registered in every collection,
    so the reset lives here; `tests/agent/test_speculative_executor_isolation.py` pins it.

    Guarded by sys.modules so it never force-imports the agent package, and silent on
    failure like its siblings: isolation hygiene must never be what fails a test.
    """
    import sys as _sys

    def _reset() -> None:
        spec = _sys.modules.get("navig.agent.speculative")
        if spec is None:
            return
        try:
            spec.reset_speculative_executor()
        except Exception:  # noqa: BLE001 — isolation hygiene must never fail a test
            pass

    _reset()
    yield
    _reset()


def _real_config_dirs() -> frozenset[Path]:
    """The operator's REAL config dir(s), captured when conftest is imported — before
    any session or test fixture repoints ``NAVIG_CONFIG_DIR`` or ``HOME``."""
    dirs = {Path(os.path.expanduser("~")) / ".navig"}
    if os.environ.get("NAVIG_CONFIG_DIR"):
        dirs.add(Path(os.environ["NAVIG_CONFIG_DIR"]))
    out = set()
    for d in dirs:
        try:
            out.add(d.resolve())
        except OSError:
            out.add(d)
    return frozenset(out)


_REAL_CONFIG_DIRS = _real_config_dirs()


def _is_real_config_dir(path: Path) -> bool:
    try:
        return path.resolve() in _REAL_CONFIG_DIRS
    except OSError:
        return path in _REAL_CONFIG_DIRS


@pytest.fixture(autouse=True)
def _reset_model_fallback_state(request):
    """Never leak model-fallback state (or a real notification) between tests.

    The runtime fallback records what it observes — which models answered, which
    primary is degraded — in ``<config_dir>/perf/`` (``model_health.json``,
    ``model_fallback_state.json``, ``model_fallbacks.jsonl``), and the session
    shares ONE isolated config dir. Measured on first wiring: a rotation test's
    fast-model drop recorded ``ollama:qwen2.5:3b`` as live, and the next test's
    exact-chain assertion then saw that model appended as a healthy stand-in.

    Also installs a no-op notification sink so a test that exercises a fallback
    never schedules a real ``navig.notify`` dispatch; a test asserting on the
    notification sets its own sink. The module is tiny (stdlib only), so the
    import is cheap; the file removals are three unlinks.
    """
    import contextlib as _ctx

    def _reset() -> None:
        try:
            from navig.llm import model_fallback as _mf
            from navig.llm import model_health as _mh
            from navig.platform.paths import config_dir as _cfg

            cfg = _cfg()
            if _is_real_config_dir(cfg):
                # ⛔ This resolved to the OPERATOR'S config dir — some test (or
                # fixture) cleared NAVIG_CONFIG_DIR. Deleting here wiped the live
                # daemon's model verdicts and fallback state on every such test
                # (seen 2026-10-10: model_health.json vanished between beats,
                # erasing the 401 verdict that reroutes chats). Refuse, and name it.
                import warnings as _w

                _w.warn(
                    f"{request.node.nodeid}: config_dir() resolved to the real "
                    f"{cfg} — model-fallback reset skipped; isolate NAVIG_CONFIG_DIR",
                    stacklevel=1,
                )
            else:
                perf = cfg / "perf"
                for name in (_mh.FILE_NAME, _mf.STATE_FILE, f"{_mf.LEDGER_LOG}.jsonl"):
                    with _ctx.suppress(OSError):
                        (perf / name).unlink()
            _mh.reset_for_tests()
            _mf.reset_for_tests()
            _mf._sink = lambda *_a, **_k: None
        except Exception:  # noqa: BLE001 — hygiene must never fail a test
            pass

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _track_sqlite_connections(monkeypatch: pytest.MonkeyPatch):
    """Track sqlite connections created during a test and close them on teardown."""
    original_connect = sqlite3.connect
    opened: list[sqlite3.Connection] = []

    def _tracked_connect(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", _tracked_connect)
    yield

    for conn in opened:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture
def temp_dir():
    """A temporary directory that is OUTSIDE the git checkout.

    Prefer pytest's built-in ``tmp_path`` for ordinary scratch files. Reach for this one
    whenever the test must stand **outside any git repository**.

    Why the distinction is not academic: ``core/conftest.py`` points ``PYTEST_DEBUG_TEMPROOT``
    at ``core/.dev/tmp``, and pytest allocates ``pytest-of-<user>/pytest-<n>/`` beneath it — so
    every ``tmp_path`` lives *inside* ``core/`` and has a ``.git`` **ancestor**. Anything that
    walks upward looking for a repo (git-root discovery, the agent-lock hook classifier, "am I
    in a worktree" checks) therefore finds one, and a test written with ``tmp_path`` silently
    exercises the opposite of what it meant to. That has already broken two tests. This fixture
    uses the system temp dir, which has no ``.git`` ancestor — see
    ``test_tmp_path_is_inside_the_repo_but_temp_dir_is_not``.

    Do **not** "restore" a ``--basetemp`` to pytest.ini on the strength of this note: an earlier
    version of it claimed pytest.ini pinned ``--basetemp=.dev/tmp/pytest``, which it never does
    on purpose. ``--basetemp`` WIPES the directory it points at, so a fixed one made concurrent
    agent sessions in this checkout delete each other's temp dirs and fail at session start —
    see the comment at the top of ``pytest.ini`` and ``tests/core/test_tmp_dir_concurrency.py``.

    The system temp dir is not trusted blindly: ``TMPDIR``/``TEMP``/``TMP`` can point inside
    a checkout (the elevated-land workaround does exactly that), so the parent is verified to
    have no ``.git`` ancestor, falling back to the platform defaults, and the test is skipped
    when no such parent exists rather than silently handed a directory inside a repo.
    """
    parent = _non_repo_temp_parent()
    if parent is None:
        pytest.skip("no writable temp parent outside a git checkout on this machine")
    with tempfile.TemporaryDirectory(dir=parent) as tmpdir:
        yield Path(tmpdir)


def _has_git_ancestor(start: Path) -> bool:
    cur = start.resolve()
    while True:
        if (cur / ".git").exists():
            return True
        if cur.parent == cur:
            return False
        cur = cur.parent


def _non_repo_temp_parent() -> Path | None:
    """The first existing temp parent with no ``.git`` ancestor, else None."""
    candidates = [Path(tempfile.gettempdir())]
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Temp")
    else:
        candidates += [Path("/tmp"), Path("/var/tmp")]
    for cand in candidates:
        if cand.is_dir() and not _has_git_ancestor(cand):
            return cand
    return None


@pytest.fixture
def mock_config():
    """Mock NAVIG configuration."""
    return {
        "current_host": "test-server",
        "hosts": {
            "test-server": {
                "host": "test.example.com",
                "user": "testuser",
                "port": 22,
                "key_file": None,
                "password": None,
            }
        },
        "settings": {
            "auto_confirm": False,
            "color_output": True,
            "verbose": False,
        },
    }


@pytest.fixture
def mock_config_file(temp_dir, mock_config):
    """Create a temporary config file with mock data."""
    config_file = temp_dir / "config.yaml"
    with open(config_file, "w") as f:
        yaml.dump(mock_config, f)
    return config_file


@pytest.fixture
def mock_console():
    """Mock Rich console for output testing."""
    console = Mock()
    console.print = Mock()
    console.log = Mock()
    return console


@pytest.fixture
def mock_ssh_client():
    """Mock paramiko SSH client."""
    client = MagicMock()
    client.connect = Mock()
    client.exec_command = Mock(return_value=(Mock(), Mock(), Mock()))
    client.close = Mock()
    return client


@pytest.fixture
def sample_host_config() -> Dict[str, Any]:
    """Sample host configuration."""
    return {
        "host": "10.0.0.10",
        "user": "admin",
        "port": 22,
        "key_file": "/path/to/key.pem",
        "password": None,
        "tunnel_port": 3307,
    }


@pytest.fixture
def sample_app_config() -> Dict[str, Any]:
    """Sample application configuration."""
    return {
        "name": "test-app",
        "host": "test-server",
        "domain": "test-app.example.com",
        "path": "/var/www/test-app",
        "type": "php",
        "database": "test_app_db",
        "db_user": "test_app_user",
    }


@pytest.fixture
def mock_subprocess_run(monkeypatch):
    """Mock subprocess.run for command execution tests."""
    mock_result = Mock()
    mock_result.returncode = 0
    mock_result.stdout = "Command executed successfully"
    mock_result.stderr = ""

    mock_run = Mock(return_value=mock_result)
    monkeypatch.setattr("subprocess.run", mock_run)

    return mock_run


@pytest.fixture
def mock_paramiko_client(monkeypatch):
    """Mock paramiko SSHClient for remote operation tests."""
    mock_client = MagicMock()

    # Mock exec_command to return stdin, stdout, stderr
    mock_stdout = Mock()
    mock_stdout.read = Mock(return_value=b"Command output")
    mock_stdout.channel.recv_exit_status = Mock(return_value=0)

    mock_stderr = Mock()
    mock_stderr.read = Mock(return_value=b"")

    mock_stdin = Mock()

    mock_client.exec_command = Mock(return_value=(mock_stdin, mock_stdout, mock_stderr))
    mock_client.connect = Mock()
    mock_client.close = Mock()

    def mock_ssh_client_factory():
        return mock_client

    monkeypatch.setattr("paramiko.SSHClient", mock_ssh_client_factory)

    return mock_client


@pytest.fixture
def mock_env_vars(monkeypatch):
    """Mock environment variables for testing."""
    test_env = {
        "NAVIG_CONFIG_DIR": "/tmp/navig-test",
        "NAVIG_AUTO_CONFIRM": "false",
        "OPENROUTER_API_KEY": "test-api-key",
    }
    for key, value in test_env.items():
        monkeypatch.setenv(key, value)
    return test_env


@pytest.fixture
def sample_template_yaml() -> str:
    """Sample template.yaml content for scaffold tests."""
    return """meta:
  name: Test Template
  description: A test template
  version: 1.0.0
  author: Test Author

files:
  - path: config/app.conf
    type: file
    mode: "0644"
    content: |
      # Application config
      APP_NAME={{ app_name }}
      APP_ENV={{ app_env }}

  - path: scripts
    type: directory
    mode: "0755"

  - path: scripts/setup.sh
    type: file
    mode: "0755"
    content: |
      #!/bin/bash
      echo "Setting up {{ app_name }}"
"""


@pytest.fixture
def capture_output(monkeypatch):
    """Capture printed output for assertion."""
    output = []

    def mock_print(*args, **kwargs):
        output.append(" ".join(str(arg) for arg in args))

    monkeypatch.setattr("builtins.print", mock_print)

    return output


@pytest.fixture
def log_messages():
    """Capture log records emitted by the navig logger tree.

    Because ``navig.core.logging`` configures the root ``navig`` logger with
    ``propagate = False`` and stores ``sys.stderr`` at handler-creation time,
    neither ``caplog``, ``capsys``, nor ``capfd`` see these messages.  This
    fixture attaches a temporary ``ListHandler`` directly to ``logging.getLogger
    ("navig")`` so tests can assert on log text without relying on fd-level or
    sys.stderr-level capture.
    """
    import logging

    records: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = _ListHandler(level=logging.DEBUG)
    # Attach to both "navig" and "navig.daemon": the supervisor sets
    # navig.daemon.propagate = False via _make_logger(), so if any test
    # creates a NavigDaemon instance before this fixture runs the message
    # from navig.daemon.telegram_worker would never reach the "navig"
    # handler.  Attaching directly to "navig.daemon" covers that path.
    navig_logger = logging.getLogger("navig")
    daemon_logger = logging.getLogger("navig.daemon")
    # Ensure a permissive level so INFO records are not silently dropped when
    # _configure_root_logger() has not yet been called (e.g., when these tests
    # run in isolation the effective level would otherwise fall back to the
    # root logger's WARNING default).
    original_level = navig_logger.level
    if navig_logger.level == logging.NOTSET:
        navig_logger.setLevel(logging.DEBUG)
    navig_logger.addHandler(handler)
    daemon_logger.addHandler(handler)
    try:
        yield records
    finally:
        navig_logger.removeHandler(handler)
        daemon_logger.removeHandler(handler)
        navig_logger.setLevel(original_level)


# Keep navig_log_capture as an alias so existing tests using either name work.
navig_log_capture = log_messages


# ---------------------------------------------------------------------------
# Test isolation: prevent ConfigManager singleton and platform path cache from
# leaking real project config (~/.navig or .navig/) into unit tests.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True, scope="session")
def _isolate_navig_config_dir(tmp_path_factory):
    """Isolate the independent state roots for the whole session.

    Each is resolved by its own code path; only the data dir is derived from another
    (``config_dir()/"data"``) when its own env var is unset:

    * ``NAVIG_CONFIG_DIR`` -> ``global_config_dir``
    * ``NAVIG_DATA_DIR``   -> ``paths.data_dir()`` (its own env var, else ``config_dir()/data``)
    * ``NAVIG_CACHE_DIR``  -> ``paths.cache_dir()`` (its own env var, else the OS cache)
    * ``NAVIG_LOG_DIR``    -> ``paths.log_dir()`` (its own env var, else the OS log dir)
    * app-root detection   -> ``base_dir`` (hosts / apps / cache), from the **CWD**

    ⚠ This docstring used to claim the first bullet stopped ``find_app_root()`` from
    finding the real project ``.navig/``. It does not, and never did: that walk starts
    at the cwd and no env var reaches it. The claim is why the gap survived long enough
    to cause e1422a253 — reviewers read the docstring instead of the resolution path.
    Verified by construction, not by reading: with NAVIG_CONFIG_DIR pointed at a temp
    dir, ``ConfigManager().hosts_dir`` still resolved to ``<repo>/core/.navig/hosts``.

    The rule this encodes: **"config is isolated" does not imply "state is isolated"** —
    check each path's OWN resolution before trusting a fixture that appears to cover it.
    """
    import shutil
    import sys

    # -- Pre-cleanup: close any Storage Engine connections from previous runs --
    # On Windows, WAL mode keeps SQLite files locked; must close before rmtree.
    try:
        from navig.storage import get_engine

        get_engine().close_all()
    except Exception:  # noqa: BLE001 — best-effort cleanup
        pass

    # -- Pre-cleanup: handle stale temp directories from previous crashed runs --
    # On Windows, SQLite files may remain locked; retry with ignore handler.
    def _onerror_ignore(func, path, exc_info):
        """Best-effort cleanup: try chmod then ignore remaining errors."""
        import stat

        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except Exception:  # noqa: BLE001
            pass  # let pytest create a new numbered dir suffix

    # Get basetemp carefully - on Windows, pre-existing locked files may cause
    # cleanup failures. Using ignore_errors=True and wrapping in try/except.
    try:
        base_tmp = tmp_path_factory.getbasetemp()
    except Exception:  # noqa: BLE001
        # If getbasetemp() fails due to locked/stale files, use a fresh directory.
        # On Windows this can surface as PermissionError or FileNotFoundError
        # while pytest attempts to clean old basetemp contents.
        base_tmp = Path(tempfile.mkdtemp(prefix="navig_pytest_"))

    # Clean up any leftover navig_cfg_isolated* directories
    try:
        for child in base_tmp.iterdir():
            if child.name.startswith("navig_cfg_isolated"):
                shutil.rmtree(
                    child,
                    onexc=_onerror_ignore if sys.version_info >= (3, 12) else None,
                    ignore_errors=True,
                )
    except PermissionError:
        pass  # Best-effort cleanup — proceed anyway

    # Use a temp dir OUTSIDE pytest basetemp for NAVIG_CONFIG_DIR.
    # This avoids pytest's own basetemp recycling from racing with live SQLite
    # handles (vault.db) on Windows between test modules.
    isolated = Path(tempfile.mkdtemp(prefix="navig_cfg_isolated_"))
    old_value = os.environ.get("NAVIG_CONFIG_DIR")
    os.environ["NAVIG_CONFIG_DIR"] = str(isolated)

    # `paths.data_dir()` reads NAVIG_DATA_DIR first and otherwise falls back to
    # `config_dir()/"data"`, so isolating NAVIG_CONFIG_DIR above already moves the data dir.
    # Setting NAVIG_DATA_DIR explicitly guards the cases that bypass that derivation: a
    # NAVIG_DATA_DIR leaked in from the operator's environment (it wins over config_dir),
    # and the system-service branch, which resolves to /var/lib/navig instead.
    #
    # Nothing depends on that today — verified by redirecting HOME and running
    # tests/store + tests/memory: 804 passed and ZERO files appeared under the fake home.
    # This is defence in depth, because the identical shape has already bitten: the
    # `temp_home` fixture in test_webserver_autodetect patched HOME and isolated nothing,
    # since hosts_dir comes from app-root detection, so three differently-patched homes all
    # resolved to one shared real directory and the tests raced under -n auto (e1422a253).
    # A fixture that appears to isolate is worse than one that obviously does not.
    #
    # Placed inside `isolated` so it mirrors the production layout (~/.navig + ~/.navig/data)
    # and is discarded with it. Tests that set NAVIG_DATA_DIR themselves still win — this is
    # a floor, not an override.
    old_data = os.environ.get("NAVIG_DATA_DIR")
    isolated_data = isolated / "data"
    isolated_data.mkdir(parents=True, exist_ok=True)
    os.environ["NAVIG_DATA_DIR"] = str(isolated_data)

    # The FOURTH root: `paths.cache_dir()` reads NAVIG_CACHE_DIR and otherwise the OS
    # cache (%LOCALAPPDATA%\navig\cache on Windows) — derived from neither of the two
    # above. Measured, not assumed: a run of tests/telegram/test_deletion_policy.py
    # wrote four deletion-digest claim files into the operator's REAL cache, and a stray
    # claim there can block a real digest card for its TTL. The same rule the data dir
    # taught: "config is isolated" says nothing about the cache. A floor, not an
    # override — a test that sets NAVIG_CACHE_DIR itself still wins.
    old_cache = os.environ.get("NAVIG_CACHE_DIR")
    isolated_cache = isolated / "cache"
    isolated_cache.mkdir(parents=True, exist_ok=True)
    os.environ["NAVIG_CACHE_DIR"] = str(isolated_cache)

    # The FIFTH root: `paths.log_dir()` reads NAVIG_LOG_DIR and otherwise the OS log
    # location (%LOCALAPPDATA%\navig\logs on Windows) — derived from none of the four
    # above. Same rule, same reason, and this one was MEASURED to bite: every
    # GoalPlanner / RemediationEngine / DebugLogger built in a test wrote structured
    # OPERATION blocks into the operator's REAL debug.log, shared by all xdist workers
    # (separate processes appending one file). That is a RotatingFileHandler rollover
    # race on Windows (os.rename of a file another worker holds open -> WinError 32)
    # and pollution of the real audit log — the flakiness the locked-store tests kept
    # showing. `isolated` is a per-process tempdir, so logs/ under it is automatically
    # per-worker. A floor, not an override — a test that sets NAVIG_LOG_DIR itself wins.
    old_log = os.environ.get("NAVIG_LOG_DIR")
    isolated_log = isolated / "logs"
    isolated_log.mkdir(parents=True, exist_ok=True)
    os.environ["NAVIG_LOG_DIR"] = str(isolated_log)

    # The SIXTH root, found the hard way on 2026-10-24: the Brain link.
    # `navig.mcp.capability` resolves memory and recall against
    # ~/.navig-os/brain-link.json — a home path that none of the roots above reaches,
    # so isolating config+data+cache+logs left it reading the OPERATOR'S real link.
    # Measured: on this workstation `tests/recall/test_recall_surfaces` resolved the
    # live Outpost link, every MCP recall call became a network POST, and five tests
    # failed closed for a reason unrelated to their own code. A test that wants a link
    # writes one (or sets NAVIG_BRAIN_LINK_FILE); the floor every other test gets is
    # "this machine is not linked", which is also the state a fresh install is in.
    old_link = os.environ.get("NAVIG_BRAIN_LINK_FILE")
    os.environ["NAVIG_BRAIN_LINK_FILE"] = str(isolated / "brain-link.json")

    # The THIRD leg, and the one no env var can reach: app-root detection.
    #
    # `base_dir` — the parent of hosts_dir / apps_dir / cache_dir — is NOT
    # global_config_dir when the cwd sits inside a navig project. `ConfigManager`
    # asks `paths.find_app_root()`, which walks up from the CWD looking for a
    # `.navig/` directory, and prefers what it finds. pytest runs with the cwd
    # inside THIS checkout, and `core/.navig/` exists — so a bare `ConfigManager()`
    # in a test resolved its state into the SOURCE TREE, shared by every xdist
    # worker. Measured directly, with NAVIG_CONFIG_DIR already pointed at a temp dir:
    #
    #     global_config_dir -> <temp>                     (isolated)
    #     hosts_dir         -> <repo>/core/.navig/hosts   (NOT isolated)
    #
    # That is what e1422a253 hit (12 tests racing for one `test-host` file, failing
    # on a different pair of assertions each run) and it is a class, not an
    # instance. Neither NAVIG_CONFIG_DIR nor NAVIG_DATA_DIR governs it: this
    # fixture's own docstring used to claim otherwise, which is precisely why the
    # gap survived — a fixture that appears to isolate is worse than one that
    # obviously does not.
    #
    # Only detection of the SOURCE CHECKOUT is suppressed. A test that deliberately
    # chdirs into a temp project still gets the real behaviour, because that is real
    # product behaviour worth testing (test_insights_reads_the_ledger_that_is_written
    # and the ops recorder tests depend on it). Writing into the checkout is never
    # what a test wants, so refusing only that is the narrow, correct cut.
    import navig.platform.paths as _paths_mod

    _repo_checkout = Path(__file__).resolve().parents[2]
    _real_find_app_root = _paths_mod.find_app_root

    def _find_app_root_outside_checkout(*args, **kwargs):
        root = _real_find_app_root(*args, **kwargs)
        if root is None:
            return None
        try:
            rel = Path(root).resolve().relative_to(_repo_checkout)
        except ValueError:
            return root  # a real project elsewhere — leave it alone
        # ⚠ `.dev/` is INSIDE the checkout but is gitignored scratch, and this repo
        # redirects pytest's basetemp there — so `tmp_path` is `<checkout>/core/.dev/tmp/...`.
        # Treating "inside the checkout" as "suppress" therefore broke every test that
        # chdirs into a tmp project. Caught by the narrowness test that ships with this,
        # on its first run. Compare `rel.parts`, never a substring of the absolute path
        # (an absolute-path match on "/.dev/" misfires inside a `.dev/worktrees/` checkout,
        # where EVERY path contains it).
        if ".dev" in rel.parts:
            return root
        return None  # the source tree itself — fall back to the isolated global dir

    # ⚠ Deliberately NOT functools.wraps'd. `test_cross_brain_isolation` enumerates
    # `paths.py` with `inspect.getmembers` and filters on `fn.__module__`, so this wrapper
    # is skipped there precisely because it does not claim to be a paths.py function.
    # Copying the original's metadata would make it look native again and put it back into
    # a classification it does not belong in (it is excluded there explicitly too, so this
    # is belt-and-braces — but do not "tidy" it by adding wraps).
    _paths_mod.find_app_root = _find_app_root_outside_checkout

    yield isolated

    _paths_mod.find_app_root = _real_find_app_root

    # -- Cleanup: close Storage Engine connections (Windows file lock fix) --
    try:
        from navig.storage import get_engine

        get_engine().close_all()
    except Exception:  # noqa: BLE001 — best-effort cleanup
        pass

    # -- Cleanup: close any open vault SQLite connections (Windows file lock fix) --
    try:
        import navig.vault.core as _vault_core_mod

        # Current singleton (post V1/V2 consolidation)
        vault_singleton = getattr(_vault_core_mod, "_vault", None)
        if vault_singleton is not None and hasattr(vault_singleton, "_store"):
            store = vault_singleton._store
            if store is not None:
                store.close()
        _vault_core_mod._vault = None

        # Legacy compatibility singleton (if present in older paths)
        vault_v2 = getattr(_vault_core_mod, "_vault_v2", None)
        if vault_v2 is not None and hasattr(vault_v2, "_store"):
            store = vault_v2._store
            if store is not None:
                store.close()
        if hasattr(_vault_core_mod, "_vault_v2"):
            _vault_core_mod._vault_v2 = None
    except Exception:  # noqa: BLE001 — best-effort cleanup
        pass

    # Also close any Storage singleton
    try:
        from navig.vault.storage import Storage

        if hasattr(Storage, "_instance") and Storage._instance is not None:
            Storage._instance._conn.close()
            Storage._instance = None
    except Exception:  # noqa: BLE001
        pass

    # Restore previous values (or remove them if they weren't set before the session).
    if old_value is None:
        os.environ.pop("NAVIG_CONFIG_DIR", None)
    else:
        os.environ["NAVIG_CONFIG_DIR"] = old_value
    if old_data is None:
        os.environ.pop("NAVIG_DATA_DIR", None)
    else:
        os.environ["NAVIG_DATA_DIR"] = old_data
    if old_cache is None:
        os.environ.pop("NAVIG_CACHE_DIR", None)
    else:
        os.environ["NAVIG_CACHE_DIR"] = old_cache
    if old_log is None:
        os.environ.pop("NAVIG_LOG_DIR", None)
    else:
        os.environ["NAVIG_LOG_DIR"] = old_log
    if old_link is None:
        os.environ.pop("NAVIG_BRAIN_LINK_FILE", None)
    else:
        os.environ["NAVIG_BRAIN_LINK_FILE"] = old_link


@pytest.fixture(autouse=True)
def _no_env_leaks(_isolate_navig_config_dir):
    """A test must leave ``os.environ`` as it found it.

    A leaked variable is a cross-file failure: it reads as a flake in some OTHER test,
    usually in another directory, and only when xdist happens to put the two in one worker.
    This repo has paid for that three times -- three teardowns that popped
    ``NAVIG_CONFIG_DIR`` (#1125), a ``config_dir`` patch that poisoned every module imported
    inside it (#1143), and eight tests that leaked ``NAVIG_HOME`` / ``NAVIG_DEBUG`` and
    friends (#1156). The worst of them redirected ``navig/memory/paths.py``, which honours
    ``NAVIG_HOME`` as its FIRST precedence rule, at a ``tmp_path`` pytest had already deleted.

    Ordering is load-bearing twice over:

    * it depends on ``_isolate_navig_config_dir`` so the snapshot is taken AFTER the session
      fixture has set ``NAVIG_CONFIG_DIR`` / ``NAVIG_DATA_DIR`` -- otherwise the first test in
      every worker would report the session's own setup as a leak;
    * autouse fixtures are set up before the test's own, so this one finalises LAST, after
      ``monkeypatch`` has undone its changes. A correctly scoped ``monkeypatch.setenv`` /
      ``delenv`` is therefore invisible here, and only a genuine leak is reported.

    ⚠ ``monkeypatch.delenv`` does NOT clean up a variable that was ABSENT: it records nothing
    to restore, so a later direct write survives. Use ``monkeypatch.setenv(name, "")`` (which
    records "was absent", and whose undo deletes) -- and, where the code under test needs the
    variable absent, ``setenv`` followed by ``delenv``.
    """
    # pytest maintains PYTEST_CURRENT_TEST itself, updating it per phase -- it changes on
    # EVERY test and is not the test's doing. Ignoring it is required, not a concession:
    # without this the guard flags all 29,000 tests and is worthless.
    _pytest_owned = {"PYTEST_CURRENT_TEST"}

    # Set ONCE by `navig.cli` on Windows (`os.environ.setdefault`) so stdio is UTF-8 and
    # `ch.success("✓")` does not crash a cp1252 console. That is the product configuring its
    # own process, not a test leaking: `setdefault` makes it idempotent, and the first test to
    # import the CLI triggers it. Only their APPEARANCE is tolerated -- a test that CHANGES or
    # REMOVES one is still reported, because that genuinely alters later tests' subprocess
    # encoding.
    #
    # This was found by the gate, not by a local run: the ambient shell here already had both
    # set, so there was no delta to see. Validate this guard with `env -u PYTHONIOENCODING -u
    # PYTHONUTF8`, or it silently proves nothing.
    #
    # Only the exact pairs the CLI writes, and only on Windows (`_force_utf8_stdio` returns
    # early elsewhere): a POSIX test adding either, or any other value, is a real leak.
    _product_owned = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"} if os.name == "nt" else {}

    def _snapshot() -> dict[str, str]:
        return {k: v for k, v in os.environ.items() if k not in _pytest_owned}

    before = _snapshot()
    yield
    after = _snapshot()

    added = sorted(k for k in after.keys() - before.keys() if _product_owned.get(k) != after[k])
    removed = sorted(before.keys() - after.keys())
    changed = sorted(k for k in before.keys() & after.keys() if before[k] != after[k])
    if not (added or removed or changed):
        return

    # Repair before failing: one leaking test must not cascade into every test after it.
    for key in added:
        os.environ.pop(key, None)
    for key in removed:
        os.environ[key] = before[key]
    for key in changed:
        os.environ[key] = before[key]

    detail = []
    if added:
        detail.append("added: " + ", ".join(added))
    if removed:
        detail.append("removed: " + ", ".join(removed))
    if changed:
        detail.append("changed: " + ", ".join(changed))
    raise AssertionError(
        "this test left os.environ modified, which leaks into every later test in this "
        "xdist worker (" + " | ".join(detail) + "). Use monkeypatch.setenv/delenv; note that "
        "delenv on a variable that was ABSENT restores nothing, so a later direct write -- "
        "including one made by the code under test -- survives teardown."
    )


# Resolved at import: once the cwd is a deleted directory, resolving a path can itself fail.
_SUITE_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _no_cwd_leaks(_isolate_navig_config_dir):
    """A test must leave the process cwd where it found it.

    The cwd is process-global exactly like ``os.environ``, and a leaked one fails the same
    way: as a flake in some OTHER test, in another directory, only when xdist puts the two
    in one worker. ``tests/ops/test_monitoring_unicode.py`` loaded a module by a RELATIVE
    path and went 10-red in the full suite after an earlier test had ``chdir``'d into an
    isolated temp config dir and not come back -- green in isolation, every time. The victim
    was anchored to ``__file__`` (#1427); this names the culprit instead.

    Same discipline as ``_no_env_leaks``: snapshot, yield, REPAIR before failing so one
    leak cannot cascade, then fail the leaking test by name. ``monkeypatch.chdir`` restores
    on teardown and is invisible here; a bare ``os.chdir`` with no restore is what this
    catches. A test that ``chdir``'d into a directory it then DELETED is the worst case --
    ``os.getcwd()`` raises for every later test -- and is reported as a leak too.
    """
    try:
        before = os.getcwd()
    except OSError:
        # The cwd is already gone when this test starts: a previous test's leak that the
        # guard has just repaired would not leave it so; report it rather than mask it.
        # There is no original to restore, so move to a directory that exists (this
        # suite's root) before failing, or every later test inherits the broken worker.
        os.chdir(_SUITE_ROOT)
        raise AssertionError(
            "the process cwd was already a deleted directory when this test started -- an "
            "earlier test (or fixture) chdir'd into a directory and removed it. The guard "
            "moved the worker to the suite root; the culprit is usually the test that ran "
            "just before this one in the same xdist worker."
        ) from None
    yield
    try:
        after = os.getcwd()
    except OSError:
        after = "<deleted directory>"
    if after == before:
        return
    # Repair before failing: one leaking test must not cascade into every test after it.
    os.chdir(before)
    raise AssertionError(
        f"this test changed the process cwd and did not restore it ({before!r} -> {after!r}), "
        "which leaks into every later test in this xdist worker -- any relative path they "
        "resolve now points somewhere else. Use monkeypatch.chdir(...), which restores on "
        "teardown, instead of a bare os.chdir."
    )


@pytest.fixture(autouse=True)
def _reset_navig_singletons():
    """Reset module-level singletons before and after every test.

    - ConfigManager singleton: prevents a real ConfigManager created by test A
      from being returned by ``get_config_manager()`` in test B.
    - ``navig.platform.paths._DETECTED_OS``: prevents the OS-detection cache
      set during one test from affecting path calculations in subsequent tests.
    """
    try:
        from navig.config import reset_config_manager

        reset_config_manager()
    except Exception:  # noqa: BLE001 — never block test collection
        pass
    try:
        from navig.storage import get_engine

        get_engine().close_all()
    except Exception:  # noqa: BLE001
        pass
    try:
        import navig.vault.core as _vault_core

        active_vault = getattr(_vault_core, "_vault", None)
        if active_vault is not None and hasattr(active_vault, "_store"):
            store = active_vault._store
            if store is not None and hasattr(store, "close"):
                store.close()
        _vault_core._vault = None
    except Exception:  # noqa: BLE001
        pass
    try:
        from navig.vault.storage import Storage

        if hasattr(Storage, "_instance") and Storage._instance is not None:
            Storage._instance._conn.close()
            Storage._instance = None
    except Exception:  # noqa: BLE001
        pass
    try:
        import navig.vault.core as _v2

        _vault_v2 = getattr(_v2, "_vault_v2", None)
        if _vault_v2 is not None and hasattr(_vault_v2, "_store"):
            _store = _vault_v2._store
            if _store is not None:
                _store.close()
        _v2._vault_v2 = None
    except Exception:  # noqa: BLE001
        pass
    try:
        import navig.agent.ai_client as _ai_client

        _ai_client.reset_default_ai_client(close_session=True)
    except Exception:  # noqa: BLE001
        pass
    try:
        from navig.memory import reset_key_fact_store

        reset_key_fact_store()
    except Exception:  # noqa: BLE001
        pass
    try:
        from navig.llm.routing.router import reset_router

        reset_router()
    except Exception:  # noqa: BLE001
        pass
    try:
        import navig.platform.paths as _paths

        _paths._DETECTED_OS = None
    except Exception:  # noqa: BLE001
        pass
    yield
    try:
        from navig.config import reset_config_manager

        reset_config_manager()
    except Exception:  # noqa: BLE001
        pass
    try:
        from navig.storage import get_engine

        get_engine().close_all()
    except Exception:  # noqa: BLE001
        pass
    try:
        import navig.vault.core as _vault_core

        active_vault = getattr(_vault_core, "_vault", None)
        if active_vault is not None and hasattr(active_vault, "_store"):
            store = active_vault._store
            if store is not None and hasattr(store, "close"):
                store.close()
        _vault_core._vault = None
    except Exception:  # noqa: BLE001
        pass
    try:
        from navig.vault.storage import Storage

        if hasattr(Storage, "_instance") and Storage._instance is not None:
            Storage._instance._conn.close()
            Storage._instance = None
    except Exception:  # noqa: BLE001
        pass
    try:
        import navig.vault.core as _v2

        _vault_v2 = getattr(_v2, "_vault_v2", None)
        if _vault_v2 is not None and hasattr(_vault_v2, "_store"):
            _store = _vault_v2._store
            if _store is not None:
                _store.close()
        _v2._vault_v2 = None
    except Exception:  # noqa: BLE001
        pass
    try:
        import navig.agent.ai_client as _ai_client

        _ai_client.reset_default_ai_client(close_session=True)
    except Exception:  # noqa: BLE001
        pass
    try:
        from navig.memory import reset_key_fact_store

        reset_key_fact_store()
    except Exception:  # noqa: BLE001
        pass
    try:
        from navig.llm.routing.router import reset_router

        reset_router()
    except Exception:  # noqa: BLE001
        pass
    try:
        import navig.platform.paths as _paths

        _paths._DETECTED_OS = None
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture(autouse=True)
def _no_real_cloudflared_tunnel(monkeypatch):
    """No test may open a REAL public cloudflared tunnel or register it with the broker.

    Measured: every test that boots a real ``NavigGateway`` (tests/e2e) ran the cloud
    manager against the isolated config — cloud defaults ON and the deck mints a key —
    so it spawned ``cloudflared tunnel --url http://127.0.0.1:<port>``, published a
    ``*.trycloudflare.com`` URL and registered it with the production broker. When
    teardown missed it the process outlived pytest; six orphans in one session, one of
    them aimed at the operator's LIVE gateway port.

    Patched on the class, so a test that substitutes ``_spawn_cloudflared`` on its own
    instance (tests/cloud/test_manager_watchdog.py) still wins.
    """
    try:
        import navig.cloud.manager as mod
    except Exception:  # noqa: BLE001
        return

    async def _refuse(self):  # noqa: ANN001
        raise RuntimeError("tests must not spawn a real cloudflared tunnel")

    monkeypatch.setattr(mod.CloudManager, "_spawn_cloudflared", _refuse)


@pytest.fixture(autouse=True)
def _reset_chat_tidy_routine_mark():
    """Start every test with the chat-tidy "routine" mark OFF.

    `chat_tidy.mark_routine()` is meant for one-shot CLI processes: it sets a
    ContextVar and never resets it. In a long-lived xdist worker that mark leaks
    into every later test, so an ALERT dispatched afterwards was recorded for
    overnight deletion — `test_alerts_are_never_tidied` failed only when a
    mark_routine() caller ran earlier in the same worker, and passed alone.

    Guarded by sys.modules so it never force-imports the module.
    """
    import sys

    mod = sys.modules.get("navig.telegram.chat_tidy")
    if mod is None or not hasattr(mod, "_ROUTINE"):
        yield
        return
    token = mod._ROUTINE.set(False)
    try:
        yield
    finally:
        try:
            mod._ROUTINE.reset(token)
        except ValueError:  # set in a different context (async test) — leave it
            mod._ROUTINE.set(False)

