"""
navig/cli/middleware.py
=======================

Cross-cutting middleware helpers that run on **every** CLI invocation via the
``@app.callback`` (main) handler in ``cli/__init__.py``.

Each function handles exactly one concern, making them independently testable
and keeping ``__init__.py`` from growing into a monolith.

Entry points (called from main() in cli/__init__.py):
    init_operation_recorder(ctx, host, app, verbose)
    init_debug_logger(ctx, debug_log, host, app, verbose, quiet, dry_run)
    init_proactive_assistant(ctx, quiet)
"""

from __future__ import annotations

import atexit
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

import typer

from navig.cli.registration import (
    _GLOBAL_FLAGS,
    _VALUE_CONSUMING_GLOBAL_FLAGS,
    extract_non_global_tokens,
)

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Terminal exit-code capture — the ledger-honesty seam.
#
# An operation record is COMPLETED in an atexit handler (below), because the
# ``@app.callback`` middleware runs BEFORE the subcommand and cannot wrap it.
# But atexit runs during interpreter shutdown — AFTER any SystemExit
# (``typer.Exit`` / ``sys.exit`` / a Click usage error) has already been
# consumed at the top level — so ``sys.exc_info()`` is ``(None, None, None)``
# there and cannot reveal a clean non-zero exit. (The completion also runs in a
# fresh worker thread, whose thread-local ``sys.exc_info()`` is empty regardless
# of what the main thread raised.) The old handler keyed success off
# ``sys.exc_info()`` and therefore recorded EVERY operation — including
# ``navig db tables --host missing`` (exit 2) — as SUCCESS, corrupting
# ``navig ledger show`` and making ``navig skill distill`` (T-069) file a failed
# command as a working step instead of a pitfall.
#
# Fix: ``navig.main.main()`` — the single process-exit chokepoint that already
# branches on the exit code — reports it here via ``note_exit_code()`` BEFORE
# re-raising, and the atexit handler reads this module global (shared across
# threads, unlike ``sys.exc_info()``).
# ---------------------------------------------------------------------------

_terminal_exit_code: object | None = None


def note_exit_code(code: object | None) -> None:
    """Record the process's terminal exit code for the operation ledger.

    Called from ``navig.main.main()`` at every point the process leaves through
    (its ``except SystemExit`` / ``KeyboardInterrupt`` / crash paths), BEFORE
    the process actually exits, so the atexit completion handler can map it to a
    truthful :class:`~navig.operation_recorder.OperationStatus`. ``code`` follows
    ``SystemExit.code`` semantics (``None``/``0`` = clean; an int is the code; a
    non-int message string counts as failure — exit 1, Python's own rule).
    """
    global _terminal_exit_code
    _terminal_exit_code = code


def _exit_code_to_int(code: object | None) -> int:
    """``SystemExit.code`` → the integer the OS sees (Python's own mapping):
    ``None`` → 0; an int stays (``bool`` normalised first); anything else
    (e.g. a string message) → 1."""
    if code is None:
        return 0
    if isinstance(code, bool):  # bool is an int subclass — normalise True→1/False→0
        return int(code)
    if isinstance(code, int):
        return code
    return 1


def _exit_was_success() -> bool:
    """True when the process is exiting cleanly (code 0 or a normal return)."""
    return _exit_code_to_int(_terminal_exit_code) == 0


#: The shell's exit code for a process ended by SIGTERM (128 + 15).
_SIGTERM_EXIT_CODE = 143


def _status_for_exit_code(code: object | None):
    """Map a terminal exit code to an OperationStatus.

    ``0`` / ``None`` → SUCCESS; ``130`` (SIGINT / Ctrl-C) and ``143`` (SIGTERM — a
    supervisor or service manager stopping the process) → CANCELLED — a cancel
    is neither a working step nor a "don't do this" pitfall, so distill treats it
    as neither; every other non-zero code → FAILED.
    """
    from navig.operation_recorder import OperationStatus

    n = _exit_code_to_int(code)
    if n == 0:
        return OperationStatus.SUCCESS
    if n in (130, _SIGTERM_EXIT_CODE):
        return OperationStatus.CANCELLED
    return OperationStatus.FAILED


# Meta-commands whose invocation should skip operation recording / fact
# extraction (avoids polluting history with internal bookkeeping calls).
# `ledger` is here for the observer effect: `navig ledger show/verify` are
# pure reads of the ledger and must not append to the thing they inspect.
# `audit` likewise: `navig audit tail` is a pure read of the gateway audit
# log — an inspection view, not an operation worth a history line.
# `navig undo` is deliberately NOT here — an undo is a real operation and
# is recorded on the chain (T-068).
#
# ⚠ Matched as whole argv TOKENS, never as substrings. The previous shape was a
# substring scan of the joined command (`"-h" in "run df -h /"`), and the ledger
# silently DROPPED every remote command whose payload happened to contain one of
# the keywords: `navig run 'df -h /'`, `free -h`, `ls -lh`, `grep -v`, anything
# mentioning "help" or "dashboard". Measured: two consecutive `navig run`s, both
# exit 0, one line in the ledger — the audit trail had a hole shaped exactly like
# the flags admins type most. A resource is matched on `tokens[0]` (post-alias),
# a flag on the raw argv token — so `--help` on a SUBCOMMAND (`navig apply --help`)
# is also caught: the root callback records before Click's eager help handler
# runs, and the record used to land in the ledger as a red-risk operation.
_SKIP_RECORD_RESOURCES: frozenset[str] = frozenset([
    "help", "history", "insights", "dashboard", "suggest", "ledger", "audit",
])
_SKIP_RECORD_PAIRS: frozenset[tuple[str, str]] = frozenset([
    ("trigger", "test"), ("trigger", "history"),
])
#: Bare flags that turn the invocation into a help screen, wherever they appear.
#: `-h` is NOT here: on this CLI it is the short form of `--host` and consumes a value.
_SKIP_RECORD_FLAGS: frozenset[str] = frozenset(["--help"])
#: The ROOT version flag — a version screen only BEFORE the first command token. After a
#: subcommand `-v` is that command's own option: `navig stack down -v` is `--volumes`
#: (data loss), and skipping it left the ledger and in-flight marker blind to it.
_SKIP_RECORD_ROOT_FLAGS: frozenset[str] = frozenset(["--version", "-v"])

# ---------------------------------------------------------------------------
# Operation-type classification tables (used by _classify_operation_type).
#
# Values are OperationType *strings* on purpose: middleware must not import
# navig.operation_recorder at module load (lazy-import discipline — the enum
# is resolved inside the function). Classification keys on the RESOLVED
# command tokens (`navig <resource> <action>`), never on substrings of the
# raw argv — the old substring heuristic labeled `navig config get` a
# file_download and any `--output` flag a file_upload, labels that became
# user-visible in `navig ledger show` (T-068).
# ---------------------------------------------------------------------------

#: Short CLI aliases normalised to their canonical resource name.
_RESOURCE_ALIASES: dict[str, str] = {
    "h": "host",
    "f": "file",
    "t": "tunnel",
    "r": "run",
    "database": "db",
}

#: Resources whose second token is a free-form payload (a shell command),
#: never a subcommand — the read-verb rule must not apply to them
#: (`navig run list` executes `list` remotely; it is not a listing).
#: `local` is NOT one: it is a Typer group (`local show`, `local ports`, …).
_FREE_ARG_RESOURCE_TYPES: dict[str, str] = {
    "run": "remote_command",
    "exec": "remote_command",
    "ssh": "remote_command",
}

#: Actions that are pure reads wherever they appear on the CLI surface.
_READ_ACTIONS: frozenset[str] = frozenset({
    "get", "show", "list", "ls", "status", "info", "search", "logs",
    "history", "settings", "tables", "doctor", "validate", "verify",
    "check", "ps", "help", "version",
    # `skill tree` / `skill lint` / `block doctor` / `ledger verify-receipt` inspect and
    # write nothing, yet fell through to the red LOCAL_COMMAND fallback — a showcase
    # recording of `navig ledger show` had `navig skill tree` sitting there in red.
    "tree", "lint", "verify-receipt", "explain", "preview", "diff",
})

#: Top-level commands that are pure reads on their own (`navig status`).
_READ_RESOURCES: frozenset[str] = frozenset({"status", "doctor", "version", "paths"})

#: Explicit (resource, action) → OperationType value. Wins over the generic
#: read-verb rule: `file get` downloads (a local copy now exists) even though
#: bare `get` is a read verb everywhere else.
_EXACT_OPERATION_TYPES: dict[tuple[str, str], str] = {
    ("file", "get"): "file_download",
    ("file", "add"): "file_upload",
    ("file", "edit"): "file_modify",
    ("file", "remove"): "file_delete",
    ("db", "dump"): "database_dump",
    ("tunnel", "run"): "tunnel_start",
    ("tunnel", "auto"): "tunnel_start",
    ("tunnel", "remove"): "tunnel_stop",
    ("host", "use"): "host_switch",
    ("config", "set"): "config_change",
    ("flow", "run"): "workflow_run",
    # `navig local` inspection verbs that are not generic read verbs.
    ("local", "ports"): "read_query",
    ("local", "firewall"): "read_query",
    ("local", "interfaces"): "read_query",
    ("local", "ping"): "read_query",
    ("local", "dns"): "read_query",
    # A live view of the CI lanes and open PRs.
    ("repo", "gates"): "read_query",
}

#: (resource, action) pairs whose side effect hinges on an option: the verb reads,
#: but the flag makes it write a local file. Keyed on the resource ("*" = any).
#: The flags are looked up in the RAW argv — ``extract_non_global_tokens`` drops
#: every ``--long`` option, so the token view cannot see them.
_FLAG_OPERATION_TYPES: tuple[tuple[str, str, frozenset[str], str], ...] = (
    # `file show <remote> --download <local>` writes a local copy.
    ("file", "show", frozenset({"--download", "-d"}), "file_download"),
    # `github diff a b --output r.txt` (and any other `diff -o`) writes a report file.
    ("*", "diff", frozenset({"--output", "-o"}), "file_create"),
)

#: Resource → default OperationType value when no action rule matched.
_RESOURCE_OPERATION_TYPES: dict[str, str] = {
    "db": "database_query",
    "docker": "docker_command",
    "service": "service_restart",
}


# =============================================================================
# 1. OPERATION RECORDER
# =============================================================================


def _dry_run_after_command(raw_argv: list[str]) -> bool:
    """True when ``--dry-run`` follows the command verb (the command parses it)."""
    skip_next = False
    for i, token in enumerate(raw_argv):
        if skip_next:
            skip_next = False
            continue
        if token in _VALUE_CONSUMING_GLOBAL_FLAGS:
            skip_next = True
            continue
        if token in _GLOBAL_FLAGS or token.startswith("--"):
            continue
        return "--dry-run" in raw_argv[i + 1 :]
    return False


def init_operation_recorder(
    ctx: typer.Context,
    host: str | None,
    app: str | None,
    verbose: bool,
) -> None:
    """Start an operation record and register an atexit handler to complete it.

    Stores ``_operation_record``, ``_operation_start``, and
    ``_operation_recorder`` in ``ctx.obj`` if recording proceeds.
    Silently skips meta-commands (help, history, version, …).
    """
    ch = _lazy_ch()

    try:
        from navig.operation_recorder import OperationType, get_operation_recorder

        recorder = get_operation_recorder()
        raw_argv = sys.argv[1:]
        command_str = " ".join(raw_argv)

        non_global = extract_non_global_tokens(raw_argv)
        op_type = _classify_operation_type(non_global, raw_argv)
        if _dry_run_after_command(raw_argv):
            # A dry run resolves no secrets, opens no connection and writes nothing
            # (that is its contract on `apply`, `space init`, `kill`, …) — it must not
            # sit in the ledger wearing the red label of the command it previews.
            # Only a `--dry-run` the command itself parses counts: the global flag
            # before the verb is not honoured by every command, so it keeps the risk.
            op_type = OperationType.READ_QUERY

        skip = _should_skip_record(raw_argv, non_global)
        if not skip and command_str.strip():
            record = recorder.start_operation(
                command=f"navig {command_str}",
                operation_type=op_type,
                host=host,
                app=app,
            )
            ctx.obj["_operation_record"] = record
            ctx.obj["_operation_start"] = time.time()
            ctx.obj["_operation_recorder"] = recorder

            # Write an in-flight marker so a hard kill (SIGKILL / an un-caught
            # SIGTERM) that never reaches the atexit completer still leaves a
            # trace — `navig ledger reap` / `navig doctor` turn it into an honest
            # `interrupted` record instead of a silently-lost operation.
            # A service is the exception: being stopped is how it normally ends, so a
            # marker would only ever turn into a false "never completed".
            # A read is the other one: stopping it part-way loses nothing, and views that
            # redraw or wait (`repo gates --watch`) are routinely ended with a kill.
            if op_type != OperationType.READ_QUERY and not _is_service_invocation(
                non_global, raw_argv
            ):
                recorder.mark_inflight(record)

    except Exception as exc:
        if verbose:
            ch.dim(f"→ Operation recording skipped: {exc}")

    if "_operation_record" in ctx.obj:
        _register_operation_complete_atexit(ctx)
        _install_sigterm_completer(ctx)


def _is_service_invocation(tokens: list[str], raw_argv: list[str]) -> bool:
    """Does this command run until somebody stops it (``mcp serve``, ``email watch --every``,
    ``missions work --loop``, ``devhost up``)?

    The client that spawned an MCP server kills it when its session closes: 135 of the 138
    "interrupted operations" on one workstation were exactly that (2026-12-25), and they came
    back daily after every reap. Judged on the subcommand only, so a remote shell payload
    (``navig run "x serve"``) is still an operation. A bare ``watch`` is not a service: several
    are a single pass that a scheduler repeats.
    """
    if not tokens:
        return False
    resource = _RESOURCE_ALIASES.get(tokens[0], tokens[0])
    if resource in _FREE_ARG_RESOURCE_TYPES:
        return False
    action = tokens[1] if len(tokens) > 1 else ""
    if action == "watch":
        return _has_flag(raw_argv, frozenset({"--every"}))
    if (resource, action) == ("missions", "work"):
        return _has_flag(raw_argv, frozenset({"--loop"}))  # the default is one mission
    return action == "serve" or (resource, action) == ("devhost", "up")


def _should_skip_record(raw_argv: list[str], tokens: list[str]) -> bool:
    """Is this invocation a help/version screen or a pure inspection view?

    *raw_argv* is ``sys.argv[1:]`` untouched; *tokens* is the global-flag-stripped
    view. Flags are looked for in the raw list because ``extract_non_global_tokens``
    removes exactly the tokens the old skip list was written to find (``--help``,
    ``--version``) — which is why `navig apply --help` used to be recorded.
    Every comparison is whole-token equality: a shell payload such as
    ``'df -h /'`` is ONE argv element and can never match.
    """
    if any(tok in _SKIP_RECORD_FLAGS for tok in raw_argv):
        return True
    if _has_root_version_flag(raw_argv):
        return True
    if not tokens:
        return False
    resource = _RESOURCE_ALIASES.get(tokens[0], tokens[0])
    if resource in _SKIP_RECORD_RESOURCES:
        return True
    action = tokens[1] if len(tokens) > 1 else ""
    return (resource, action) in _SKIP_RECORD_PAIRS


def _has_root_version_flag(raw_argv: list[str]) -> bool:
    """True when ``--version``/``-v`` comes before the first command token."""
    from navig.cli.registration import _VALUE_CONSUMING_GLOBAL_FLAGS

    skip_next = False
    for tok in raw_argv:
        if skip_next:
            skip_next = False
            continue
        if tok in _SKIP_RECORD_ROOT_FLAGS:
            return True
        if tok in _VALUE_CONSUMING_GLOBAL_FLAGS:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        return False  # the first command token — a later -v belongs to the command
    return False


def _has_flag(raw_argv: list[str], flags: frozenset[str]) -> bool:
    """True when any of *flags* appears in *raw_argv* (also as ``--flag=value``)."""
    for tok in raw_argv:
        if tok in flags:
            return True
        if tok.startswith("--") and tok.split("=", 1)[0] in flags:
            return True
    return False


def _classify_operation_type(tokens: list[str], raw_argv: list[str] | None = None):
    """Derive the OperationType from the resolved command tokens.

    *tokens* is the global-flag-stripped argv (``extract_non_global_tokens``),
    so ``tokens[0]``/``tokens[1]`` follow the ``navig <resource> <action>``
    contract — free-text arguments and option flags never leak into the match.
    Rules, in priority order:

    1. explicit (resource, action) pairs — `file get` is a download even
       though bare `get` is a read verb everywhere else; then flag-dependent
       pairs (`file show --download`, `diff --output`), checked against
       *raw_argv* when the caller passes it;
    2. free-payload resources (`run`/`exec`/`ssh`) — their second
       token is a shell command, not a subcommand;
    3. read-only resources and read verbs → READ_QUERY (no side effect);
    4. resource defaults (db/docker/service);
    5. LOCAL_COMMAND — the honest "unknowable" fallback (red, T-068).
    """
    from navig.operation_recorder import OperationType

    if not tokens:
        return OperationType.LOCAL_COMMAND

    resource = _RESOURCE_ALIASES.get(tokens[0], tokens[0])
    action = tokens[1] if len(tokens) > 1 else ""

    exact = _EXACT_OPERATION_TYPES.get((resource, action))
    if exact is not None:
        return OperationType(exact)
    if raw_argv:
        for res, act, flags, op in _FLAG_OPERATION_TYPES:
            if res in ("*", resource) and act == action and _has_flag(raw_argv, flags):
                return OperationType(op)
    free_arg = _FREE_ARG_RESOURCE_TYPES.get(resource)
    if free_arg is not None:
        return OperationType(free_arg)
    if resource in _READ_RESOURCES or action in _READ_ACTIONS:
        return OperationType.READ_QUERY
    default = _RESOURCE_OPERATION_TYPES.get(resource)
    if default is not None:
        return OperationType(default)
    return OperationType.LOCAL_COMMAND


def _complete_recorded_operation(ctx: typer.Context, exit_code: object | None) -> None:
    """Persist the current operation record once, with the status ``exit_code`` maps to.

    The write runs on a thread joined with a 1 s cap so a stuck ledger lock can never
    hang the operator's shell (or a service's stop). That cap is a DEADLINE, not a
    guarantee: threading's own shutdown join has already run by the time atexit
    handlers execute, so a thread started here is waited on by nobody — when this join
    expires the write is abandoned outright, not finished later (daemon=False cannot
    change that; verified, not assumed). Hence OperationRecorder.complete_operation
    performs its authoritative ~3 ms append BEFORE any best-effort side-channel, and
    the in-flight marker written by mark_inflight() is the backstop when even that
    misses.
    """
    if ctx.obj.get("_operation_completed"):
        return
    ctx.obj["_operation_completed"] = True

    def _write() -> None:
        try:
            record = ctx.obj.get("_operation_record")
            recorder = ctx.obj.get("_operation_recorder")
            start_time = ctx.obj.get("_operation_start", time.time())

            if record and recorder:
                from navig.operation_recorder import OperationStatus

                duration_ms = (time.time() - start_time) * 1000
                status = _status_for_exit_code(exit_code)

                recorder.complete_operation(
                    record=record,
                    success=status == OperationStatus.SUCCESS,
                    output="",
                    exit_code=_exit_code_to_int(exit_code),
                    duration_ms=duration_ms,
                    status=status,
                )
        except Exception as exc:
            _log.debug("operation recorder write failed: %s", exc)

    t = threading.Thread(target=_write, daemon=False)
    t.start()
    t.join(timeout=1.0)


def _register_operation_complete_atexit(ctx: typer.Context) -> None:
    """Register an atexit handler that persists the current operation record."""

    def _on_exit() -> None:
        # The terminal exit code is captured by note_exit_code() from navig.main
        # BEFORE the process exits — a module global readable from the worker
        # thread, unlike sys.exc_info().
        _complete_recorded_operation(ctx, _terminal_exit_code)

    atexit.register(_on_exit)


def _install_sigterm_completer(ctx: typer.Context) -> None:
    """Record the operation as CANCELLED when SIGTERM ends the process.

    Python's default SIGTERM action ends the process without running atexit, so
    every long-running command a supervisor stops — ``navig gateway start`` under
    systemd, ``mcp serve``, ``os serve``, ``email watch`` — left an in-flight marker
    and no ledger line. Measured on the brain 2026-12-19: 106 such "interrupted"
    operations (63 of them ``gateway start``), one per restart, and ``navig doctor``
    red because of them.

    Only the DEFAULT disposition is replaced — a command that installs its own handler
    (an asyncio ``add_signal_handler``, a worker's stop event) keeps it. The handler
    records the line (bounded at 1 s), restores the default action and re-delivers
    the signal, so the process still dies of SIGTERM with exit status 143 exactly as
    before: supervisors, ``Restart=on-failure`` and shells see no difference.
    POSIX only — Windows stops processes with TerminateProcess, not a signal.
    """
    if sys.platform == "win32":
        return
    try:
        if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
            return

        def _on_sigterm(signum: int, _frame: object) -> None:
            try:
                _complete_recorded_operation(ctx, _SIGTERM_EXIT_CODE)
            finally:
                signal.signal(signum, signal.SIG_DFL)
                os.kill(os.getpid(), signum)

        signal.signal(signal.SIGTERM, _on_sigterm)
    except (ValueError, OSError) as exc:  # not the main thread, or no signal support
        _log.debug("SIGTERM completer not installed: %s", exc)


# =============================================================================
# 2. DEBUG LOGGER
# =============================================================================


def init_debug_logger(
    ctx: typer.Context,
    debug_log: bool,
    host: str | None,
    app: str | None,
    verbose: bool,
    quiet: bool,
    dry_run: bool,
) -> None:
    """Initialise :class:`~navig.debug_logger.DebugLogger` and store it in ``ctx.obj``.

    Reads the ``debug_log`` / ``debug_log_path`` / ``debug_log_max_size_mb``
    / ``debug_log_max_files`` / ``debug_log_truncate_output_kb`` keys from the
    global config YAML via a fast-path that avoids a full :class:`ConfigManager`
    load when the manager has not been initialised yet.
    """
    ch = _lazy_ch()
    ctx.obj["debug_logger"] = None  # Always present so subcommands can read safely

    debug_log_enabled, raw_cfg = _resolve_debug_log_flag(debug_log)
    if not debug_log_enabled:
        return

    try:
        from navig.debug_logger import DebugLogger

        cfg = raw_cfg or {}
        debug_logger = DebugLogger(
            log_path=configured_debug_log_path(raw_cfg),
            max_size_mb=cfg.get("debug_log_max_size_mb", 10),
            max_files=cfg.get("debug_log_max_files", 5),
            truncate_output_kb=cfg.get("debug_log_truncate_output_kb", 10),
        )
        ctx.obj["debug_logger"] = debug_logger

        debug_logger.log_command_start(
            " ".join(sys.argv),
            {
                "host": host,
                "app": app,
                "verbose": verbose,
                "quiet": quiet,
                "dry_run": dry_run,
            },
        )

        # Same seam as the operation ledger: sys.exc_info() is empty at atexit
        # (and in this handler's thread), so read the exit code captured by
        # note_exit_code() instead — otherwise a failed command's debug log
        # would claim success too.
        atexit.register(lambda: debug_logger.log_command_end(success=_exit_was_success()))

        if verbose:
            ch.dim(f"→ Debug logging enabled: {debug_logger.log_path}")

    except Exception as exc:
        if verbose:
            ch.warning(f"Failed to initialise debug logger: {exc}")


def configured_debug_log_path(cfg: dict | None = None) -> Path | None:
    """The global config's ``debug_log_path`` override, or ``None`` for the platform default.

    The ONE resolver shared by the writer (:func:`init_debug_logger`) and the readers
    (``navig debug`` / ``tail`` / ``clear``), so they never point at different files.
    """
    if cfg is None:
        _, cfg = _resolve_debug_log_flag(False)
    value = (cfg or {}).get("debug_log_path")
    return Path(str(value)).expanduser() if value else None


def _resolve_debug_log_flag(flag: bool) -> tuple[bool, dict | None]:
    """Return ``(enabled, raw_config_dict)`` without triggering a full config load."""
    if flag:
        return True, None

    try:
        from navig.cli import _get_config_manager

        cm = _get_config_manager()
        # _global_config_loaded is a private attr — guard with hasattr
        # so future ConfigManager refactors don't cause a silent AttributeError.
        if getattr(cm, "_global_config_loaded", False):
            return bool(cm.global_config.get("debug_log", False)), cm.global_config
        # Fast path: read only the YAML file directly.
        import yaml

        gc_path = getattr(cm, "global_config_dir", None)
        if gc_path is not None:
            gc_file = Path(gc_path) / "config.yaml"
            if gc_file.exists():
                raw = yaml.safe_load(gc_file.read_text(encoding="utf-8")) or {}
                return bool(raw.get("debug_log", False)), raw
    except Exception:
        pass

    return False, None


# =============================================================================
# 3. PROACTIVE ASSISTANT
# =============================================================================


def init_proactive_assistant(ctx: typer.Context, quiet: bool) -> None:
    """Start :class:`ProactiveAssistant` in a background daemon thread.

    Stores ``get_assistant`` (callable) and ``assistant_enabled`` (bool) in
    ``ctx.obj``.  The callable waits up to *timeout* seconds for the background
    thread to finish loading before returning ``None``.

    Skipped entirely for scripting flags (``--plain``, ``--raw``, ``--json``,
    ``-q``) to avoid loading AI dependencies on every automated invocation.
    """
    _SCRIPTING_FLAGS = ("--plain", "--raw", "--json")
    skip = quiet or any(flag in sys.argv for flag in _SCRIPTING_FLAGS)

    if skip:
        ctx.obj["get_assistant"] = lambda timeout=0.5: None
        ctx.obj["assistant_enabled"] = False
        return

    holder: dict[str, object] = {"instance": None, "error": None}
    ready = threading.Event()

    def _load() -> None:
        try:
            from navig.config import get_config_manager as _gcm
            from navig.proactive_assistant import ProactiveAssistant

            cfg = _gcm()
            holder["instance"] = ProactiveAssistant(cfg)
        except Exception as exc:
            holder["error"] = exc
        finally:
            ready.set()

    threading.Thread(target=_load, daemon=True).start()

    def _get_assistant(timeout: float = 0.5) -> object | None:
        """Wait up to *timeout* seconds then return the assistant or ``None``."""
        ready.wait(timeout=timeout)
        return holder.get("instance")

    ctx.obj["get_assistant"] = _get_assistant
    ctx.obj["assistant_enabled"] = True


# =============================================================================
# Private helpers
# =============================================================================


def _lazy_ch():
    """Return ``console_helper`` lazily to avoid rich.* import at module load."""
    from navig.lazy_loader import lazy_import

    return lazy_import("navig.console_helper")
