"""Guard: a plugin's `_compat` path fallback must resolve exactly what navig resolves.

A plugin that runs without navig routes its core touches through a `_compat` module that
delegates when navig is importable and falls back when it is not. The fallback is the
dangerous half, and its danger is structural: **it only executes when navig is absent**, so
nobody running a navig install ever sees it. It can be wrong for months in silence.

That is not hypothetical. `navig_blackbox/_compat.py` shipped a `_config_dir_fallback` that
omitted the system-service branch entirely. Measured under `NAVIG_SYSTEM_SERVICE=1` before
the fix:

    config_dir   core /etc/navig       fallback ~/.navig
    data_dir     core /var/lib/navig   fallback ~/.navig/data

A root-run standalone service therefore read and wrote in a directory navig would never
look at — no error, no warning, just a second empty state directory. `data_dir` was wrong
in a second way too: under a service it is `/var/lib/navig`, NOT `config_dir()/data`, so
deriving it from config_dir gives a different wrong answer rather than the right one.

So every `_*_dir_fallback` in every plugin is compared against its `navig.platform.paths`
twin across an environment matrix — not by reading the code, but by CALLING both and
comparing what comes out. Discovery is from disk, so a plugin that grows a `_compat`
tomorrow is covered the day it does.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest

from navig.platform import paths as core_paths

REPO = Path(__file__).resolve().parents[3]
PLUGINS = REPO / "plugins"

# Every combination that changes the answer. The service legs are the ones that were
# missing, so they are the point of the matrix rather than an afterthought.
_ENV_MATRIX = [
    {},
    {"NAVIG_CACHE_DIR": "/tmp/navig-parity-cache", "NAVIG_LOG_DIR": "/tmp/navig-parity-logs"},
    {"LOCALAPPDATA": "/tmp/navig-parity-local", "XDG_CACHE_HOME": "/tmp/xdg-c", "XDG_STATE_HOME": "/tmp/xdg-s"},
    {"NAVIG_SYSTEM_SERVICE": "1"},
    {"NAVIG_CONFIG_DIR": "/tmp/navig-parity-cfg"},
    {"NAVIG_DATA_DIR": "/tmp/navig-parity-data"},
    {"NAVIG_CONFIG_DIR": "/tmp/navig-parity-cfg", "NAVIG_SYSTEM_SERVICE": "1"},
    {"NAVIG_DATA_DIR": "/tmp/navig-parity-data", "NAVIG_SYSTEM_SERVICE": "1"},
]
_CLEARED = ("NAVIG_CONFIG_DIR", "NAVIG_DATA_DIR", "NAVIG_SYSTEM_SERVICE", "NAVIG_VAULT_DIR",
            "NAVIG_LOG_DIR", "NAVIG_STORE_DIR", "NAVIG_CACHE_DIR", "LOCALAPPDATA",
            "XDG_CACHE_HOME", "XDG_STATE_HOME", "INVOCATION_ID")


def _neutralise_implicit_service_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make NAVIG_SYSTEM_SERVICE the ONLY thing that can select the service branch.

    `_is_system_service()` has two implicit legs besides the env var: the `navig` system
    account (a `pwd` lookup) and systemd's INVOCATION_ID under uid 0. Run as that account,
    or as root inside a unit, and removing the env var still resolves `/etc/navig` -- the
    guard then fails on correct code, and the matrix's user legs prove nothing. The fake
    `pwd` entry is an ordinary person, read the same way by core and by every fallback.
    """
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    fake_pwd = types.ModuleType("pwd")
    person = types.SimpleNamespace(
        pw_name="parity-user", pw_uid=1000, pw_dir="/home/parity-user"
    )
    fake_pwd.getpwuid = lambda _uid: person  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)


# Path functions that take an argument: called with a representative one.
_ARGS: dict[str, tuple[str, ...]] = {"media_dir": ("images",)}


def _compat_modules() -> list[tuple[str, object]]:
    """(plugin name, loaded module) for every plugin `_compat.py`, loaded from its path.

    Loaded rather than imported: these packages are not core dependencies and are not
    installed in CI, so an import-based guard would skip exactly where it must run.
    """
    out = []
    if not PLUGINS.is_dir():
        return out
    # navig-sdk's host module is the shared seam every standalone plugin uses, so its
    # fallbacks are held to the same standard as a plugin's own _compat.
    sources = sorted(PLUGINS.glob("navig-*/navig_*/_compat.py"))
    sdk_host = REPO / "registry" / "sdk" / "python" / "navig_sdk" / "host.py"
    assert sdk_host.is_file(), f"{sdk_host} moved — update this guard, do not let it go blind"
    sources.append(sdk_host)
    for f in sources:
        spec = importlib.util.spec_from_file_location(f"_compat_probe_{f.parts[-2]}_{f.stem}", f)
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception as exc:  # noqa: BLE001 - a plugin that cannot load is its own problem
            pytest.fail(f"{f.relative_to(REPO)} failed to load standalone: {exc}")
        out.append(("navig-sdk" if f == sdk_host else f.parts[-3], mod))
    return out


def _pairs(mod) -> list[tuple[str, object, object]]:
    """(name, fallback_fn, core_fn) for each `_<x>_dir_fallback` with a paths twin."""
    found = []
    for attr in dir(mod):
        m = re.fullmatch(r"_(\w+_dir)_fallback", attr)
        if not m:
            continue
        core_fn = getattr(core_paths, m.group(1), None)
        if callable(core_fn):
            found.append((m.group(1), getattr(mod, attr), core_fn))
    return found


# The public navig-run/core mirror is a standalone checkout of core/ alone: the plugins and
# the SDK host live only in the monorepo. Neither present means there is nothing to compare,
# not a tree that moved — inside the monorepo the anti-vacuity asserts below still bite.
_IN_MONOREPO = PLUGINS.is_dir() or (REPO / "registry").is_dir()


@pytest.mark.skipif(not _IN_MONOREPO,
                    reason="plugins/ and registry/ are not present (standalone core checkout)")
def test_every_plugin_compat_path_fallback_matches_core(monkeypatch: pytest.MonkeyPatch) -> None:
    modules = _compat_modules()
    # Anti-vacuity: a discovery that silently finds nothing looks exactly like a clean pass.
    assert modules, f"no plugin _compat.py found under {PLUGINS} — the tree moved"

    _neutralise_implicit_service_detection(monkeypatch)
    checked, offenders = 0, []
    for plugin, mod in modules:
        for name, fallback, core_fn in _pairs(mod):
            for env in _ENV_MATRIX:
                for var in _CLEARED:
                    monkeypatch.delenv(var, raising=False)
                for k, v in env.items():
                    monkeypatch.setenv(k, v)
                checked += 1
                args = _ARGS.get(name, ())
                got, want = fallback(*args), core_fn(*args)
                if got != want:
                    offenders.append(
                        f"{plugin}: _{name}_fallback() -> {got}  but navig resolves {want}"
                        f"   (env: {env or 'default'})"
                    )

    assert checked, (
        "no `_<x>_dir_fallback` matched a navig.platform.paths function — either the naming "
        "convention changed or the fallbacks were renamed; this guard is watching nothing."
    )
    assert not offenders, (
        f"{len(offenders)} plugin path fallback(s) disagree with navig.\n"
        "These run ONLY when navig is absent, so the divergence is silent: the plugin reads "
        "and writes somewhere navig never looks.\n  " + "\n  ".join(offenders)
    )


def test_the_service_branch_is_actually_exercised(monkeypatch: pytest.MonkeyPatch) -> None:
    """Teeth for the matrix: NAVIG_SYSTEM_SERVICE must change what core resolves.

    If it ever stops doing so (on a platform where the branch cannot trigger), the matrix
    above still runs but proves nothing about the leg that was missing — so say so here
    rather than let the main test pass vacuously.

    Via monkeypatch, not os.environ directly: a hand-rolled save/restore leaks into every
    later test in the same xdist worker, and `delenv` on a variable that was ABSENT restores
    nothing — so a direct write afterwards survives teardown. The suite has a guard for
    exactly this, and it caught the first version of this test.
    """
    _neutralise_implicit_service_detection(monkeypatch)
    monkeypatch.delenv("NAVIG_CONFIG_DIR", raising=False)
    monkeypatch.setenv("NAVIG_SYSTEM_SERVICE", "1")
    service = core_paths.config_dir()
    monkeypatch.delenv("NAVIG_SYSTEM_SERVICE", raising=False)
    user = core_paths.config_dir()

    assert service != user, (
        "NAVIG_SYSTEM_SERVICE no longer changes config_dir(), so the parity matrix cannot "
        "detect a missing service branch — the exact bug it was written for."
    )


def test_the_service_check_holds_under_the_navig_account_in_a_root_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running as the `navig` system account, as root, inside a systemd unit.

    Every implicit leg of `_is_system_service()` is live here, so without neutralising them
    both resolutions are `/etc/navig` and the teeth test fails over correct behaviour.
    """
    import os

    monkeypatch.setattr(core_paths, "is_unix", lambda: True)
    monkeypatch.setattr(os, "getuid", lambda: 0, raising=False)
    monkeypatch.setenv("INVOCATION_ID", "0123456789abcdef")
    account = types.ModuleType("pwd")
    account.getpwuid = lambda _uid: types.SimpleNamespace(  # type: ignore[attr-defined]
        pw_name="navig", pw_uid=998, pw_dir="/var/lib/navig"
    )
    monkeypatch.setitem(sys.modules, "pwd", account)
    monkeypatch.delenv("NAVIG_SYSTEM_SERVICE", raising=False)
    monkeypatch.delenv("NAVIG_CONFIG_DIR", raising=False)
    assert core_paths.config_dir() == Path("/etc/navig")    # the implicit legs are live

    test_the_service_branch_is_actually_exercised(monkeypatch)


@pytest.mark.skipif(not _IN_MONOREPO, reason="this probe copies the guard OUT of the monorepo")
def test_a_standalone_core_checkout_skips_the_guard_instead_of_failing(tmp_path: Path) -> None:
    """The public core mirror runs this suite without plugins/: the guard must skip there.

    It used to assert the SDK host existed and fail, leaving the mirror's CI red on every sync.
    """
    import subprocess
    import sys

    standalone = tmp_path / "core" / "tests" / "quality" / Path(__file__).name
    standalone.parent.mkdir(parents=True)
    standalone.write_text(Path(__file__).read_text(encoding="utf-8"), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(standalone), "-q", "-p", "no:cacheprovider",
         "-k", "test_every_plugin_compat_path_fallback_matches_core"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "1 skipped" in out, out
