"""
NAVIG Main Entry Point

New modular entry point with plugin discovery and loading.
Maintains 100% backward compatibility with existing CLI commands.

Entry Points:
- main(): Called by 'navig' command (pyproject.toml)
- app: Typer app instance (for testing)

Plugin Loading:
1. Core commands from navig/cli.py are loaded first
2. Built-in plugins from navig/plugins/ are discovered
3. User plugins from ~/.navig/plugins/ are discovered
4. Project plugins from .navig/plugins/ are discovered
5. All enabled plugins with satisfied dependencies are registered
"""

import logging
import os
import sys
from pathlib import Path

from navig._shadow_root import repair_root

repair_root()  # before anything reads the root: a cwd `navig/` folder shadows it

from navig.platform import paths  # noqa: E402 — deliberately after the root repair

_log = logging.getLogger(__name__)


def _read_text_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def _fast_status_context() -> tuple[str, str]:
    active_host = os.environ.get("NAVIG_ACTIVE_HOST", "").strip()
    if not active_host:
        active_host = _read_text_file(paths.cache_dir() / "active_host.txt")
    if not active_host:
        active_host = "none"

    active_profile = os.environ.get("NAVIG_PROFILE", "").strip()
    if not active_profile:
        active_profile = _read_text_file(paths.config_dir() / "active_profile")
    if not active_profile:
        active_profile = "default"

    return active_host, active_profile


def _fast_rotating_tip() -> str:
    tips = [
        "Pro tip: Use 'navig host test' before remote run/db/file operations.",
        "What's new: 'navig help --schema' exposes machine-readable commands.",
        "Pro tip: Use '--plain' for scripts and '--json' for structured output.",
        "What's new: 'navig init --status' reports onboarding readiness.",
    ]
    try:
        import datetime as _dt
        idx = _dt.date.today().toordinal() % len(tips)
    except (ImportError, ValueError):
        idx = 0
    return tips[idx]


def _format_cmd(name: str, desc: str) -> str:
    return f"    {name:<13} {desc}"


def _fast_help_text(version: str) -> str:
    # Keep this ASCII-only so it works on Windows default consoles.
    hr = "-" * 66
    host, profile = _fast_status_context()
    return "\n".join(
        [
            hr,
            f"  NAVIG v{version}  |  host: {host}  |  profile: {profile}",
            hr,
            "  Server management from your terminal. Fast, scriptable, exact.",
            # Only canonical commands, described by what they do today. Compatibility
            # aliases (cert, key, port, proxy, dns, ...) still run but are not advertised:
            # listed here they promised features their target group does not have.
            # tests/cli/test_fast_help_output.py resolves every name and example below.
            "  CORE",
            _format_cmd("init", "First-run setup; status dashboard after"),
            _format_cmd("doctor", "Check this install and suggest fixes"),
            _format_cmd("config", "View or change settings"),
            _format_cmd("version", "Show version and build info"),
            _format_cmd("upgrade", "Upgrade NAVIG to the latest release"),
            _format_cmd("plugin", "Install and manage plugins"),
            "  WORKSPACE",
            _format_cmd("space", "Spaces: skills, plans and memory per project"),
            _format_cmd("profile", "Switch operating profile"),
            _format_cmd("status", "Active host, app, tunnel and daemon"),
            "  CONNECTIONS",
            _format_cmd("host", "Add, remove, switch, or list SSH hosts"),
            _format_cmd("tunnel", "Open and manage SSH tunnels"),
            _format_cmd("local", "This machine: info, ports, firewall, DNS"),
            "  APPS & SERVICES",
            _format_cmd("app", "Deploy, start, stop, or scale apps"),
            _format_cmd("service", "Run NAVIG as a background service"),
            _format_cmd("docker", "Build, run, and inspect containers"),
            _format_cmd("web", "Nginx/Apache sites, config test, reload"),
            _format_cmd("run", "Execute command on active host"),
            "  INFRASTRUCTURE",
            _format_cmd("backup", "Back up and export NAVIG configuration"),
            _format_cmd("db", "Query, dump, and restore databases"),
            _format_cmd("file", "Transfer and edit remote files"),
            _format_cmd("cron", "Schedule recurring jobs"),
            _format_cmd("flow", "Save and run multi-step workflows"),
            "  SECURITY",
            _format_cmd("vault", "Encrypted credentials and secrets"),
            "  MONITORING",
            _format_cmd("logs", "View service and container logs"),
            "  DEVELOPER",
            _format_cmd("script", "Create and run automation scripts"),
            _format_cmd("mcp", "MCP tool integrations"),
            _format_cmd("help", "Browse in-app help topics"),
            hr,
            "  EXAMPLES",
            "    navig host add web-01                  Add a new remote server",
            "    navig host use staging-01              Switch active host",
            "    navig run 'df -h'                      Check disk on active host",
            "    navig logs show nginx -n 200           Last 200 lines of a service",
            "    navig local ports                      Listening ports on this machine",
            "    navig db dump mydb -o predeploy.sql    Snapshot DB before deploy",
            hr,
            f"  {_fast_rotating_tip()}",
            "  navig <command> --help   |   navig help <topic>",
            hr,
        ]
    )


def _maybe_handle_fast_path(argv: list[str]) -> bool:
    """Handle ultra-fast invocations without importing the full CLI.

    We only intercept cases where Typer would show top-level help/version,
    not subcommand help (e.g. `navig host --help`).

    Returns True if handled.
    """
    args = [a for a in argv[1:] if a]
    from navig.cli.registration import extract_non_global_tokens

    command_tokens = extract_non_global_tokens(args)

    if not args:
        from navig import __version__

        sys.stdout.write(_fast_help_text(__version__) + "\n")
        return True

    # Global-only invocations (e.g. `navig --host prod`) or global-flag-prefixed
    # top-level help/version should stay on the ultra-fast path.
    if not command_tokens:
        from navig import __version__

        if any(flag in args for flag in {"--version", "-v"}):
            sys.stdout.write(__version__ + "\n")
            return True

        if "--schema" in args:
            return False

        # Includes explicit help flags and global-only no-command invocations.
        sys.stdout.write(_fast_help_text(__version__) + "\n")
        return True

    if len(args) == 1 and args[0] in {"--help", "-h"}:
        from navig import __version__

        sys.stdout.write(_fast_help_text(__version__) + "\n")
        return True

    # `navig help` with no topic → same as `navig --help`
    if len(args) == 1 and args[0] == "help":
        from navig import __version__

        sys.stdout.write(_fast_help_text(__version__) + "\n")
        return True

    if len(args) == 1 and args[0] in {"--version", "-v"}:
        from navig import __version__

        sys.stdout.write(__version__ + "\n")
        return True

    # `navig start` is the documented quick launcher (gateway + bot — HANDBOOK,
    # INSTALL_GUIDE, TELEGRAM). It used to be intercepted HERE and opened the
    # dashboard instead, so the registered `start` command was unreachable while
    # every doc and `navig status` told users to run it. Only the old dashboard
    # flags (`--fast`, `--simple`), which `start` itself never accepted, still
    # route to the dashboard — with a pointer to its real name.
    if command_tokens and command_tokens[0] == "start":
        # Read the RAW args: extract_non_global_tokens() drops every flag, so these two
        # never reached the old handler either (`--simple` silently ran the live view).
        legacy = [a for a in args if a in ("--fast", "--simple")]
        if legacy:
            return _handle_start_command(legacy)

    return False


def _handle_start_command(extra_args: list[str]) -> bool:
    """Legacy `navig start --fast|--simple` → the dashboard (now `navig dashboard`)."""
    try:
        from navig.commands.dashboard import run_dashboard, run_dashboard_simple
    except Exception as exc:
        _log.debug("Dashboard unavailable: %s — falling back to full CLI", exc)
        return False

    sys.stderr.write(
        "note: the dashboard is `navig dashboard`; `navig start` starts the gateway + bot.\n"
    )
    if "--simple" in extra_args:
        run_dashboard_simple()
    else:
        run_dashboard(skip_boot="--fast" in extra_args)
    return True


def _has_help_page(topic: str) -> bool:
    """Return True when a rich in-app help page (``navig/help/<topic>.md``) exists.

    Used by :func:`_normalize_help_compat_args` to keep ``navig help <topic>``
    on the in-app help command (which renders the markdown guide) instead of
    rewriting it to ``navig <topic> --help``.

    ``index`` is excluded on purpose: ``index.md`` is the bare-``navig help``
    landing page, not a guide for the ``navig index`` command — the rewrite to
    ``navig index --help`` must keep winning there.
    """
    name = topic.strip().lower()
    if not name or name in {"index", "readme"}:
        return False
    # Only plain topic tokens may touch the filesystem (no path separators).
    if not all(ch.isalnum() or ch in "-_" for ch in name):
        return False
    return (Path(__file__).resolve().parent / "help" / f"{name}.md").is_file()


def _normalize_help_compat_args(argv: list[str]) -> list[str]:
    """Normalize legacy help forms to canonical ``--help``.

    Compatibility rules (best-effort):
    - ``navig <path> help`` -> ``navig <path> --help``
    - ``navig <path> -h``   -> ``navig <path> --help`` (only when ``-h`` is trailing)
    - ``navig help <cmd>``  -> ``navig <cmd> --help``   (leading help rewrite,
      ONLY when no ``navig/help/<cmd>.md`` guide exists — see
      :func:`_has_help_page`; topics with a guide stay on ``navig help``)

    We intentionally do not rewrite top-level ``navig help`` or ``navig -h``.
    """

    if len(argv) <= 2:
        return argv

    from navig.cli.registration import extract_non_global_tokens

    args = argv[1:]
    non_global_tokens = extract_non_global_tokens(args)
    if not non_global_tokens:
        return argv

    value_flags = {"--host", "-h", "--app", "-p"}
    global_flags = {
        "--host",
        "-h",
        "--app",
        "-p",
        "--verbose",
        "--quiet",
        "-q",
        "--dry-run",
        "--yes",
        "-y",
        "--confirm",
        "-c",
        "--raw",
        "--json",
        "--debug-log",
        "--no-cache",
        "--version",
        "-v",
        "--help",
    }

    non_global_positions: list[int] = []
    skip_next = False
    for idx, token in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if token in value_flags:
            skip_next = True
            continue
        if token in global_flags or token.startswith("--"):
            continue
        non_global_positions.append(idx)

    if non_global_tokens[0] == "help" and len(non_global_tokens) == 1:
        return argv

    # Leading help: `navig help db` → `navig db --help`
    # …EXCEPT when a rich in-app guide exists (navig/help/<topic>.md): those
    # route to the `help` command so the markdown page renders instead of
    # Typer's flag dump. Topics without a page keep the legacy rewrite, so
    # `navig <cmd> --help` behaviour is unchanged for every other command.
    if non_global_tokens[0] == "help" and len(non_global_tokens) >= 2:
        if len(non_global_tokens) == 2 and _has_help_page(non_global_tokens[1]):
            # Root-only globals after `help` (`navig help db --host prod`) would be
            # parsed as options of the `help` command, which rejects them: move them
            # (with their values) before `help`. The help command's own flags stay.
            help_own_flags = {"--plain", "--json", "--raw", "--schema", "--help"}
            moved: list[str] = []
            kept: list[str] = []
            seen_help = False
            idx = 0
            while idx < len(args):
                token = args[idx]
                if token == "help" and not seen_help:
                    seen_help = True
                    kept.append(token)
                elif token in value_flags and idx + 1 < len(args):
                    moved.extend(args[idx : idx + 2])
                    idx += 1
                elif token in global_flags and (not seen_help or token not in help_own_flags):
                    moved.append(token)
                else:
                    kept.append(token)
                idx += 1
            return [argv[0], *moved, *kept]
        normalized = list(argv)
        help_arg_index = 1 + non_global_positions[0]
        del normalized[help_arg_index]
        normalized.append("--help")
        return normalized

    # Legacy alias: `navig memory list` -> `navig memory sessions`
    if len(non_global_tokens) >= 2 and non_global_tokens[0] == "memory" and non_global_tokens[1] == "list":
        rewritten = list(argv)
        list_arg_index = 1 + non_global_positions[1]
        rewritten[list_arg_index] = "sessions"
        args = rewritten[1:]
        argv = rewritten

    if "--help" in args:
        return argv

    normalized = list(argv)

    if non_global_tokens[-1] == "help":
        help_arg_index = 1 + non_global_positions[-1]
        normalized[help_arg_index] = "--help"
        return normalized

    if args[-1] == "-h" and args[0] != "-h":
        normalized[-1] = "--help"
        return normalized

    return argv


def _ledger_exit_code(exc: SystemExit) -> object | None:
    """The exit code the operation ledger should see for *exc*.

    Click/Typer turn a cancelled prompt (Ctrl-C at ``click.prompt``/``confirm``, or a
    declined ``confirm(abort=True)``) into ``click.Abort``, which standalone mode
    reports as ``sys.exit(1)`` — raised INSIDE ``except click.Abort``, so the Abort is
    the SystemExit's ``__context__``. That is a cancel, not a failure: report 130
    (CANCELLED) so ``skill distill`` does not mine it as a pitfall. An Abort caused by
    EOF (no stdin for a prompt) stays a failure. The process still exits with
    ``exc.code``.
    """
    ctx = exc.__context__
    if ctx is not None and exc.code == 1:
        try:
            # NOT `import click`: Typer 0.27 vendors click and installs no `click` package,
            # so a fresh install fails this import outright (guarded tree-wide). The
            # sanctioned resolver is navig.core.click_compat — see cli/__init__.py.
            from navig.core.click_compat import abort_class  # noqa: PLC0415

            if isinstance(ctx, abort_class()) and not isinstance(ctx.__context__, EOFError):
                return 130
        except ImportError:  # pragma: no cover — click_compat resolves on a fresh install
            pass
    return exc.code


def _note_terminal_exit_code(code: object | None) -> None:
    """Report the process's terminal exit code to the operation ledger.

    The atexit operation-completion handler cannot see the exit code itself
    (``sys.exc_info()`` is empty during interpreter shutdown), so main() — the
    single point every invocation exits through — hands it over here first.
    Wrapped so a recording hiccup can NEVER change the real process exit code.
    """
    try:
        from navig.cli.middleware import note_exit_code

        note_exit_code(code)
    except Exception as exc:  # noqa: BLE001 — recording must never mask the exit
        _log.debug("note_exit_code failed: %s", exc)


def _get_console():
    """Lazy-create a Rich console for error output."""
    try:
        from rich.console import Console

        return Console(stderr=True)
    except Exception as e:
        import logging as _logging

        _logging.getLogger(__name__).warning(
            "Failed to initialize rich console: %s", e, exc_info=True
        )
        return None


def _eprint(message: str) -> None:
    """Best-effort stderr output without assuming Rich is available."""
    console = _get_console()
    if console is not None:
        console.print(message)
    else:
        sys.stderr.write(str(message) + "\n")


def _run_startup_migrations() -> None:
    """Run one-time workspace migrations and guard against stale registrations.

    Safe to call on every invocation — both helpers are idempotent.
    Failures are logged at DEBUG level and never crash the CLI.
    """
    try:
        from navig.migrations.workspace_to_spaces import (
            ensure_no_stale_spaces_registration,
            migrate_workspace_to_spaces,
        )
        from navig.platform.paths import config_dir

        # The migration root is the CONFIGURED navig dir, not the real home. It rewrites
        # `<root>/config.yaml` and `<root>/cache/active_space.txt` and moves
        # `<root>/workspace` into `<root>/spaces/…` — all config-dir-scoped files, so the
        # legacy layout this migrates lived at `<config_dir>/workspace`, never literally at
        # `~/.navig/workspace`. Hardcoding the home split the migration in two: the payload
        # moved into `~/.navig/spaces/default/`, while `_ensure_default_space()` (called
        # inside the same function) scaffolded `config_dir()/spaces/default/`. It also
        # CREATED `~/.navig/{config.yaml,cache/}` on machines that use a different dir and
        # had no `~/.navig` at all. `config_dir()` IS `~/.navig` by default, so the default
        # install is byte-for-byte unchanged.
        migrate_workspace_to_spaces(config_dir(), notify=lambda _m: None)
        ensure_no_stale_spaces_registration()
    except Exception as exc:  # never crash main on migration failure
        import logging as _logging

        _logging.getLogger(__name__).debug("Startup migration skipped: %s", exc)


def _check_first_run() -> None:
    """Trigger onboarding on first run if ~/.navig/onboarding.json is absent.

    Safe to call on every invocation — returns immediately if already done.
    Non-TTY environments (CI, scripts) auto-skip interactive Phase 2 steps
    via _tty_check() guards already built into each Phase 2 step.

    Output contract: stdout belongs to the OUTPUT of the command about to
    dispatch; the wizard is pre-command narration, so everything it prints is
    routed to stderr. Terminals still show it; pipes and ``--json`` consumers
    stay clean. (``--json`` invocations additionally skip onboarding entirely
    — see should_auto_run_onboarding.)

    Opt-out: set NAVIG_SKIP_ONBOARDING=1 in the environment.
    """
    try:
        import contextlib

        from navig.onboarding.runner import (
            run_engine_onboarding,
            should_auto_run_onboarding,
        )

        if not should_auto_run_onboarding(sys.argv):
            return

        # One seam covers every write site: Rich consoles (console_helper's
        # global one included) resolve sys.stdout at print time, so the
        # banner, per-step progress, step output, and the verification
        # dashboard all land on stderr. stdin is untouched — interactive
        # prompts still work. Explicit `navig onboard` / `navig init` are NOT
        # wrapped: there the wizard IS the command's output.
        with contextlib.redirect_stdout(sys.stderr):
            run_engine_onboarding(
                show_banner=True,
                respect_skip_env=True,
                skip_if_configured=True,
                # Someone's very first command: essentials + recommended only;
                # optional integrations are listed under "Add later".
                include_optional=False,
            )
    except Exception as exc:  # never crash main on onboarding failure
        _eprint(f"[dim]First-run setup skipped: {exc}[/dim]")


# Track plugin state for status command
_loaded_plugins: list[str] = []
_failed_plugins: list[dict[str, str]] = []

# ---------------------------------------------------------------------------
# Single source of truth for all built-in (plugin-free) command names.
# Rules:
#   • Every command listed here skips plugin loading on startup (saves one
#     plugin-discovery pass — UNMEASURED; the "~110 ms" this used to quote had
#     no recorded benchmark, and the sub-50 ms claim next to it measured 80-90).
#   • _suggest_did_you_mean() adds "plugin" and "help" on top of this set.
# When you add a new built-in command, add it ONCE here.
# ---------------------------------------------------------------------------
_BUILTIN_COMMANDS: frozenset[str] = frozenset({
    "host", "h",
    "app", "a",
    "run", "r",
    "db", "database",
    "file", "f",
    "docker",
    "tunnel", "t",
    "web",
    "backup",
    "config",
    "status",
    "version",
    "log", "l", "logs",
    "local",
    "mcp",
    "profile",
    "index",
    "skills", "skill",
    "flow",
    "wiki",
    "scaffold",
    "migrate",
    "server-template",
    "bridge",
    "copilot",
    "inbox",
    "sync",
    "agent", "agents",
    "service",
    "stack",
    "tray",
    "formation",
    "council",
    "auto",
    "evolve",
    "script",
    "calendar",
    "mode",
    "email",
    "voice",
    "crash",
    "telegram", "tg",
    "matrix", "mx",
    "store",
    "vault",
    "flux", "fx",
    "cortex",
    "desktop",
    "net",
    "server", "s",
    "links",
    "kg", "knowledge",
    "webhook", "webhooks",
    "cron",
    "doctor",
    "prompts",
    "presets", "preset",
    "browser",
    "import",
    "dispatch",
    "contacts", "ct",
    "paths",
    "radar",
    "watch",
    "mesh",
    "debug",
    "memory",
    "spaces",
    "telemetry",
    "wut", "eval",
    "webdash",
    "snapshot", "replay",
    "cloud",
    "repo",
    "benchmark",
    "finance",
    "work",
    "origin",
    "user",
    "node",
    "boot",
    "space",
    "blueprint",
    "deck",
    "os",
    "portable",
    "move",
    "system",
    "mount",
    "update",
    "proactive",
    "plugin", "plugins",
    "hub", "connections",
})


def load_plugins_into_app(app) -> None:
    """
    Discover and load all available plugins into the Typer app.

    Args:
        app: Main Typer app instance to register plugins into
    """
    global _loaded_plugins, _failed_plugins

    try:
        from navig.plugins import get_plugin_manager

        manager = get_plugin_manager()

        # Discover all plugins
        manager.discover_plugins()

        # Load all enabled plugins
        _loaded_plugins, _failed_plugins = manager.load_all_plugins(silent=False)

        # Register loaded plugins as sub-commands
        for name, plugin_app in manager.get_loaded_apps().items():
            try:
                app.add_typer(plugin_app, name=name)
            except Exception as e:
                _failed_plugins.append(
                    {"name": name, "reason": f"Failed to register: {e}"}
                )

    except Exception as e:
        # Plugin system failure should not break NAVIG
        _eprint(f"[yellow]⚠ Plugin system error: {e}[/yellow]")


def _should_skip_plugin_loading(argv: list[str]) -> bool:
    """Return True when plugin loading should be skipped for fast startup.

    We skip plugin discovery for commands that only need core CLI wiring:
    - no args (shows compact help)
    - --help / --version
    - navig help (in-app help)
    - core built-in commands that never need plugins

    This keeps cold start fast while preserving full functionality for
    real operational commands.
    """
    from navig.cli.registration import extract_non_global_tokens

    raw_args = [a for a in argv[1:] if a]  # strip program name
    args = extract_non_global_tokens(raw_args)

    if not args:
        return True

    if len(args) == 1 and args[0] in {"--help", "--version"}:
        return True

    # In-app help command (with or without topic).
    if args and args[0] == "help":
        return True

    # Core built-in commands that never use plugins.
    # Skipping plugins saves ~110ms on these hot paths.
    # (`plugin` management is itself built-in now — commands/plugin.py.)
    if args[0] in _BUILTIN_COMMANDS:
        return True

    # Check plugin cache for known plugin commands (best-effort speedup).
    # Never short-circuit unknown commands here: stale cache can otherwise
    # hide valid plugin commands after install/rename and cause false negatives.
    try:
        import json

        # Path is imported at module level; no redundant import needed here.
        cache_file = paths.data_dir() / "plugins_cache.json"
        if cache_file.exists():
            with open(cache_file, encoding="utf-8") as f:
                cached_data = json.load(f)
            plugins = cached_data.get("plugins", {})
            cached_names = set(plugins.keys())
            for plugin_data in plugins.values():
                plugin_name = plugin_data.get("name")
                if isinstance(plugin_name, str) and plugin_name:
                    cached_names.add(plugin_name)

                plugin_path = plugin_data.get("path")
                if isinstance(plugin_path, str) and plugin_path:
                    # Path is imported at module top level; no re-import needed.
                    cached_names.add(Path(plugin_path).name)

            if args[0] in cached_names:
                return False
    except json.JSONDecodeError:
        # P1-6: Corrupted plugin cache — log a warning instead of silently ignoring
        import logging as _logging

        _logging.getLogger(__name__).warning(
            "Plugin cache corrupted at %s — skipping cache check",
            cache_file,
        )
    except Exception as e:
        import logging as _logging

        _logging.getLogger(__name__).debug(
            "Plugin check exception: %s", e, exc_info=True
        )

    return False



# Files whose *innermost* frame means "this exception came from writing to a console".
# Only the raise site counts: every command's traceback contains click/typer main/invoke
# frames, so matching ANY frame silently swallowed real command I/O errors (a dead child
# pipe's EPIPE, a closed fd, a device EINVAL) that used to file a crash report.
_DEAD_OUTPUT_SITES = (
    "rich/_win32_console.py",
    "rich/_windows_renderer.py",
    "rich/console.py",
    "click/utils.py",
    "click/_winconsole.py",
    "click/_compat.py",
    "typer/rich_utils.py",
)


def _is_dead_output_error(exc: BaseException) -> bool:
    """True when an ``OSError`` came from a console/pipe that is gone, not from NAVIG.

    Two real shapes were measured on 2026-10-22, both ``OSError: [Errno 22]``:

    * rich's legacy Win32 renderer flushes through ``WriteConsoleW``
      (``rich/_win32_console.py``, ``_windows_renderer.py``, ``rich/console.py``);
    * ``click.utils.echo`` writes straight to ``sys.stdout`` — that is how
      ``navig run --help`` / ``navig secret --help`` still died after the rich guard,
      because click never touches rich.

    The decision uses only the INNERMOST frame (the raise site): every command's
    traceback contains click/typer frames, so matching anywhere would swallow genuine
    command I/O errors. A NAMED file failing with the same errno is real file I/O and
    keeps its crash report — console writes carry no filename.
    """
    import errno as _errno

    if not isinstance(exc, OSError) or exc.errno not in {_errno.EINVAL, _errno.EPIPE, _errno.EBADF}:
        return False
    if exc.filename:  # a named path failed → real file I/O, not a dead console
        return False

    tb = exc.__traceback__
    if tb is None:
        return False
    while tb.tb_next is not None:  # walk to the raise site
        tb = tb.tb_next
    filename = tb.tb_frame.f_code.co_filename.replace("\\", "/")
    return filename.endswith(_DEAD_OUTPUT_SITES)


def _debug_requested() -> bool:
    """``--debug`` / ``NAVIG_DEBUG=1`` must always see the real traceback and dump."""
    import os as _os

    return _os.environ.get("NAVIG_DEBUG", "0") == "1" or "--debug" in sys.argv


class _DeadOutputTolerantStream:
    """Wrap a text stream so a vanished console/pipe cannot raise on write/flush/exit.

    Even with rich's writes contained, CPython flushes ``sys.stdout`` during interpreter
    shutdown; on a pipe whose reader closed that raises ``OSError: [Errno 22]``, prints
    "Exception ignored in: <_io.TextIOWrapper ...>" and turns a successful command into
    ``exit 120``. Forwarding everything through this proxy keeps the exit code honest.
    """

    def __init__(self, stream):  # noqa: ANN001
        self._stream = stream

    def write(self, data):  # noqa: ANN001, ANN201
        try:
            return self._stream.write(data)
        except (OSError, ValueError):
            return len(data) if isinstance(data, str) else 0

    def flush(self) -> None:
        try:
            self._stream.flush()
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        try:
            self._stream.close()
        except (OSError, ValueError):
            pass

    def isatty(self) -> bool:
        try:
            return bool(self._stream.isatty())
        except (OSError, ValueError):
            return False

    def fileno(self) -> int:  # may legitimately raise for StringIO-like streams
        return self._stream.fileno()

    def writable(self) -> bool:
        return True

    def __getattr__(self, name):  # noqa: ANN001, ANN201
        return getattr(self._stream, name)


def _install_dead_output_guard() -> None:
    """Route the process streams through ``_DeadOutputTolerantStream`` once."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None or isinstance(stream, _DeadOutputTolerantStream):
            continue
        try:
            setattr(sys, name, _DeadOutputTolerantStream(stream))
        except Exception:  # noqa: BLE001 — never block the CLI over output plumbing
            continue


def _silence_dead_output() -> None:
    """Point fd 1/2 at the null device so interpreter shutdown cannot raise again.

    Python flushes ``sys.stdout`` while tearing down; on a pipe whose reader is gone that
    raises a second ``OSError`` and turns a clean exit into ``exit 120``
    ("Exception ignored in: <_io.TextIOWrapper ...>"). Best effort — never raises.
    """
    import os as _os

    for fd in (1, 2):
        try:
            null_fd = _os.open(_os.devnull, _os.O_WRONLY)
            _os.dup2(null_fd, fd)
            _os.close(null_fd)
        except (OSError, ValueError):
            continue


def main() -> None:
    """
    NAVIG CLI entry point.

    1. Import and use the existing CLI app from navig.cli
    2. Discover and load plugins
    3. Add plugin management commands
    4. Run the CLI
    """
    # On Windows the console may use a legacy code page (e.g. cp1251) that
    # cannot encode emoji used in NAVIG's output.  Reconfigure stdout/stderr
    # to UTF-8 so rich output and gateway banners render correctly.
    if sys.platform == "win32":
        for _stream in (sys.stdout, sys.stderr):
            if hasattr(_stream, "reconfigure"):
                try:
                    _stream.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass

    # CONTAIN the dead-output failure class before anything prints. rich's legacy Win32
    # renderer raises OSError [Errno 22] when the console handle is a pipe whose reader
    # is gone, and typer builds its OWN Console for --help/echo — the console_helper
    # singleton alone missed those. One class-level guard covers every console.
    try:
        from navig import console_helper as _ch

        _ch.harden_console_writes()
    except Exception:  # noqa: BLE001 — output hardening must never block the CLI
        pass

    _install_dead_output_guard()

    try:
        # Compatibility normalization for legacy help syntaxes.
        sys.argv = _normalize_help_compat_args(sys.argv)

        # Fast-path: handle --version / -v / --help / bare invocation WITHOUT
        # importing config (pyyaml + the core.* managers) or the full CLI. This keeps
        # `navig help` / `navig --version` off the config and subsystem paths, and loads
        # none of the command modules. It does NOT make them free: it reaches into
        # navig.cli.registration, which executes navig/cli/__init__.py and its eager
        # `import typer` — measured at 80 ms best / 90 ms median in-process for
        # `navig help` (quiet machine, 2026-10-13). An earlier "sub-50ms" note here was
        # wrong; see docs/architecture.md.
        # Must run BEFORE first-run onboarding so these flags always work
        # on a fresh install on every platform.
        if _maybe_handle_fast_path(sys.argv):
            return

        # `navig gateway start` is launched as `pythonw.exe -m navig gateway start` — a
        # GUI-subsystem process with NO console. A console child spawned from there cannot
        # inherit one, so Windows gives it a brand-new console that flashes on screen.
        # This is a no-op for an ordinary CLI run (the process HAS a console, children
        # inherit the operator's terminal), so one guarded call covers every launcher.
        # Placed after the fast path so `navig help` / `--version` stay on the <50ms route.
        try:
            from navig.platform.process import install_windowless_spawn_default

            install_windowless_spawn_default()
        except Exception:  # noqa: BLE001 — cosmetic; never block a command
            pass

        # Past the fast-path this is a real command, so now pull in config +
        # crash handling. Deferred on purpose: everything below is the heaviest
        # thing on the help/version path, and the fast-path above needs none of
        # it — importing it eagerly would tax every `navig help` invocation.
        from navig.config import reset_config_manager, set_config_cache_bypass
        from navig.core.crash_handler import crash_handler

        # Check for debug flag early to configure handler
        if "--debug" in sys.argv:
            crash_handler.enable_debug()
            # We don't remove it from argv so Typer can still see it if needed,
            # but usually Typer handles its own parsing.

        no_cache_requested = "--no-cache" in sys.argv
        set_config_cache_bypass(no_cache_requested)
        if no_cache_requested:
            reset_config_manager()

        # First-run onboarding — fires when ~/.navig/onboarding.json is absent.
        # Runs after the fast-path so that -v / --version / --help are never
        # blocked by the onboarding wizard (macOS and other platforms included).
        _check_first_run()

        # One-time workspace→spaces migration and stale-registration guard.
        # Both helpers are idempotent; failures are swallowed at DEBUG level.
        _run_startup_migrations()

        # Bind the process cwd to the active workshop (CLI only): the active
        # space *is* the working directory, so an agent's relative file/shell
        # ops land inside the space — not wherever the CLI was launched. The
        # daemon must NEVER chdir — it is long-lived and the operator can switch the
        # active space under it, so its tools resolve the space per call instead.
        try:
            import os as _os  # noqa: PLC0415
            from pathlib import Path as _Path  # noqa: PLC0415

            if not any(tok in ("gateway", "daemon") for tok in sys.argv[1:3]):
                from navig.spaces.active import get_active_working_dir  # noqa: PLC0415

                # Remember where the user actually invoked the CLI (before we chdir
                # to the active space) so directory-aware commands like `navig menu`
                # can operate on the folder the user is standing in, not the space.
                _os.environ["NAVIG_INVOCATION_CWD"] = str(_Path.cwd())

                _wd = get_active_working_dir()
                if _wd and _wd.is_dir() and _wd.resolve() != _Path.cwd().resolve():
                    _os.chdir(_wd)
        except Exception:  # noqa: BLE001
            pass  # best-effort; never block the CLI

        # Import the existing CLI app (maintains all current functionality)
        from navig.cli import _register_external_commands, app

        # Register all external command sub-apps (deferred from module load)
        _register_external_commands()

        skip_plugins = _should_skip_plugin_loading(sys.argv)

        # Load plugins only when necessary (fast-path for help/version).
        # Plugin MANAGEMENT (`navig plugin …`) is a normal external command now
        # (commands/plugin.py via _EXTERNAL_CMD_MAP) — no discovery needed for it.
        if not skip_plugins:
            load_plugins_into_app(app)

        # Run the CLI. On Windows, Click glob-expands every argument itself and a long
        # one (JS for `cdp eval`) could crash it — expand safely here and switch Click's
        # own pass off (navig/platform/cli_args.py).
        from navig.platform.cli_args import cli_args

        app(args=cli_args(), windows_expand_args=False)

    except KeyboardInterrupt:
        # Record the cancel for the operation ledger BEFORE the process exits —
        # atexit can't observe the exit code itself (see middleware.note_exit_code).
        _note_terminal_exit_code(130)
        _eprint("\n[dim]Interrupted[/dim]")
        sys.exit(130)
    except SystemExit as e:
        # The one chokepoint every real command leaves through — success is
        # SystemExit(0), typer.Exit(n)/usage errors are SystemExit(n). Report it
        # to the ledger before re-raising so the atexit completer records the
        # truthful status (a non-zero exit is NOT a success).
        _note_terminal_exit_code(_ledger_exit_code(e))
        # Catch Typer/Click parsing errors that indicate PowerShell mangled the input
        if e.code != 0 and len(sys.argv) >= 2:
            _handle_powershell_parsing_error(sys.argv)
        # Unknown command: (1) a plugin may provide it → suggest + one-key
        # activate; (2) otherwise "did you mean" for misspellings.
        # Click exits 2 for EVERY usage error — including a bad flag on a real,
        # registered command — so only suggest when the command itself is
        # unknown (never registered on the app), else `navig github --badflag`
        # would masquerade as a missing-plugin hint.
        if e.code == 2 and len(sys.argv) >= 2:
            from navig.cli.registration import extract_non_global_tokens

            command_tokens = extract_non_global_tokens(sys.argv[1:])
            # `app` is imported inside the try above — unbound if we exited
            # before that import, hence locals() rather than a bare name.
            cli_app = locals().get("app")
            if command_tokens and not _is_registered_command(cli_app, command_tokens[0]):
                handled = False
                try:
                    from navig.cli.providers import suggest_provider

                    handled = suggest_provider(command_tokens[0], sys.argv)
                except SystemExit:
                    raise  # re-run of the activated command — propagate its code
                except Exception:  # noqa: BLE001 — suggestion must never mask exit
                    handled = False
                if not handled:
                    _suggest_did_you_mean(command_tokens[0])
            elif command_tokens:
                # A REGISTERED command that still failed usage — the one shape
                # worth a hint is a transposed `<command> <group>` (`navig init
                # space`); everything else here is a genuine bad flag/argument.
                try:
                    if not _has_command_option(sys.argv[1:]):
                        _suggest_transposed_command(cli_app, command_tokens)
                except Exception as _te:  # noqa: BLE001 — never mask the exit
                    _log.debug("transposed-command suggestion failed: %s", _te)
        raise
    except Exception as e:
        # A dead output handle is not a NAVIG bug: the command may have done its work and
        # only failed to print. Filing a crash report and printing a banner into the same
        # dead stream is noise — exit quietly. (Ten crash dumps on 2026-10-22 came from
        # exactly this, and three classes still reached here before this guard.)
        if _is_dead_output_error(e) and not _debug_requested():
            _note_terminal_exit_code(1)
            _silence_dead_output()
            sys.exit(1)

        # A missing optional plugin is a CONFIGURATION state, not a bug — routing it
        # to the crash handler filed a crash report (and dumped a traceback) for what
        # only needs one install line. Resolved HERE rather than as an `except
        # PluginRequired` clause on purpose: that would need a module-level import of
        # navig.plugins, whose package __init__ pulls in console_helper → rich, on
        # every single `navig` invocation. This path only runs once we're already
        # crashing, so the import cost is free.
        from navig.plugins.require import PluginRequired

        if isinstance(e, PluginRequired):
            _note_terminal_exit_code(2)
            _eprint(f"[red]✗[/red] {e}")
            _eprint(f"  [dim]Install it:[/dim]  {e.hint}")
            sys.exit(2)

        # Use our robust crash handler (it calls sys.exit(1)).
        _note_terminal_exit_code(1)
        from navig.core.crash_handler import crash_handler

        crash_handler.handle_exception(e)


def _subgroup_named(node, name: str):
    """The sub-Typer registered on *node* under *name*, or None."""
    for group in getattr(node, "registered_groups", None) or []:
        if group.name == name:
            return group.typer_instance
    return None


def _has_command_named(node, name: str) -> bool:
    """True if a plain command (not a group) named *name* is registered on *node*."""
    for cmd in getattr(node, "registered_commands", None) or []:
        cmd_name = cmd.name or (
            cmd.callback.__name__.replace("_", "-") if cmd.callback else ""
        )
        if cmd_name == name:
            return True
    return False


def _is_registered_command(app, name: str) -> bool:
    """True if *name* is a command/group actually registered on the typer app.

    Used to tell "unknown command" (suggest a provider) apart from "usage error
    inside a known command" (click exits 2 for both).
    """
    if app is None:
        return False
    try:
        return _subgroup_named(app, name) is not None or _has_command_named(app, name)
    except Exception:  # noqa: BLE001 — never break exit handling over a lookup
        return False


def _resolves_as_command_path(app, tokens: list[str]) -> bool:
    """True if ``navig <tokens…>`` names a real ``<group…> <command>`` path.

    Walks the registered typer structure (the cheap half of
    ``typer.main.get_command``) rather than building the click command tree —
    this only runs on an invocation that has already failed, but it should still
    cost nothing noticeable. Every token but the last must be a GROUP; the last
    must be a command in the innermost one.
    """
    if app is None or not tokens:
        return False
    try:
        node = app
        for token in tokens[:-1]:
            node = _subgroup_named(node, token)
            if node is None:
                return False
        return _has_command_named(node, tokens[-1])
    except Exception:  # noqa: BLE001 — never break exit handling over a lookup
        return False


def _has_command_option(args: list[str]) -> bool:
    """True when *args* carry an option that is not a global navig flag.

    Such a usage failure may be the option's own fault (`navig run flow --bad`), and
    ``extract_non_global_tokens`` has already dropped it, so no transposition hint
    can be trusted.
    """
    from navig.cli.registration import _GLOBAL_FLAGS, _VALUE_CONSUMING_GLOBAL_FLAGS

    known = set(_GLOBAL_FLAGS) | set(_VALUE_CONSUMING_GLOBAL_FLAGS)
    for arg in args:
        if arg == "--":
            break
        if len(arg) > 1 and arg.startswith("-") and arg.split("=", 1)[0] not in known:
            return True
    return False


def _suggest_transposed_command(app, tokens: list[str]) -> bool:
    """``navig init space`` → *Did you mean: navig space init*.

    The one usage error `_suggest_did_you_mean` structurally cannot see: the first
    token IS a registered command, so the "unknown command" branch is skipped by
    design (it must not fire on ``navig github --badflag``). This branch is
    narrower still — it fires only when the operator's own order FAILED and the
    two leading tokens, swapped, name a real ``<group> <command>`` path. A flag
    is never transposed, so a bad option on a real command can never produce a
    hint. Trailing POSITIONAL tokens are carried across (``navig init space foo``
    → ``navig space init foo``). The caller skips this when the invocation carried a
    non-global option (see ``_has_command_option``).

    Returns True when a hint was printed.
    """
    if len(tokens) < 2 or tokens[0].startswith("-") or tokens[1].startswith("-"):
        return False
    swapped = [tokens[1], tokens[0]]
    if not _resolves_as_command_path(app, swapped):
        # External groups are registered lazily from argv, and argv named the
        # WRONG group — so `space` is not on the app yet. Register just that
        # candidate (one module import) and look again.
        from navig.cli.registration import ensure_group_registered

        if not ensure_group_registered(app, swapped[0]):
            return False
        if not _resolves_as_command_path(app, swapped):
            return False
    _eprint("\n[yellow]Did you mean?[/yellow]")
    _eprint(f"  navig {' '.join(swapped + tokens[2:])}")
    return True


def _suggest_did_you_mean(unknown: str) -> None:
    """Print 'Did you mean?' suggestions for misspelled top-level commands."""
    # _BUILTIN_COMMANDS is the authoritative set; add non-plugin meta-commands here.
    _KNOWN_COMMANDS = _BUILTIN_COMMANDS | {"plugin", "help"}
    try:
        from navig.cli.recovery import did_you_mean

        suggestions = did_you_mean(unknown, list(_KNOWN_COMMANDS))
        if suggestions:
            _eprint("\n[yellow]Did you mean?[/yellow]")
            for s in suggestions[:3]:
                _eprint(f"  navig {s}")
    except Exception as _e:
        _log.debug("did-you-mean suggestion failed: %s", _e)


def _handle_powershell_parsing_error(argv: list[str]) -> None:
    """Detect if PowerShell mangled the command and provide helpful guidance.

    This catches errors BEFORE navig even parses the command, when PowerShell
    breaks the arguments due to special characters.
    """
    import os

    from navig.cli.registration import extract_non_global_tokens

    # Only help if this looks like a 'navig run' command
    _ps_cmd_tokens = extract_non_global_tokens(argv[1:])
    if not _ps_cmd_tokens or _ps_cmd_tokens[0] not in ["run", "r"]:
        return

    # Detect PowerShell environment
    is_powershell = False
    if sys.platform == "win32":
        is_powershell = True
        if os.environ.get("PROMPT"):
            is_powershell = False
    elif "powershell" in os.environ.get("TERM_PROGRAM", "").lower():
        is_powershell = True

    if not is_powershell:
        return

    # Join the arguments that were passed TO the run command.
    # Use _ps_cmd_tokens[1:] (already global-flag-stripped) rather than the
    # raw argv[2:], which would include global flag *values* (e.g. the hostname
    # from --host prod) and could produce false positives when the hostname
    # itself contains odd quote counts or backslashes.
    attempted_cmd = " ".join(_ps_cmd_tokens[1:])

    # Check for signs PowerShell mangled it (backslash-escaped quotes, broken strings)
    powershell_mangled = any(
        [
            '\\"' in attempted_cmd,
            "\\'" in attempted_cmd,
            attempted_cmd.count('"') % 2 != 0,  # Odd number of quotes
            attempted_cmd.count("'") % 2 != 0,
        ]
    )

    if not powershell_mangled:
        return

    # Show helpful guidance
    sys.stderr.write("\n")
    sys.stderr.write("[!] PowerShell Quoting Error Detected\n")
    sys.stderr.write("-" * 70 + "\n\n")
    sys.stderr.write("PowerShell broke your command before it reached navig.\n")
    sys.stderr.write(
        "Special characters like quotes, parentheses, and braces cause this.\n\n"
    )
    sys.stderr.write("Solution 1: Use stdin (recommended)\n\n")
    sys.stderr.write("  @'\n")
    sys.stderr.write("  your complex command here\n")
    sys.stderr.write("  '@ | navig run --b64 --stdin\n\n")
    sys.stderr.write("Solution 2: Save to file\n\n")
    sys.stderr.write("  @'\n")
    sys.stderr.write("  your complex command here\n")
    sys.stderr.write("  '@ | Out-File cmd.txt\n")
    sys.stderr.write("  navig run --b64 --file cmd.txt\n\n")
    sys.stderr.write("Solution 3: Interactive editor\n\n")
    sys.stderr.write("  navig run -i\n\n")
    sys.stderr.write(
        "Tip: PowerShell here-strings @'...'@ preserve everything exactly.\n"
    )
    sys.stderr.write("-" * 70 + "\n\n")


if __name__ == "__main__":
    main()
