# NAVIG Platform Paths — Centralized cross-platform path resolution
"""
Single source of truth for all OS-specific paths used by NAVIG.

Usage::

    from navig.platform import paths

    config_dir = paths.config_dir()
    data_dir   = paths.data_dir()
    log_dir    = paths.log_dir()

    # Full diagnostic bundle
    info = paths.platform_info()

All other modules must import from here rather than doing ad-hoc
``sys.platform == 'win32'`` checks scattered across the codebase.

Performance note:
    OS detection uses ``sys.platform`` (a string constant set at interpreter
    startup, cost ≈ 0 ns) rather than ``platform.system()`` which triggers a
    WMI query on Windows Python 3.12+ that can block for 73 ms to infinity.
    The ``platform`` stdlib module is still imported for non-hot-path uses
    (``platform_info``).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

# ── OS Detection (module-level constant after first call) ────────────────────

_DETECTED_OS: str | None = None


def current_os() -> str:
    """Return the canonical OS name: ``'windows'``, ``'linux'``, ``'macos'``, or ``'wsl'``.

    The result is computed once and cached for the process lifetime.
    """
    global _DETECTED_OS
    if _DETECTED_OS is not None:
        return _DETECTED_OS

    p = sys.platform
    if p == "win32":
        _DETECTED_OS = "windows"
    elif p == "darwin":
        _DETECTED_OS = "macos"
    elif p == "linux":
        # WSL detection via /proc/version — fast file read, no WMI, no subprocess.
        try:
            proc_version = Path("/proc/version").read_text(encoding="utf-8", errors="replace")
            _DETECTED_OS = "wsl" if "microsoft" in proc_version.lower() else "linux"
        except (FileNotFoundError, PermissionError):
            _DETECTED_OS = "linux"
    else:
        # FreeBSD, OpenBSD, Cygwin, etc. — treat as Linux-like.
        _DETECTED_OS = "linux"

    return _DETECTED_OS


def is_windows() -> bool:
    return current_os() == "windows"


def is_linux() -> bool:
    return current_os() in ("linux", "wsl")


def is_macos() -> bool:
    return current_os() == "macos"


def is_wsl() -> bool:
    return current_os() == "wsl"


def is_unix() -> bool:
    return current_os() in ("linux", "macos", "wsl")


# ── Path Resolution ──────────────────────────────────────────────────────────


def home_dir() -> Path:
    """User home directory."""
    return Path.home()


def invocation_cwd() -> Path:
    """The directory the operator actually ran ``navig`` from.

    ``main.py`` chdir's into the ACTIVE SPACE before any command runs, stashing
    the real invocation directory in ``NAVIG_INVOCATION_CWD`` first. So by the
    time a command body executes, ``Path.cwd()`` is the space — not where the
    operator is standing.

    Any path the operator TYPED (a relative ``--path``/argument) and any default
    that means "here" must therefore resolve against this, never ``Path.cwd()``.
    Resolving against the process cwd does not fail loudly: it silently answers a
    DIFFERENT directory — ``navig space init x --path .`` scaffolded 102 items
    into the active space while the operator stood in their project.

    Falls back to the process cwd when the variable is absent (a direct in-process
    call in tests, or an embedding caller).
    """
    raw = os.environ.get("NAVIG_INVOCATION_CWD")
    if raw:
        origin = Path(raw)
        if origin.is_dir():
            return origin
    return Path.cwd()


def resolve_user_path(given: Path | str) -> Path:
    """Resolve a path the operator TYPED against the directory they typed it in.

    An absolute path is taken as given; a relative one is anchored to
    :func:`invocation_cwd` rather than the process cwd. See that function for why
    the difference is not cosmetic.
    """
    p = Path(given).expanduser()
    return p.resolve() if p.is_absolute() else (invocation_cwd() / p).resolve()


def config_dir() -> Path:
    """NAVIG configuration directory.

    Respects the ``NAVIG_CONFIG_DIR`` environment variable.

    Defaults:
        - Windows: ``%USERPROFILE%\\.navig``
        - Linux / macOS / WSL: ``~/.navig``
        - System service: ``/etc/navig``
    """
    env = os.environ.get("NAVIG_CONFIG_DIR")
    if env:
        return Path(env)
    if _is_system_service():
        return Path("/etc/navig")
    return home_dir() / ".navig"


def data_dir() -> Path:
    """NAVIG state/data directory (databases, sessions).

    Respects ``NAVIG_DATA_DIR``.

    Defaults:
        - User: ``~/.navig/data``
        - System service: ``/var/lib/navig``
    """
    env = os.environ.get("NAVIG_DATA_DIR")
    if env:
        return Path(env)
    if _is_system_service():
        return Path("/var/lib/navig")
    return config_dir() / "data"


def media_dir(kind: str) -> Path:
    """Directory for generated media of *kind* (e.g. ``audio``, ``images``, ``videos``).

    New layout: ``<data_dir>/<kind>`` (e.g. ``~/.navig/data/audio``) — consistent
    with the SSOT :func:`data_dir` and its ``NAVIG_DATA_DIR`` override. In the
    default case the legacy ``<config_dir>/<kind>`` (``~/.navig/<kind>``) is
    preserved when it already exists, so media generated by older builds is never
    orphaned. An explicit ``NAVIG_DATA_DIR`` is authoritative — the legacy location
    is not consulted then.
    """
    new_path = data_dir() / kind
    if not os.environ.get("NAVIG_DATA_DIR"):
        legacy = config_dir() / kind
        if not new_path.exists() and legacy.exists():
            return legacy
    return new_path


def screenshot_dir() -> Path:
    """Directory for browser / desktop screenshots: ``<config_dir>/screenshots``.

    Lives here, not in a caller, because five modules shared one hardcoded
    ``"~/.navig/screenshots"`` string. A default install is unaffected either way --
    :func:`config_dir` *is* ``~/.navig`` there -- which is why they survived; an install
    that moved its config got screenshots in the real home while config lived elsewhere.
    Worse, ``BrowserController``/``StealthBrowser``/``DesktopController`` ``mkdir`` this in
    ``__init__``, so constructing one wrote into the operator's home from the test suite.

    A system service resolves it under :func:`data_dir` instead: the shipped unit makes
    ``/etc/navig`` read-only (``ProtectSystem=strict``), and that ``mkdir`` then failed the
    gateway's startup before browser automation was even enabled.
    """
    if _is_system_service():
        return data_dir() / "screenshots"
    return config_dir() / "screenshots"


def browser_profile_dir(name: str) -> Path:
    """Directory for a browser profile: ``<config_dir>/browser/profiles/<name>``.

    Resolved per call, never a module constant: :func:`config_dir` reads
    ``NAVIG_CONFIG_DIR`` live, and a constant would capture whatever was set when the
    module first loaded.
    """
    return config_dir() / "browser" / "profiles" / name


def log_dir() -> Path:
    """NAVIG log directory, following OS-idiomatic conventions.

    Respects ``NAVIG_LOG_DIR``.

    Defaults:
        - Windows:       ``%LOCALAPPDATA%\\navig\\logs``
        - macOS:         ``~/Library/Logs/navig``
        - Linux / WSL:   ``$XDG_STATE_HOME/navig/logs`` → ``~/.local/state/navig/logs``
        - System service: ``/var/log/navig``
    """
    env = os.environ.get("NAVIG_LOG_DIR")
    if env:
        return Path(env)

    if _is_system_service():
        return Path("/var/log/navig")

    os_name = current_os()

    if os_name == "windows":
        local_appdata = os.environ.get("LOCALAPPDATA")
        return Path(local_appdata) / "navig" / "logs" if local_appdata else config_dir() / "logs"

    if os_name == "macos":
        return home_dir() / "Library" / "Logs" / "navig"

    # Linux / WSL — XDG_STATE_HOME (systemd convention for mutable state logs)
    xdg_state = os.environ.get("XDG_STATE_HOME")
    return (
        Path(xdg_state) / "navig" / "logs"
        if xdg_state
        else home_dir() / ".local" / "state" / "navig" / "logs"
    )


def blackbox_dir() -> Path:
    """Telemetry / crash-report blackbox directory."""
    return data_dir() / "blackbox"


def cache_dir() -> Path:
    """NAVIG cache directory.

    Respects ``NAVIG_CACHE_DIR``.

    Defaults:
        - Windows:       ``%LOCALAPPDATA%\\navig\\cache``
        - macOS:         ``~/Library/Caches/navig``
        - Linux / WSL:   ``$XDG_CACHE_HOME/navig`` → ``~/.cache/navig``
        - System service: ``/var/cache/navig``
    """
    env = os.environ.get("NAVIG_CACHE_DIR")
    if env:
        return Path(env)

    if _is_system_service():
        return Path("/var/cache/navig")

    os_name = current_os()

    if os_name == "windows":
        local_appdata = os.environ.get("LOCALAPPDATA")
        return Path(local_appdata) / "navig" / "cache" if local_appdata else config_dir() / "cache"

    if os_name == "macos":
        return home_dir() / "Library" / "Caches" / "navig"

    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    return Path(xdg_cache) / "navig" if xdg_cache else home_dir() / ".cache" / "navig"


def trash_dir() -> Path:
    """The local recycle bin: ``<config_dir>/.trash`` (honours ``NAVIG_TRASH_DIR``).

    The rule for this machine is "delete → trash, never unlink": anything NAVIG removes on
    its own must stay recoverable. Matches the convention already on disk
    (``~/.navig/.trash/skills-prune-<stamp>``) — every automatic operation gets its own dated
    subdirectory, so a mistaken sweep is a directory move back, not lost history.
    """
    env = os.environ.get("NAVIG_TRASH_DIR")
    if env:
        return Path(env)
    return config_dir() / ".trash"


def workspace_dir() -> Path:
    """NAVIG workspace directory (identity, soul, agents, etc.)."""
    return config_dir() / "workspace"


def debug_log_path() -> Path:
    """Canonical path to the debug log file."""
    return log_dir() / "debug.log"


def knowledge_db_path() -> Path:
    """The ONE local knowledge-base SQLite database: ``<data_dir>/knowledge.db``.

    Three resolvers used to exist for the same logical store:

    * the gateway / deck read AND wrote ``<config_dir>/knowledge.db`` (through
      ``GatewayConfig.storage_dir``, whose default is ``config_dir()``);
    * ``navig memory knowledge`` and the agent's memory-context reader used
      ``<config_dir>/memory/knowledge.db``;
    * ``KnowledgeBase``'s documented default was ``<data_dir>/knowledge.db`` — the only
      one of the three with no file on a live install.

    Consequence: a knowledge entry written on one surface was invisible on the other (the
    split-state class this module exists to prevent). Both legacy files were observed live
    on 2026-10-22, both opened by the running daemon.

    ``data_dir()`` is the authority (it honours ``NAVIG_DATA_DIR``, like the other ~35 local
    stores under the data root). Use
    :func:`navig.memory.knowledge_migration.migrate_knowledge_dbs` to move the legacy
    copies here — dry-run by default, never a blind merge.
    """
    return data_dir() / "knowledge.db"


def global_config_path() -> Path:
    """Path to the LIVE global config file — exactly ONE authority.

    The authority is ``<config_dir>/config.yaml``, because that is the file every runtime
    reader AND writer uses: ``ConfigManager._load_global_config`` / ``_save_global_config``
    (``navig/config.py``), ``SharedConfig`` (``navig/core/shared_config.py``) and the gateway
    config watcher all resolve ``global_config_dir / "config.yaml"``.

    This resolver used to PREFER ``<config_dir>/config/config.yaml`` whenever that file
    existed, while nothing ever wrote it. The day anything created it (a migration, a
    script, a doc-follower), ``navig paths`` / doctor / Telegram would report a stale file
    as truth while the runtime kept reading the real one — a silent split brain.

    New layout ``config/config.yaml`` is therefore only a READ FALLBACK for an install
    that has it and no legacy file (no writer has materialised the authority yet); when
    both exist, the authority wins. ``navig config`` never writes the fallback.
    """
    authority = config_dir() / "config.yaml"
    if authority.exists():
        return authority
    new_path = config_dir() / "config" / "config.yaml"
    return new_path if new_path.exists() else authority


def msg_trace_path() -> Path:
    """Path to the Telegram message trace log (stable legacy location)."""
    return config_dir() / "msg_trace.jsonl"


def genesis_json_path() -> Path:
    """Path to ``genesis.json`` — exactly ONE authority.

    The WRITER is ``navig.onboarding.genesis.load_or_create``, which reads/writes
    ``<navig_dir>/genesis.json`` (immune after first write), so that root path is the
    authority. This resolver used to prefer ``state/genesis.json`` — a file nothing wrote —
    so any caller adopting it would have read a different document than the identity the
    install actually had.

    ``state/genesis.json`` is a READ FALLBACK only for a layout where the authority is
    absent (a future move that has not materialised its root file yet).
    """
    authority = config_dir() / "genesis.json"
    if authority.exists():
        return authority
    new_path = config_dir() / "state" / "genesis.json"
    return new_path if new_path.exists() else authority


def entity_json_path() -> Path:
    """Path to ``entity.json`` — exactly ONE authority: ``state/entity.json``.

    Unlike its two siblings, the entity's WRITER already uses the ``state/`` layout
    (``navig.identity.sigil_store`` resolves this helper), so ``state/`` is the authority
    here and the root file is the legacy read fallback (an install that predates the move).
    """
    authority = config_dir() / "state" / "entity.json"
    if authority.exists():
        return authority
    legacy = config_dir() / "entity.json"
    return legacy if legacy.exists() else authority


def onboarding_json_path() -> Path:
    """Path to ``onboarding.json`` — exactly ONE authority.

    The WRITER is the onboarding engine (``navig.onboarding.engine`` /
    ``steps`` / ``runner``), which reads/writes ``<navig_dir>/onboarding.json``, so that
    root path is the authority. ``state/onboarding.json`` is the READ FALLBACK for a
    layout where the authority is absent. (The old resolver preferred ``state/`` while
    nothing wrote it — two answers to "is onboarding complete?".)
    """
    authority = config_dir() / "onboarding.json"
    if authority.exists():
        return authority
    new_path = config_dir() / "state" / "onboarding.json"
    return new_path if new_path.exists() else authority


def builtin_store_dir() -> Path:
    """Built-in content store bundled with NAVIG (skills, prompts, templates,
    formations, agents, tools, actions).

    It lives **inside the package** (``navig/builtin/``) because that is the only way
    it reaches a wheel: a directory outside the package can be listed in ``MANIFEST.in``
    (sdist) but setuptools' ``package-data`` cannot reach it, so it is dropped when the
    wheel is built. It used to live at ``<repo>/core/store`` — and every published wheel
    therefore shipped with **zero** builtin content, while it worked fine in a dev
    checkout. Keep this directory inside ``navig/`` (read-only at runtime; user content
    is written to :func:`store_dir`, never here).
    """
    return Path(__file__).resolve().parents[1] / "builtin"


def vault_dir() -> Path:
    """Encrypted vault storage directory.

    Respects ``NAVIG_VAULT_DIR``, like the sibling ``NAVIG_DATA_DIR`` /
    ``NAVIG_STORE_DIR`` / ``NAVIG_LOG_DIR`` overrides.

    This override has to live HERE, in core, even though the standalone navig-vault
    package is what will grow a matching one. The vault is meant to be shared: navig and
    a standalone `navig-vault` must resolve the SAME directory or a user ends up with two
    vaults and secrets that silently do not appear in the other. If only one side honours
    the variable, setting it produces exactly that split — so core reads it first, and
    the extracted package mirrors this resolution rather than inventing its own.

    Defaults (unchanged):
        - ``$NAVIG_CONFIG_DIR/vault`` when that is set
        - System service: ``/etc/navig/vault``
        - User: ``~/.navig/vault``
    """
    env = os.environ.get("NAVIG_VAULT_DIR")
    if env:
        return Path(env)
    return config_dir() / "vault"


def store_dir() -> Path:
    """User content store, with env overrides and legacy fallback.

    Honours ``NAVIG_STORE_DIR`` first, then ``NAVIG_DATA_DIR``.

    ⚠ The second one is a DATA-SAFETY fix, not a convenience. Five of the six
    ``BaseStore`` subclasses resolve through :func:`data_dir`, which honours
    ``NAVIG_DATA_DIR`` — and that is what the repo's own guidance tells you to
    isolate a store with in tests. ``board.db`` is the one that comes through HERE,
    and this resolver used to ignore that variable entirely: a test or a script that
    set it, exactly as documented, wrote into the operator's LIVE board instead of a
    temp directory. Measured on this machine — four test rows landed in the real
    task list before anyone noticed.

    The default is unchanged: with no ``NAVIG_DATA_DIR`` set, :func:`data_dir` is
    ``config_dir() / "data"``, so ``data_dir() / "store"`` is the same path the branch
    below computes. Only an EXPLICIT override behaves differently, which is the
    "explicit override is authoritative" rule :func:`media_dir` already documents —
    and it deliberately skips the legacy fallback, because an isolated directory must
    never silently resolve to a real one.
    """
    env = os.environ.get("NAVIG_STORE_DIR")
    if env:
        return Path(env)
    data_env = os.environ.get("NAVIG_DATA_DIR")
    if data_env:
        return Path(data_env) / "store"
    new_path = config_dir() / "data" / "store"
    legacy = config_dir() / "store"
    return legacy if not new_path.exists() and legacy.exists() else new_path


def packages_dir() -> Path:
    """Installed pack directory, with env override and legacy fallback."""
    env = os.environ.get("NAVIG_PACKAGES_DIR")
    if env:
        return Path(env)
    new_path = config_dir() / "packs"
    legacy = config_dir() / "packages"
    return legacy if not new_path.exists() and legacy.exists() else new_path


def scripts_dir() -> Path:
    """User automation scripts directory (``config_dir()/scripts``).

    The single home for user scripts — ``navig script`` (list/run/edit/new),
    ``navig evolve script`` (ScriptEvolver), ``navig ahk``, and ``navig mount`` all
    read and write here. Route every scripts-dir access through this helper so the
    location can never diverge again (see #276/#285).
    """
    return config_dir() / "scripts"


def skills_dir() -> Path:
    """User skills directory (``config_dir()/skills``).

    Where the agent reads global skills (``skills_context``) and the generators write
    them (``navig evolve skill`` / ``SkillEvolver``, ``skill_drafter``). Route every
    skills-dir access through this helper (see #281).
    """
    return config_dir() / "skills"


def workflows_dir() -> Path:
    """User automation workflows directory (``config_dir()/workflows``).

    Where ``navig evolve workflow`` (``WorkflowEvolver``) writes and the automation
    engine (``WorkflowEngine.load_workflow``) reads (see #271).
    """
    return config_dir() / "workflows"


def plugins_dir() -> Path:
    """Installed plugins directory (``config_dir()/plugins``).

    The single home for user-installed plugins — ``navig plugin`` and the plugin host
    read/write here. Route plugins-dir access through this helper so it can never diverge.
    """
    return config_dir() / "plugins"


def spaces_dir() -> Path:
    """Global spaces directory (``config_dir()/spaces`` — note the PLURAL).

    Where installed / global spaces live: ``navig space install`` writes here and the
    space resolver reads from here. The directory is ``spaces``, not ``space`` — a
    hand-built singular ``config_dir()/space`` points at a non-existent directory.
    """
    return config_dir() / "spaces"


def wiki_dir() -> Path:
    """GLOBAL wiki directory (``config_dir()/wiki``).

    The user's global knowledge wiki (``navig wiki`` when no project is active,
    ``get_global_wiki_path()``). NOTE: a *project/space-local* wiki lives at
    ``<project>/.navig/wiki`` — a different, scope-dependent directory that this helper
    does NOT resolve (use the scope-aware ``commands.wiki.get_wiki_path`` for that).
    """
    return config_dir() / "wiki"


def audio_configs_dir() -> Path:
    """Audio provider configs directory with legacy fallback."""
    new_path = config_dir() / "config" / "audio"
    legacy = config_dir() / "audio_configs"
    return legacy if not new_path.exists() and legacy.exists() else new_path


def ssh_key_dir() -> Path:
    """SSH keys directory (``~/.ssh``)."""
    return home_dir() / ".ssh"


def media_budget_path() -> Path:
    """Path to the media-engine monthly spend tracking file."""
    return data_dir() / "media_budget.json"


def temp_dir() -> Path:
    """Temporary directory for NAVIG operations."""
    import tempfile
    return Path(tempfile.gettempdir()) / "navig"


def stack_dir() -> Path:
    """Infrastructure stack directory (docker-compose, .env, etc.).

    Respects ``NAVIG_STACK_DIR``.

    Defaults:
        - System service: ``/opt/navig``
        - Local server (``/opt/navig`` exists): ``/opt/navig``
        - User: ``~/.navig/stack``
    """
    env = os.environ.get("NAVIG_STACK_DIR")
    if env:
        return Path(env)
    if _is_system_service():
        return _OPT_NAVIG
    if is_unix() and _OPT_NAVIG.is_dir():
        return _OPT_NAVIG
    return config_dir() / "stack"


# The machine-global stack root. Module-level so a test can point it elsewhere.
_OPT_NAVIG = Path("/opt/navig")


# ── App-root discovery ────────────────────────────────────────────────────────


def _global_navig_dirs() -> set[Path]:
    """The ``.navig`` directories that are the GLOBAL config, never a project.

    Two of them, deliberately: ``config_dir()`` (honours ``NAVIG_CONFIG_DIR``) and the
    un-isolated default ``~/.navig``. When ``NAVIG_CONFIG_DIR`` points a sandbox, a test,
    or a second brain somewhere else, the real ``~/.navig`` is still the operator's global
    dir — treating it as a project would silently un-isolate that sandbox.
    """
    out: set[Path] = set()
    for candidate in (config_dir(), home_dir() / ".navig"):
        try:
            out.add(Path(candidate).resolve())
        except OSError:
            out.add(Path(candidate))
    return out


def find_app_root(verbose: bool = False, start: Path | None = None) -> Path | None:
    """Walk upward from *start* (default: CWD) to find a directory that contains ``.navig/``.

    Returns the directory containing ``.navig/``, or ``None`` if not found.

    The walk skips the GLOBAL config dir. ``~/.navig`` is where user-level config lives,
    and it sits in the parent chain of every directory under the home folder — so a bare
    walk "found a project" from ``~/Documents``, ``%LOCALAPPDATA%/Temp``, anywhere under
    ``~``, and answered with the HOME DIRECTORY as the project root. Two consequences,
    both measured on the maintainer's box before this guard existed:

    * ``NAVIG_CONFIG_DIR=<sandbox>`` was silently overridden whenever the cwd was under
      ``~``: ``base_dir`` became the real ``~/.navig``, so ``navig host list`` printed the
      operator's real hosts and IPs and ``navig gateway status`` read the real bot token —
      inside a sandbox built specifically to keep them out of a public recording;
    * with no isolation the symptom was invisible (same directory either way), which is
      why it survived: ``ConfigManager`` merely believed it was "in an app context".

    A project ``.navig/`` under the home folder (``~/projects/app/.navig``) is still found
    — it is reached before the walk climbs to ``~``.

    Reaching the global dir ENDS the walk (``None``), it does not merely skip a level.
    Nothing above the global config dir can be the project, and continuing the climb is
    how the first version of this guard regressed: with ``NAVIG_CONFIG_DIR`` pointed at
    ``<tmp>/space/.navig`` and the cwd at ``<tmp>/space``, the walk skipped that dir and
    kept going — up to the source checkout's own ``core/.navig``, where a subprocess-driven
    test then wrote its ledger. ``None`` here resolves ``base_dir`` to ``config_dir()``,
    which for that layout is the same directory the old walk returned.
    """
    current = start or Path.cwd()
    global_dirs = _global_navig_dirs()
    while True:
        navig_dir = current / ".navig"
        try:
            if navig_dir.is_dir():
                try:
                    is_global = navig_dir.resolve() in global_dirs
                except OSError:
                    is_global = navig_dir in global_dirs
                if is_global:
                    if verbose:
                        _warn(f"Reached {navig_dir}: the global config dir is not a project")
                    return None
                if is_directory_accessible(navig_dir):
                    return current
                if verbose:
                    _warn(f"Found .navig at {navig_dir} but cannot access it (permission denied)")
        except (PermissionError, OSError) as exc:
            if verbose:
                _warn(f"Cannot check {navig_dir}: {exc}")

        parent = current.parent
        if parent == current:
            return None
        current = parent


def project_root() -> Path | None:
    """The project whose ``.navig/`` holds its local skills, blocks, prompts and NAVIG.md.

    :func:`find_app_root`, plus the one layout it answers ``None`` for on purpose:
    ``NAVIG_CONFIG_DIR=<project>/.navig`` with the cwd inside ``<project>``. There
    ``base_dir`` already resolves to that directory, but the project-local discoverers
    asked only ``find_app_root()`` and so dropped everything under it. The real
    ``~/.navig`` is still never a project.
    """
    root = find_app_root()
    if root is not None:
        return root
    try:
        cfg = config_dir().resolve()
        if cfg.name != ".navig" or cfg == (home_dir() / ".navig").resolve():
            return None
        Path.cwd().resolve().relative_to(cfg.parent)
    except (OSError, ValueError):
        return None
    return cfg.parent if cfg.is_dir() else None


def _warn(msg: str) -> None:
    """Emit a warning via console_helper, falling back to stderr."""
    try:
        from navig import console_helper as ch
        ch.warning(msg)
    except ImportError:
        sys.stderr.write(f"WARNING: {msg}\n")


def is_directory_accessible(directory: Path) -> bool:
    """Return ``True`` if *directory* exists and can be listed.

    This is a **read-only** check — it does not create the directory.
    Use :func:`ensure_dirs` or explicit ``mkdir`` calls to create directories.
    """
    try:
        if directory.is_dir():
            # A single next(iterdir()) is cheaper than list(iterdir()) for large dirs.
            next(directory.iterdir(), None)
            return True
    except (PermissionError, OSError) as exc:
        import logging as _logging
        _logging.getLogger(__name__).debug(
            "is_directory_accessible(%s) failed: %s", directory, exc
        )
    return False


# ── Shell helpers ─────────────────────────────────────────────────────────────


def shell_name() -> str:
    """Detect the user's interactive shell name."""
    if is_windows():
        return "powershell"

    shell = os.environ.get("SHELL", "")
    for name in ("zsh", "fish", "bash"):
        if name in shell:
            return name
    return "sh"


def shell_rc_path() -> Path | None:
    """Return the shell RC file path for PATH modifications, or ``None`` on Windows."""
    if is_windows():
        return None

    home = home_dir()
    return {
        "zsh": home / ".zshrc",
        "bash": home / ".bashrc",
        "fish": home / ".config" / "fish" / "config.fish",
    }.get(shell_name(), home / ".profile")


# ── System-service detection ──────────────────────────────────────────────────


def _is_system_service() -> bool:
    """Return ``True`` when NAVIG is running as a system (root) service."""
    if os.environ.get("NAVIG_SYSTEM_SERVICE") == "1":
        return True

    if is_unix():
        try:
            import pwd
            # The legacy system deploy runs as a SYSTEM account named navig. A PERSON named
            # navig (uid >= 1000, home under /home) is not a system install: treating it as one
            # moved their config to /etc/navig and the daemon crash-looped on a real Debian VM.
            entry = pwd.getpwuid(os.getuid())
            if entry.pw_name == "navig" and (
                entry.pw_uid < 1000 or not entry.pw_dir.startswith("/home/")
            ):
                return True
        except (ImportError, KeyError):
            pass

        # INVOCATION_ID is set by systemd for all services including user-level
        # ones, so we additionally check uid==0 to avoid redirecting user-level
        # daemon paths to /var/log/navig.
        if os.environ.get("INVOCATION_ID"):
            try:
                if os.getuid() == 0:
                    return True
            except AttributeError:
                pass  # Windows stub — never reached because of is_unix() guard

    return False


# ── Platform info bundle ──────────────────────────────────────────────────────


def platform_info() -> dict[str, Any]:
    """Return a full platform diagnostic bundle.

    Suitable for ``navig status``, crash reports, and support tickets.
    """
    import platform

    info: dict[str, Any] = {
        "os": current_os(),
        "os_version": platform.version(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "hostname": platform.node(),
        "is_system_service": _is_system_service(),
        "paths": {
            "config": str(config_dir()),
            "data": str(data_dir()),
            "logs": str(log_dir()),
            "cache": str(cache_dir()),
            "workspace": str(workspace_dir()),
            "stack": str(stack_dir()),
        },
        "shell": shell_name(),
    }

    if is_linux() or is_wsl():
        try:
            with open("/etc/os-release", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("PRETTY_NAME="):
                        info["distro"] = line.split("=", 1)[1].strip().strip('"')
                        break
        except FileNotFoundError:
            pass

    return info


# ── Directory bootstrap ───────────────────────────────────────────────────────


def ensure_dirs() -> None:
    """Create all standard NAVIG directories if they do not already exist."""
    for d in (config_dir(), data_dir(), log_dir(), cache_dir(), workspace_dir()):
        d.mkdir(parents=True, exist_ok=True)


# ── Dependency checks ─────────────────────────────────────────────────────────

# Seconds for the docker version-probe subprocess calls.
_DOCKER_PROBE_TIMEOUT: int = 5


def check_docker() -> dict[str, Any]:
    """Check Docker availability and return a status dict.

    Returns a dict with keys:
        ``available`` (bool), ``version`` (str | None),
        ``compose`` (bool), ``compose_version`` (str | None).
    """
    import subprocess as _sp

    result: dict[str, Any] = {
        "available": False,
        "version": None,
        "compose": False,
        "compose_version": None,
    }

    try:
        proc = _sp.run(
            ["docker", "--version"],
            capture_output=True,
            text=True,
            timeout=_DOCKER_PROBE_TIMEOUT,
        )
        if proc.returncode == 0:
            result["available"] = True
            ver_text = proc.stdout.strip()
            if "version" in ver_text.lower():
                result["version"] = (
                    ver_text.split("version")[-1].split(",")[0].strip()
                )
    except (FileNotFoundError, _sp.TimeoutExpired):
        pass

    if result["available"]:
        try:
            proc = _sp.run(
                ["docker", "compose", "version"],
                capture_output=True,
                text=True,
                timeout=_DOCKER_PROBE_TIMEOUT,
            )
            if proc.returncode == 0:
                result["compose"] = True
                result["compose_version"] = proc.stdout.strip()
        except (FileNotFoundError, _sp.TimeoutExpired):
            pass

    return result
