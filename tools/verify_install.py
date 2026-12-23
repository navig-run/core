"""Product-level smoke test for an INSTALLED navig — run inside a fresh venv.

Why this exists
---------------
Every packaging guard in `core/tests/` inspects the *repo*: the AST guard proves no asset
path escapes the package, the package-data guard proves every asset is declared. Both were
green while the shipped product was broken, because **nothing ever ran an installed navig**.

Four separate shipping bugs got through that way:

  * the entire builtin content store (137 skills, 35 prompts, …) was absent from every wheel;
  * `navig skill list` showed zero builtin skills; the AHK adapter had no templates;
  * `navig net speedtest` raised, because its worker shipped nowhere;
  * `navig space init` printed "✓ Created space" and then `navig space doctor` failed that
    very space, because the scaffold templates were never packaged.

Only an actual install catches those. This script is run by the venv's own interpreter, so
`navig` resolves from `site-packages` exactly as a user's does. It refuses to run against a
source checkout — that would defeat the entire purpose.

Run it via `npm run ci:install` (or `node scripts/verify-install.mjs`), which builds the
wheel, installs it into a throwaway venv, and calls this. Not shipped in the wheel:
`core/tools/` lives outside the `navig` package.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

FAILURES: list[str] = []
CHECKS = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    mark = "PASS" if ok else "FAIL"
    print(f"  {mark}  {name:38} {detail}")
    if not ok:
        FAILURES.append(f"{name} — {detail}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def _isolated_vault_env(base: str) -> dict[str, str]:
    """The environment for the throwaway vault probe: config AND vault dir under ``base``.

    NAVIG_CONFIG_DIR moves the legacy-migration source with it, but an inherited
    NAVIG_VAULT_DIR wins over it in ``vault_dir()`` — so without overriding that too the
    probe wrote ``smoke`` into the caller's real vault.
    """
    env = dict(os.environ)
    env["NAVIG_CONFIG_DIR"] = base
    env["NAVIG_VAULT_DIR"] = os.path.join(base, "vault")
    return env


def _round_trip_ok(rt: subprocess.CompletedProcess) -> bool:
    """The vault probe passes only when it printed OK AND exited 0 — a crash after the
    print (a failing atexit flush, an interpreter teardown error) is still a failure."""
    return rt.returncode == 0 and (rt.stdout or "").strip().endswith("OK")


# A PID no test run owns; every killer below is injected, so nothing is ever signalled.
_FAKE_PID = 424242


def _every_call_passes(source: str, func: str, kwarg: str) -> bool:
    """True when *source* calls *func* at least once and EVERY such call passes *kwarg*=.

    An AST check, not a substring one: a docstring or parameter that merely mentions
    ``config_dir`` must not satisfy it, and neither may a call that drops the keyword.
    """
    import ast
    import textwrap

    calls = [
        node
        for node in ast.walk(ast.parse(textwrap.dedent(source)))
        if isinstance(node, ast.Call)
        and (getattr(node.func, "id", None) == func or getattr(node.func, "attr", None) == func)
    ]
    return bool(calls) and all(any(kw.arg == kwarg for kw in c.keywords) for c in calls)


def _free_port_is_scoped(free_port, own_dir: Path) -> bool:
    """Exercise ``_free_port``: it kills a holder from *own_dir* and spares any other."""
    for theirs, should_kill in ((own_dir, True), (own_dir / "other-brain", False), (None, False)):
        killed: list[int] = []
        free_port(
            0,
            holders_reader=lambda _port: [_FAKE_PID],
            config_dir_reader=lambda _pid, d=theirs: d,
            cmdline_reader=lambda _pid: "python -m navig gateway start",
            killer=killed.append,
        )
        if (killed == [_FAKE_PID]) != should_kill:
            return False
    return True


def _orphan_sweep_is_scoped(kill_orphans, own_dir: Path) -> bool:
    """Exercise ``_kill_orphan_daemons``: it reaps *own_dir*'s orphan and spares any other."""
    for theirs, should_kill in ((own_dir, True), (own_dir / "other-brain", False), (None, False)):
        killed: list[int] = []
        kill_orphans(
            config_dir=own_dir,
            config_dir_reader=lambda _pid, d=theirs: d,
            pids=[_FAKE_PID],
            killer=killed.append,
            keep=set(),
        )
        if (killed == [_FAKE_PID]) != should_kill:
            return False
    return True


def main() -> int:
    import navig

    pkg = Path(navig.__file__).resolve().parent

    # The whole point: this must NOT be the repo. A source checkout has every asset on disk
    # regardless of what the wheel contains, so it would pass while the product is broken.
    if "site-packages" not in pkg.parts:
        print(f"REFUSING TO RUN: navig resolved to a source checkout ({pkg}).")
        print("This smoke test is meaningless outside an installed layout.")
        return 2

    print(f"installed navig : {pkg}")
    print(f"interpreter     : {sys.executable}")

    # ── the builtin content store ────────────────────────────────────────────
    section("builtin content store")
    from navig.platform.paths import builtin_store_dir

    store = builtin_store_dir()
    check("builtin store is inside the package", store.is_relative_to(pkg), str(store.name))
    counts = {
        sub: len([f for f in (store / sub).rglob("*") if f.is_file()])
        # "blocks" was NOT in this tuple, and that omission cost the product its entire
        # builtin Block catalog. When the store moved into the package, the 12 builtin
        # BLOCK.md files were left behind in the old <repo>/core/store — untracked, so
        # never committed, so absent from every wheel AND from a fresh clone. `navig apply
        # safe-deployment` found nothing, for everyone. The gate that exists to catch
        # exactly this simply was not looking at the directory.
        for sub in ("skills", "prompts", "templates", "formations", "tools", "agents", "blocks")
    }
    check("builtin store is populated", all(n > 0 for n in counts.values()), json.dumps(counts))

    # Presence is not integrity. The count above proves each subdir has files; a file that
    # is present can still be unreadable, and two shipped ones were: `tools/app.tool.json`
    # was UTF-16 with a stray trailing byte (parseable as NO encoding) and
    # `tools/iperf3/schema.json` carried shell escaping (`\\"windows\\"`). Both shipped.
    #
    # The repo-side guard (tests/quality/test_shipped_data_parses.py) cannot see this side:
    # it reads the checkout, where every asset is on disk no matter what the wheel contains.
    # This reads what site-packages actually received, which is also the only side that can
    # notice a file the packaging step dropped or truncated.
    import yaml

    seen = 0
    unreadable: list[str] = []
    for path in sorted(pkg.rglob("*")):
        suffix = path.suffix.lower()
        if not path.is_file() or suffix not in {".json", ".yaml", ".yml"}:
            continue
        seen += 1
        try:
            # Strict UTF-8, matching how consumers read these: a BOM breaks
            # json.loads(path.read_text()), so tolerating one here would pass a file that
            # fails at runtime.
            text = path.read_bytes().decode("utf-8")
            json.loads(text) if suffix == ".json" else yaml.safe_load(text)
        except Exception as exc:  # noqa: BLE001 - any parse/decode failure is the finding
            unreadable.append(f"{path.relative_to(pkg).as_posix()} ({type(exc).__name__})")
    # The floor is a PRESENCE: a walk that found nothing reports no unreadable files, which
    # is not the same as every file being readable.
    check(
        "shipped data files parse",
        not unreadable and seen >= 100,
        f"{seen} parsed" + (f"; UNREADABLE {unreadable[:3]}" if unreadable else ""),
    )

    from navig.prompts.loader import load_prompt

    boot = load_prompt("boot")
    # load_prompt() degrades to the literal string "Warning: Prompt <slug> not found." and
    # hands THAT to the model — the failure that made this bug invisible for so long.
    check("load_prompt('boot') is a real prompt", not boot.startswith("Warning:"), repr(boot[:34]))

    # ── assets loaded via a path (the escaped-path class) ────────────────────
    section("runtime assets")
    from navig.commands.skills import _resolve_skills_dirs

    skill_dirs = _resolve_skills_dirs(None)
    n_skills = sum(len(list(d.iterdir())) for d in skill_dirs)
    check("builtin skills resolve", n_skills > 5, f"{len(skill_dirs)} dir(s), {n_skills} entries")

    from navig.formations.loader import discover_formations

    formations = discover_formations()
    check("builtin formations discovered", len(formations) > 0, f"{len(formations)} found")

    # Blocks are the product's paid-tier tip — "apply an outcome, proven by a receipt".
    # Presence on disk is not enough: parse them, so a BLOCK.md that ships but cannot be
    # loaded fails the gate rather than `navig apply`.
    from navig.blocks.loader import discover_blocks, validate_block

    blocks = discover_blocks()
    check("builtin blocks discovered", len(blocks) > 0, f"{len(blocks)} found")
    broken = {b.id: validate_block(b) for b in blocks if validate_block(b)}
    check("every builtin block is linter-clean", not broken, json.dumps(broken) if broken else "all valid")

    from navig.commands.net import _backend

    check("navig net speedtest worker loads", hasattr(_backend(), "run_speedtest_cli"), "importable")

    check("AHK templates", (store / "templates" / "ahk" / "primitives").is_dir(), "primitives/")

    from navig.ui._capabilities import _find_install_script

    check("Nerd Font install script", _find_install_script() is not None, "resolvable")

    # ── assets that must be DECLARED in package-data ─────────────────────────
    section("packaged assets")
    for label, rel in (
        ("default persona", "resources/personas/default/persona.yaml"),
        ("default soul.md", "resources/personas/default/soul.md"),
        ("agent i18n locales", "agent/conv/locales/en.json"),
        ("builtin modes", "modes/builtin.yaml"),
        ("space scaffold templates", "scaffold-templates/space-distillery"),
        ("block contract schema", "contracts/schemas/block.schema.json"),
        ("license tiers", "license/tiers.json"),
    ):
        check(label, (pkg / rel).exists(), rel)

    # The browser templates ship with the engine (navig-browser) since it left core; check them
    # where the installed runner reads them, which also proves navig-browser's wheel has them.
    try:
        from navig.browser.template_runner import TemplateRunner

        _tpl = Path(TemplateRunner.TEMPLATES_DIR) / "generic.yaml"
        check("browser templates (navig-browser)", _tpl.exists(), str(_tpl))
    except Exception as exc:  # noqa: BLE001
        check("browser templates (navig-browser)", False, f"{type(exc).__name__}: {exc}"[:140])

    # ── the daemon, WITHOUT booting one ──────────────────────────────────────
    # This deliberately does NOT run `navig gateway start`. Starting a gateway force-kills
    # every other gateway on the machine that shares its config dir — and before the
    # config-dir scoping landed it swept machine-wide, so a smoke test would have killed
    # the operator's LIVE production daemon (verified: their gateway runs as
    # `pythonw -m navig gateway start`, exactly what the pattern matches). Import the
    # daemon and assert the safety property instead; never boot a second brain in CI.
    section("daemon (imported, never booted)")
    import importlib

    for mod in ("navig.daemon.entry", "navig.daemon.supervisor", "navig.daemon.single_instance",
                "navig.commands.gateway", "navig.gateway"):
        try:
            importlib.import_module(mod)
            check(f"import {mod}", True, "ok")
        except Exception as exc:  # noqa: BLE001
            check(f"import {mod}", False, f"{type(exc).__name__}: {exc}")

    # The shipped wheel must not be able to nuke an unrelated navig. A regression that
    # drops the scoping would make any second install a daemon-killer again.
    from navig.daemon.single_instance import kill_other_instances

    sig = inspect.signature(kill_other_instances)
    check("supersede sweep is config-scopable", "config_dir" in sig.parameters,
          "kill_other_instances(config_dir=…)")

    import navig.commands.gateway as gw_mod

    check("gateway supersede passes a config dir",
          _every_call_passes(inspect.getsource(gw_mod._supersede_other_gateways),
                             "kill_other_instances", "config_dir"),
          "scoped — cannot kill another brain")

    # The supersede sweep is only ONE of several kill paths. Each of the others has been a
    # machine-wide-killer bug or is one un-scope away from becoming one; the source guard
    # (tests/quality/test_no_unscoped_process_kill.py) locks them in the repo, and these
    # wheel-level assertions lock them in the shipped artifact — so a refactor that drops the
    # scoping AND deletes the guard test still cannot ship a daemon-killer. The kill paths are
    # EXERCISED with injected holders and killers (nothing is signalled); the call sites are
    # read as an AST, so a docstring that mentions config_dir cannot pass for the scoping.
    from navig.platform import paths as _paths

    check("gateway _free_port is config-scoped",
          _free_port_is_scoped(gw_mod._free_port, _paths.config_dir().resolve()),
          "scoped — won't taskkill another brain's port holder")
    check("navig bot stop routes through the scoped killer",
          _every_call_passes(inspect.getsource(gw_mod.bot_stop),
                             "kill_other_instances", "config_dir"),
          "config-scoped (#672)")

    from navig.daemon.supervisor import NavigDaemon

    with tempfile.TemporaryDirectory(prefix="navig-scope-") as _own:
        check("_kill_orphan_daemons is config-scoped",
              _orphan_sweep_is_scoped(NavigDaemon._kill_orphan_daemons, Path(_own).resolve()),
              "scoped — navig service stop can't kill another brain (#669)")

    # Read the tray source directly — importing tray_app pulls optional GUI deps not in the
    # base wheel; a text check on the shipped file is enough for a second tripwire. Only
    # assert when it ships (its absence is a packaging question, not a scoping regression).
    tray_file = pkg / "desktop" / "tray_app.py"
    if tray_file.exists():
        check("tray orphan-bot cleanup routes through the scoped killer",
              _every_call_passes(tray_file.read_text(encoding="utf-8"),
                                 "kill_other_instances", "config_dir"),
              "config-scoped (#676)")

    # ── END-TO-END: the product, not its files ───────────────────────────────
    # This is the check that caught the `space init` bug. Everything above proves the FILES
    # are present; only this proves the PRODUCT works with them.
    section("end-to-end: navig space init → navig space doctor")
    bindir = Path(sys.executable).parent
    navig_exe = bindir / ("navig.exe" if os.name == "nt" else "navig")
    check("navig CLI on the venv PATH", navig_exe.exists(), navig_exe.name)
    if not navig_exe.exists():
        return 1

    with tempfile.TemporaryDirectory(prefix="navig-smoke-") as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        env = {
            **os.environ,
            # NEVER touch the operator's real ~/.navig.
            "NAVIG_CONFIG_DIR": str(home),
            "NAVIG_DATA_DIR": str(home / "data"),
            "PYTHONIOENCODING": "utf-8",
            # First run otherwise drops into interactive first-time setup (main.py:368).
            "NAVIG_SKIP_ONBOARDING": "1",
        }

        def cli(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [str(navig_exe), *args], capture_output=True, text=True,
                encoding="utf-8", errors="replace", env=env, timeout=180)

        init = cli("space", "init", "smoke")
        check("space init exits 0", init.returncode == 0, f"exit {init.returncode}")
        # A missing packaged template must be reported, never silently skipped.
        check("space init reports no incomplete install",
              "incomplete" not in (init.stdout + init.stderr).lower(),
              "no 'install is incomplete' warning")

        space = home / "spaces" / "smoke"
        distillery = space / ".navig" / "skills" / "inbox"
        missing = [
            rel for rel in ("SKILL.md", "BOOTSTRAP.md", "references/rubrics.md",
                            "references/template.md", "references/preprocess.md",
                            "references/project-profile.md")
            if not (distillery / rel).is_file()
        ]
        check("/inbox distillery skill scaffolded", not missing,
              "all 6 files" if not missing else f"MISSING {missing}")
        check("/inbox library scaffolded",
              (space / ".navig" / "refs" / "notes" / "INDEX.md").is_file(), "INDEX.md")

        # navig judging its own work — the check that failed on every published wheel.
        doctor = subprocess.run(
            [str(navig_exe), "space", "doctor"], cwd=str(space), capture_output=True,
            text=True, encoding="utf-8", errors="replace", env=env, timeout=180)
        check("space doctor exits 0 on that space", doctor.returncode == 0,
              f"exit {doctor.returncode}")
        if doctor.returncode != 0:
            for line in (doctor.stdout or "").splitlines():
                if "✗" in line or "missing" in line.lower():
                    print(f"        {line.strip()}")

    # -- the vault: a HARD dependency now, and nothing above touches it -----------------
    #
    # navig.vault.<module> are shims aliasing to the navig-vault package. If that dependency
    # fails to resolve, the vault is dead while every check above still passes: those imports
    # are lazy, and `space init` / `space doctor` never open a credential. The agent, the
    # gateway and seven plugins read secrets through this, so "the installed wheel is a
    # working navig" is not true without it.
    section("Vault (navig-vault is a hard dependency)")

    try:
        import navig_vault
        import navig_vault.core as _real

        import navig.vault.core as _shim

        check("navig-vault resolved from the declared dependency", True, navig_vault.__version__)
        # Aliased, not re-exported: a copy breaks dotted patching and the conftest singleton
        # resets that keep vault.db from leaking handles on Windows.
        check("navig.vault.core IS navig_vault.core", _shim is _real,
              "aliased" if _shim is _real else "SHIM IS A COPY")
    except Exception as exc:  # noqa: BLE001
        check("navig-vault resolved from the declared dependency", False,
              f"{type(exc).__name__}: {exc}"[:140])
        check("navig.vault.core IS navig_vault.core", False, "not importable")

    # And it really stores and returns a secret, in this venv, on a throwaway vault.
    with tempfile.TemporaryDirectory() as _vd:
        # NAVIG_CONFIG_DIR as well as NAVIG_VAULT_DIR: get_vault() auto-migrates a legacy
        # store on first use, and only moving the CONFIG dir moves the legacy source path
        # with it -- otherwise this probe would copy the developer's real credentials into
        # a temp dir. NAVIG_VAULT_DIR too, because an inherited one outranks the config dir.
        _venv = _isolated_vault_env(_vd)
        _rt = subprocess.run(
            [sys.executable, "-c",
             "from navig.vault import get_vault;"
             "v = get_vault();"
             "v.add(provider='smoke', credential_type='api_key', data={'api_key': 'round-trip'});"
             "print('OK' if v.get_api_key('smoke') == 'round-trip' else 'BAD')"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=_venv, timeout=180)
        _ok = _round_trip_ok(_rt)
        check("a credential round-trips through the installed vault", _ok,
              "stored and read back" if _ok else
              f"exit {_rt.returncode}: " + (_rt.stderr or _rt.stdout or "").strip()[-160:])

    # -- the engines core moved into its hard dependencies -------------------------------
    #
    # contacts, the shared media engine and the browser engine now live in navig-contacts,
    # navig-media-core and navig-browser; core keeps `sys.modules` identity aliases at the old
    # paths. Every check above passes with one of them missing or unresolvable (their imports
    # are lazy), and a copy instead of an alias splits module state in two — two CDP loops,
    # two launch registries — so both "it resolves" and "it IS the same module" are asserted.
    section("Moved engines (hard dependencies, aliased from core)")

    for _old, _new, _pkg in (
        ("navig.store.contacts", "navig_contacts.store", "navig-contacts"),
        ("navig.media.video_edit", "navig_media_core.media.video_edit", "navig-media-core"),
        ("navig.browser.targets", "navig_browser.targets", "navig-browser"),
        ("navig.commands.cdp", "navig_browser.commands.cdp", "navig-browser"),
    ):
        try:
            _a = importlib.import_module(_old)
            _b = importlib.import_module(_new)
            check(f"{_old} IS {_new} ({_pkg})", _a is _b, "aliased" if _a is _b else "SHIM IS A COPY")
        except Exception as exc:  # noqa: BLE001
            check(f"{_old} IS {_new} ({_pkg})", False, f"{type(exc).__name__}: {exc}"[:140])

    print(f"\n{'=' * 62}")
    if FAILURES:
        print(f"{CHECKS - len(FAILURES)}/{CHECKS} passed — {len(FAILURES)} FAILED:")
        for f in FAILURES:
            print(f"  ✗ {f}")
        return 1
    print(f"{CHECKS}/{CHECKS} passed — the installed wheel is a working navig.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
