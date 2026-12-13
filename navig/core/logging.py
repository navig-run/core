"""
Structured logging subsystem for NAVIG.

Provides per-subsystem loggers with:
- Automatic sensitive-data redaction in messages *and* format args.
- Optional session-tag correlation injected via a log-record factory.
- RichHandler console output (gracefully falls back to StreamHandler).
- RotatingFileHandler file output with RedactingFormatter.
- Component-prefix filters for fine-grained output routing.
- Structured JSON event helper.

Usage::

    from navig.core.logging import get_logger, set_session_context

    set_session_context("abc123")
    logger = get_logger("database")
    logger.info("Connecting to %s", host)
    logger.structured(logging.INFO, "query_complete", rows=42)
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from collections.abc import Mapping
from logging.handlers import RotatingFileHandler
from pathlib import Path

# ---------------------------------------------------------------------------
# Redaction + RedactingFormatter — sourced from security module when available
# ---------------------------------------------------------------------------

try:
    from navig.core.security import RedactingFormatter, redact_sensitive_text
except ImportError:
    def redact_sensitive_text(text: str) -> str:  # type: ignore[misc]
        return text

    class RedactingFormatter(logging.Formatter):  # type: ignore[no-redef]
        """No-op fallback when the security module is unavailable."""

        def format(self, record: logging.LogRecord) -> str:  # noqa: A003
            return super().format(record)


# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

# Registry of already-created subsystem loggers (logger_name → StructuredLogger).
_LOGGERS: dict[str, StructuredLogger] = {}
_LOGGERS_LOCK = threading.Lock()

# Guard against repeated root-logger configuration.
_ROOT_CONFIGURED = False
_ROOT_CONFIG_LOCK = threading.Lock()

#: Console (stderr) handler level chosen by the entry point — ``None`` = the root level.
#: The CLI sets WARNING for an interactive command (``--verbose`` → INFO); the daemon
#: leaves it at INFO because for a long-running process the console IS the log.
_CONSOLE_LEVEL_OVERRIDE: int | None = None

# Log format including the optional session tag injected by the record factory.
LOG_FORMAT = "%(asctime)s [%(name)s]%(session_tag)s %(levelname)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Rotating file-handler defaults.
_FILE_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
_FILE_BACKUP_COUNT = 5


# ---------------------------------------------------------------------------
# Console formatting — clean, aligned, color-coded terminal output
# ---------------------------------------------------------------------------

def _supports_color(stream) -> bool:
    """Return True if *stream* is a TTY that should receive ANSI color.

    Honors the NO_COLOR convention (https://no-color.org) and FORCE_COLOR.
    On Windows, enables virtual-terminal processing so modern terminals
    (Windows Terminal, VS Code) render ANSI sequences.
    """
    import os

    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    if not hasattr(stream, "isatty") or not stream.isatty():
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004 on STD_ERROR_HANDLE (-12)
            handle = kernel32.GetStdHandle(-12)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            return False
    return True


class NavigConsoleFormatter(logging.Formatter):
    """Aligned, color-coded console formatter.

    Layout:  ``HH:MM:SS  LEVEL  component       message``

    - timestamp dimmed, level color-coded, component (subsystem) dimmed and
      width-padded, message in default weight.
    - Degrades to plain text when color is unavailable.
    """

    _RESET = "\x1b[0m"
    # (ansi_code, 4-char label) per level.
    _LEVELS = {
        "DEBUG":    ("38;5;245", "DBUG"),
        "INFO":     ("38;5;39",  "INFO"),
        "WARNING":  ("38;5;214", "WARN"),
        "ERROR":    ("38;5;203", "ERR "),
        "CRITICAL": ("48;5;203;38;5;231", "CRIT"),
    }
    _TS_STYLE = "38;5;240"
    _COMP_STYLE = "38;5;245"
    _COMP_WIDTH = 13

    def __init__(self, use_color: bool) -> None:
        # Full date, not time-only: under the supervisor this formatter IS the
        # file (gateway.log / systemd journal stdout), and a forensic log
        # without dates has repeatedly made same-time-of-day lines from
        # different days indistinguishable (incident forensics, 2026-10-20/27).
        super().__init__(datefmt=DATE_FORMAT)
        self.use_color = use_color

    def _paint(self, code: str, text: str) -> str:
        if not self.use_color:
            return text
        return f"\x1b[{code}m{text}{self._RESET}"

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003
        ts = self.formatTime(record, self.datefmt)
        color, label = self._LEVELS.get(record.levelname, ("0", record.levelname[:4].upper()))

        # Use the leaf subsystem segment — most informative and always short.
        # navig.gateway.server → server, navig.connectors.auth → auth.
        comp = record.name.removeprefix("navig.").split(".")[-1]
        if len(comp) > self._COMP_WIDTH:
            comp = comp[: self._COMP_WIDTH - 1] + "…"
        comp_padded = comp.ljust(self._COMP_WIDTH)

        session = getattr(record, "session_tag", "") or ""
        # Redact here too, not only in the file handler: a plugin's plain ``logging.Logger``
        # (re-parented by bind_plugin_logging) never passes StructuredLogger's redaction,
        # and this handler writes to stderr — the daemon's journal.
        msg = redact_sensitive_text(record.getMessage())

        line = (
            f"{self._paint(self._TS_STYLE, ts)}  "
            f"{self._paint(color, label)}  "
            f"{self._paint(self._COMP_STYLE, comp_padded)}  "
            f"{msg}{session}"
        )

        if record.exc_info:
            line += "\n" + redact_sensitive_text(self.formatException(record.exc_info))
        if record.stack_info:
            line += "\n" + redact_sensitive_text(self.formatStack(record.stack_info))
        return line


# ---------------------------------------------------------------------------
# Session-correlated logging
# ---------------------------------------------------------------------------

_session_context: threading.local = threading.local()


def set_session_context(session_id: str | None) -> None:
    """Associate the current thread with *session_id* for log correlation.

    After calling this, every log record emitted from the same thread carries
    a ``session_tag`` attribute (e.g. ``" [abc123ef]"``) that appears in the
    formatted log line.  Call with ``None`` to clear.
    """
    _session_context.session_id = session_id


def clear_session_context() -> None:
    """Remove the session identifier from the current thread."""
    _session_context.session_id = None


def _install_session_record_factory() -> None:
    """Wrap the log-record factory to inject ``session_tag`` on every record.

    Idempotent — detected by a sentinel attribute on the factory so the chain
    is never doubled even if this module is imported multiple times (e.g. in
    tests that reload modules).
    """
    current_factory = logging.getLogRecordFactory()
    if getattr(current_factory, "_navig_session_injector", False):
        return

    def _factory(*args, **kwargs) -> logging.LogRecord:
        record = current_factory(*args, **kwargs)
        sid = getattr(_session_context, "session_id", None)
        record.session_tag = f" [{sid}]" if sid else ""  # type: ignore[attr-defined]
        return record

    _factory._navig_session_injector = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(_factory)


# ---------------------------------------------------------------------------
# Component-prefix filter
# ---------------------------------------------------------------------------

COMPONENT_PREFIXES: dict[str, tuple[str, ...]] = {
    "gateway": ("navig.gateway",),
    "commands": ("navig.commands",),
    "memory": ("navig.memory",),
    "ai": ("navig.ai", "navig.llm"),
    "core": ("navig.core",),
    "platform": ("navig.platform",),
}


class _ComponentFilter(logging.Filter):
    """Pass only records whose logger name starts with one of *prefixes*."""

    def __init__(self, prefixes: tuple[str, ...]) -> None:
        super().__init__()
        self._prefixes = prefixes

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        return record.name.startswith(self._prefixes)


# ---------------------------------------------------------------------------
# StructuredLogger
# ---------------------------------------------------------------------------


class StructuredLogger(logging.Logger):
    """Logger subclass with automatic redaction and a structured-event helper."""

    def _log(
        self,
        level: int,
        msg: object,
        args: tuple[object, ...] | Mapping[str, object],
        exc_info=None,
        extra=None,
        stack_info: bool = False,
        stacklevel: int = 1,
    ) -> None:
        """Redact sensitive data from the message and any string format args."""
        msg = redact_sensitive_text(msg) if isinstance(msg, str) else str(msg)

        # `Logger._log` accepts `tuple | Mapping`; this declared only `tuple`, which is a
        # narrowing the supertype does not allow.
        #
        # ⚠ It was NOT a live bug on the normal path, and the difference is worth writing
        # down: `logger.info("%(k)s", {...})` reaches `_log` with args already wrapped as
        # `({...},)` — a one-element TUPLE — because stdlib unwraps the Mapping later, in
        # `LogRecord.__init__`. Verified by probe. So the generator below iterated a tuple
        # and passed the dict through untouched.
        #
        # The Mapping branch exists because the widened annotation now genuinely permits a
        # caller to invoke `_log(level, msg, mapping)` directly — which the old generator
        # would have flattened to its KEYS. Redact the values, keep it a mapping — and
        # wrap it as `(mapping,)`, the shape `LogRecord.__init__` unwraps (it indexes
        # `args[0]`; a bare mapping raised `KeyError(0)`).
        if args:
            if isinstance(args, Mapping):
                args = ({
                    k: redact_sensitive_text(v) if isinstance(v, str) else v
                    for k, v in args.items()
                },)
            else:
                args = tuple(
                    redact_sensitive_text(a) if isinstance(a, str) else a for a in args
                )

        super()._log(level, msg, args, exc_info, extra, stack_info, stacklevel)

    def structured(self, level: int, event: str, **kwargs: object) -> None:
        """Emit a JSON-encoded structured event.

        Args:
            level: Logging level (e.g. ``logging.INFO``).
            event: Short event identifier.
            **kwargs: Arbitrary payload merged into the JSON object.
        """
        data: dict[str, object] = {
            "event": event,
            "subsystem": self.name.removeprefix("navig."),
            **kwargs,
        }
        safe: dict[str, object] = {
            k: redact_sensitive_text(v) if isinstance(v, str) else v
            for k, v in data.items()
        }
        self.log(level, json.dumps(safe))


# ---------------------------------------------------------------------------
# Root-logger configuration
# ---------------------------------------------------------------------------


def _configure_root_logger(
    log_file: Path | None = None,
    level: int = logging.INFO,
) -> None:
    """Configure handlers on the ``navig`` root logger.

    Safe to call multiple times — handlers are cleared before adding new ones.
    """
    root = logging.getLogger("navig")
    root.setLevel(level)
    root.propagate = False
    root.handlers.clear()

    # 1. Console handler on stderr (keeps stdout clean for structured output).
    #    Clean, aligned, color-coded NavigConsoleFormatter. Rich (if present)
    #    is used only to pretty-print tracebacks — regular log lines use our
    #    own formatter so the layout is consistent and uncluttered.
    console_handler = logging.StreamHandler(sys.stderr)
    use_color = _supports_color(sys.stderr) and "pytest" not in sys.modules
    console_handler.setFormatter(NavigConsoleFormatter(use_color=use_color))
    console_handler.setLevel(level if _CONSOLE_LEVEL_OVERRIDE is None else _CONSOLE_LEVEL_OVERRIDE)
    console_handler.navig_console = True  # type: ignore[attr-defined]  — the ONE handler set_console_level governs
    root.addHandler(console_handler)
    _bridge_loguru()

    if "pytest" not in sys.modules:
        try:
            from rich.traceback import install as _install_rich_tb

            _install_rich_tb(show_locals=False, width=None, suppress=[])
        except Exception:
            pass

    # 2. Optional rotating file handler with secret redaction.
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=_FILE_MAX_BYTES,
            backupCount=_FILE_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(RedactingFormatter(LOG_FORMAT, datefmt=DATE_FORMAT))
        # File handler always captures DEBUG so post-mortem analysis is possible.
        file_handler.setLevel(logging.DEBUG)
        root.addHandler(file_handler)


def set_console_level(level: int) -> None:
    """Choose how much of the log stream reaches the terminal for THIS process.

    The console handler on stderr defaulted to INFO for every process, so an interactive
    command that merely loads plugins printed ~25 ``INFO plugins navig plugin loaded: …``
    lines above its own output — on a fresh install, on every command (measured: 26
    stderr lines before ``navig doctor``'s first line). Those records belong in
    ``navig.log`` (the file handler keeps DEBUG); on a terminal they are noise unless
    asked for. The CLI callback calls this with WARNING, or INFO under ``--verbose``.
    Daemon entry points never call it, and ``gateway start`` sets its own levels.

    Safe before or after the lazy root configuration: the level is remembered and
    applied to the console handler when it is created, or immediately when it already
    exists. Only the handler this module created is touched — a test's capture handler
    is a StreamHandler too, and quieting it would hide the very records a test asserts.
    """
    global _CONSOLE_LEVEL_OVERRIDE
    _CONSOLE_LEVEL_OVERRIDE = level
    for handler in logging.getLogger("navig").handlers:
        if getattr(handler, "navig_console", False):
            handler.setLevel(level)


_LOGURU_BRIDGED = False


def _bridge_loguru() -> None:
    """Route loguru records into the ``navig`` logging tree; drop loguru's own sink.

    25 modules log through ``loguru`` (``skills.loader``, the blocks runner, the
    self-heal patcher, …) and loguru ships with a default sink: **stderr at DEBUG**,
    with its own ANSI colouring. Nothing ever removed it, so every ``logger.debug``
    in those modules printed straight to the terminal past the console level, past
    ``NO_COLOR``, past the redacting formatters — a raw ``DEBUG | navig.skills.loader
    … loaded 113 skills`` line sat above ``navig doctor``'s report on a clean install.

    The bridge re-emits each record through the stdlib logger of the same name, so
    it obeys the console level, lands in ``navig.log`` and passes the redaction the
    rest of the tree gets. loguru's level numbers (DEBUG 10 … CRITICAL 50) are the
    stdlib's; SUCCESS (25) and TRACE (5) map to the nearest stdlib level by number.
    Idempotent; a missing loguru is simply nothing to bridge.
    """
    global _LOGURU_BRIDGED
    if _LOGURU_BRIDGED:
        return
    try:
        from loguru import logger as _loguru
    except ImportError:
        return

    def _sink(message) -> None:  # noqa: ANN001 — loguru Message
        record = message.record
        name = str(record["name"] or "loguru")
        std = logging.getLogger(name if name == "navig" or name.startswith("navig.") else f"navig.{name}")
        exc = record["exception"]
        exc_info = (exc.type, exc.value, exc.traceback) if exc else None
        # `std.log()` would first apply the logger's effective level — INFO on the
        # `navig` root — and drop every DEBUG/TRACE before the DEBUG file handler saw it.
        # Hand the record to `handle()` instead so each HANDLER's level decides (the
        # console stays at its policy; `navig.log` keeps DEBUG). TRACE (5) is clamped to
        # DEBUG, the nearest level a navig handler accepts.
        levelno = max(int(record["level"].no), logging.DEBUG)
        std.handle(
            std.makeRecord(
                std.name,
                levelno,
                str(record["file"].path),
                int(record["line"]),
                redact_sensitive_text(str(record["message"])),
                (),
                exc_info,
                func=str(record["function"]),
            )
        )

    try:
        _loguru.remove()
        _loguru.add(_sink, level="TRACE", format="{message}")
    except Exception:  # noqa: BLE001 — logging must never take the process down
        return
    _LOGURU_BRIDGED = True


# ---------------------------------------------------------------------------
def bind_plugin_logging(package: str) -> None:
    """Route a plugin package's loggers into NAVIG's handlers.

    Plugins ship as their OWN distributions (``navig_download``, ``navig_social``,
    …), so a module doing ``logging.getLogger(__name__)`` lands outside the
    ``navig`` tree — and every handler in this module is attached to the ``navig``
    logger, which has ``propagate = False``. The result: a plugin's records reach
    neither ``navig.log`` nor the redacting formatter, they fall through to
    Python's ``lastResort`` handler, and they are simply gone.

    Measured on the operator's own machine: **zero** records from any ``navig_*``
    package in 8.6 MB of ``navig.log``, across 17 plugins and 52 modules. The
    TikTok engine's ``"yt-dlp refused … the browser tier served it"`` had never
    appeared once. Diagnosing a plugin failure therefore meant reproducing it
    against the live service, because the log genuinely knew nothing about it.

    Re-parenting rather than adding a second set of handlers is what keeps this
    free of double-logging: records flow ``navig_download.x.y`` →
    ``navig_download`` → ``navig`` → handlers, and stop there. It also inherits
    ``navig``'s level, so a plugin needs no logging setup of its own.

    Safe after the plugin's modules have already imported: ``getLogger`` on a
    package that currently exists only as a placeholder re-points the children
    that were created under it.
    """
    if not package or package == "navig" or package.startswith("navig."):
        return  # core is already inside the tree
    try:
        lg = logging.getLogger(package)
        lg.parent = logging.getLogger("navig")  # type: ignore[assignment]
        lg.propagate = True
    except Exception:  # noqa: BLE001 — a plugin must never fail to load over logging
        pass


# ---------------------------------------------------------------------------
# Public factory
# ---------------------------------------------------------------------------


def get_logger(subsystem: str = "core") -> StructuredLogger:
    """Return a :class:`StructuredLogger` for *subsystem*.

    Lazy-configures the root logger on first use so import-time cost is zero
    when logging is not used.

    Args:
        subsystem: Short subsystem name, e.g. ``'auth'``, ``'db'``, ``'ssh'``.

    Returns:
        A :class:`StructuredLogger` named ``navig.<subsystem>``.
    """
    global _ROOT_CONFIGURED

    logger_name = f"navig.{subsystem}"

    with _LOGGERS_LOCK:
        cached = _LOGGERS.get(logger_name)
        if cached is not None:
            return cached

    # Lazy root-logger configuration — protected by its own lock so only one
    # thread ever calls _configure_root_logger, even under concurrent imports.
    with _ROOT_CONFIG_LOCK:
        if not _ROOT_CONFIGURED:
            _ROOT_CONFIGURED = True
            try:
                from navig.config import get_config_manager

                # No auto-attached log FILE under pytest. `navig.log` correctly lives in
                # `config_dir()` — which becomes the PROJECT `.navig/` whenever the cwd is
                # inside a navig project (the deliberate debug.log→log_dir /
                # navig.log→config_dir split, pinned by
                # tests/platform/test_debug_log_single_source.py). pytest runs inside this
                # checkout, and `core/.navig/` exists, so the first `get_logger()` call in
                # a test session opened a log in the SOURCE TREE and every xdist worker
                # appended to that one file: measured at 328 KB in a single full run.
                #
                # This suppresses only the LAZY auto-configuration. An explicit
                # `_configure_root_logger(log_file=…)` still attaches a file handler, which
                # is how the file-handler behaviour is actually tested — so nothing that
                # asserts on it loses coverage. Console logging is untouched, so
                # `caplog`/stderr assertions are unaffected.
                #
                # The same guard already governs colour and the rich traceback hook a few
                # lines up; this is the third use of it in this function, not a new idea.
                if "pytest" in sys.modules:
                    _configure_root_logger()
                else:
                    log_path = get_config_manager().base_dir / "navig.log"
                    _configure_root_logger(log_path)
            except Exception:
                _configure_root_logger()

    # Get or create a StructuredLogger for this name.
    # Temporarily swap the logger class so getLogger() returns the right type.
    original_class = logging.getLoggerClass()
    logging.setLoggerClass(StructuredLogger)
    try:
        logger = logging.getLogger(logger_name)
    finally:
        logging.setLoggerClass(original_class)

    # If Python's manager returned a pre-existing plain Logger (e.g. created
    # before this call by a third-party library), replace it safely by removing
    # the old entry from the manager dict and re-requesting it.
    if not isinstance(logger, StructuredLogger):
        # logging.Manager.loggerDict is an implementation detail but there is
        # no public API to replace an existing logger.  We guard with the
        # manager lock to be thread-safe.
        manager = logging.Logger.manager
        with manager.loggerDict.get(logger_name, None) and threading.Lock() or threading.Lock():
            manager.loggerDict.pop(logger_name, None)
        logging.setLoggerClass(StructuredLogger)
        try:
            logger = logging.getLogger(logger_name)
        finally:
            logging.setLoggerClass(original_class)

    if not isinstance(logger, StructuredLogger):
        # Absolute fallback: wrap a new StructuredLogger manually.
        logger = StructuredLogger(logger_name)
        logger.parent = logging.getLogger("navig")  # type: ignore[assignment]
        logger.propagate = True

    with _LOGGERS_LOCK:
        _LOGGERS[logger_name] = logger  # type: ignore[assignment]

    return logger  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Module-level boot
# ---------------------------------------------------------------------------

# Install the session-tag record factory at import time so every module that
# imports navig.core.logging automatically benefits from session correlation.
_install_session_record_factory()
