"""
Console Helper - Centralized Rich formatting utilities

Provides consistent, beautiful terminal output across all NAVIG commands.
NAVIG's visual language for operator-grade output.

Performance note: ALL Rich imports are deferred until actually needed
to improve CLI startup time (~120 ms saved).
"""

import re
import sys
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Lazy Rich class accessors  (loaded on first use, then cached)
# ---------------------------------------------------------------------------
_Console = None
_Panel = None
_Table = None
_Tree = None
_Progress = None
_SpinnerColumn = None
_TextColumn = None
_BarColumn = None
_TaskProgressColumn = None
_Syntax = None
_Markdown = None
_SafeConsole = None


def _drop_buffer(console_obj):
    """Discard a render buffer that could not be written, emitting it unstyled if possible."""
    buffer = getattr(console_obj, "_buffer", None)
    text = ""
    if isinstance(buffer, list):
        try:
            text = "".join(segment.text for segment in buffer)
        except Exception:  # noqa: BLE001 — a segment shape we do not know; drop it
            text = ""
        try:
            del buffer[:]
        except Exception:  # noqa: BLE001 — buffer is a rich implementation detail
            pass
    if not text:
        return
    stream = getattr(console_obj, "file", None)
    if stream is None:
        return
    try:
        stream.write(text)
        stream.flush()
    except (OSError, ValueError):
        pass  # the output handle is gone; there is nowhere left to report that


def _make_safe_console(base):
    """Return a ``Console`` subclass whose writes can never abort the process.

    Rich picks the *legacy* Win32 renderer on Windows when it believes stdout is a
    legacy console, then flushes through ``WriteConsoleW``. When that handle is a
    captured pipe, or the console it was handed has gone away, the flush raises
    ``OSError: [Errno 22] Invalid argument`` — and that exception used to escape
    ``console.print``, so every command run with redirected output could end in an
    unhandled exception plus a crash dump (10 of them on 2026-10-22 alone, all from
    ``rich/_win32_console.py:403``).

    Output is the least important thing in the process: losing the styled payload
    must never lose the command.
    """

    class SafeConsole(base):
        def _check_buffer(self):  # type: ignore[override]
            try:
                super()._check_buffer()
            except (OSError, ValueError):
                _drop_buffer(self)

        def print(self, *objects, **kwargs):
            # Here and not in our Table: most commands build Rich's own Table.
            from navig.console_table import fit

            super().print(*(fit(o) for o in objects), **kwargs)

    return SafeConsole


def _harden_console_base(base):
    """Patch rich's ``Console`` class so EVERY instance survives a dead output handle.

    ``console_helper.console`` being a SafeConsole was not enough: typer builds its own
    Console for help rendering (``typer.rich_utils._get_rich_console``) and ``typer.echo``
    flushes ``sys.stdout`` directly, so ``navig run --help``, ``navig secret --help`` and
    ``navig kill`` still died with OSError 22 after the singleton was fixed. One
    class-level wrapper covers every console in the process, libraries' included.

    Idempotent: the wrapper is installed at most once per process.
    """
    if getattr(base, "_navig_safe_buffer", False):
        return
    original = base._check_buffer

    def _check_buffer_safe(self):  # type: ignore[no-untyped-def]
        try:
            original(self)
        except (OSError, ValueError):
            _drop_buffer(self)

    base._check_buffer = _check_buffer_safe  # type: ignore[method-assign]
    base._navig_safe_buffer = True


def harden_console_writes():
    """Install the dead-handle guard NOW, before anything prints (called from main()).

    Importing rich here costs nothing measurable: typer already imports it for help
    output. Failure is swallowed — output hardening must never block the CLI.
    """
    try:
        from rich.console import Console as _C

        _harden_console_base(_C)
    except Exception:  # noqa: BLE001 — hardening is best-effort, never load-bearing
        return


def _ensure_rich():
    """Import core Rich classes on first call, then cache globally."""
    global _Console, _Panel, _Table, _Tree
    global _Progress, _SpinnerColumn, _TextColumn, _BarColumn, _TaskProgressColumn
    global _SafeConsole
    if _Console is not None:
        return
    from rich.console import Console as _C
    from rich.panel import Panel as _P
    from rich.progress import BarColumn as _BC
    from rich.progress import Progress as _Pr
    from rich.progress import SpinnerColumn as _SC
    from rich.progress import TaskProgressColumn as _TPC
    from rich.progress import TextColumn as _TC
    from rich.table import Table as _T
    from rich.tree import Tree as _Tr

    _Console = _C
    _Panel = _P
    _Table = _T
    _Tree = _Tr
    _Progress = _Pr
    _SpinnerColumn = _SC
    _TextColumn = _TC
    _BarColumn = _BC
    _TaskProgressColumn = _TPC
    _SafeConsole = _make_safe_console(_C)
    _harden_console_base(_C)


def _get_syntax():
    """Lazy load rich.syntax.Syntax."""
    global _Syntax
    if _Syntax is None:
        from rich.syntax import Syntax

        _Syntax = Syntax
    return _Syntax


def _get_markdown():
    """Lazy load rich.markdown.Markdown."""
    global _Markdown
    if _Markdown is None:
        from rich.markdown import Markdown

        _Markdown = Markdown
    return _Markdown


# ---------------------------------------------------------------------------
# Lazy console singleton — proxy that imports Rich on first real access.
# ---------------------------------------------------------------------------


class _LazyConsole:
    """Lightweight proxy that defers ``Console()`` creation."""

    __slots__ = ("_real",)

    def __init__(self):
        object.__setattr__(self, "_real", None)

    def _load(self):
        _ensure_rich()
        # On Windows, stdout may use a legacy encoding (cp1252/charmap) that
        # cannot encode emoji and many Unicode symbols. Reconfigure to UTF-8
        # before Rich wraps stdout so all terminal output is safe.
        if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical
        real = _SafeConsole() if _SafeConsole is not None else _Console()
        object.__setattr__(self, "_real", real)
        return real

    def __getattr__(self, name):
        real = object.__getattribute__(self, "_real")
        if real is None:
            real = self._load()
        return getattr(real, name)

    def __setattr__(self, name, value):
        real = object.__getattribute__(self, "_real")
        if real is None:
            real = self._load()
        setattr(real, name, value)

    def __delattr__(self, name):
        real = object.__getattribute__(self, "_real")
        if real is None:
            real = self._load()
        delattr(real, name)

    def __enter__(self):
        real = object.__getattribute__(self, "_real")
        if real is None:
            real = self._load()
        return real.__enter__()

    def __exit__(self, exc_type, exc_val, exc_tb):
        real = object.__getattribute__(self, "_real")
        if real is None:
            real = self._load()
        return real.__exit__(exc_type, exc_val, exc_tb)


# ============================================================================
# GLOBAL CONSOLE INSTANCE
# ============================================================================

console = _LazyConsole()


def _safe_symbol(preferred: str, fallback: str) -> str:
    """Return preferred symbol if it can be encoded, else fallback.

    Windows terminals can default to legacy encodings (e.g. cp1252) that cannot
    encode some Unicode symbols. This keeps output robust for scripting and logs.
    """
    encoding = getattr(console.file, "encoding", None) or sys.stdout.encoding or "utf-8"
    try:
        preferred.encode(encoding)
        return preferred
    except Exception:
        return fallback


# ---------------------------------------------------------------------------
# Module __getattr__: allow ``from navig.console_helper import Table`` etc.
# ---------------------------------------------------------------------------
_RICH_CLASS_MAP = {
    "Console": lambda: (_ensure_rich(), _Console)[1],
    "Panel": lambda: (_ensure_rich(), _Panel)[1],
    "Table": lambda: (_ensure_rich(), _Table)[1],
    "Tree": lambda: (_ensure_rich(), _Tree)[1],
    "Progress": lambda: (_ensure_rich(), _Progress)[1],
    "SpinnerColumn": lambda: (_ensure_rich(), _SpinnerColumn)[1],
    "TextColumn": lambda: (_ensure_rich(), _TextColumn)[1],
    "BarColumn": lambda: (_ensure_rich(), _BarColumn)[1],
    "TaskProgressColumn": lambda: (_ensure_rich(), _TaskProgressColumn)[1],
}


def __getattr__(name: str):
    factory = _RICH_CLASS_MAP.get(name)
    if factory is not None:
        cls = factory()
        globals()[name] = cls  # cache for subsequent accesses
        return cls
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ============================================================================
# COLOR SCHEME (NAVIG Standard)
# ============================================================================


class Colors:
    """Centralized color definitions for consistent theming."""

    SUCCESS = "green"
    ERROR = "red"
    WARNING = "yellow"
    INFO = "blue"
    PROMPT = "cyan"
    PATH = "magenta"
    HIGHLIGHT = "bright_cyan"
    ACCENT = "bright_cyan"
    DIM = "dim"
    SERVER = "cyan"
    SERVICE = "yellow"
    STATUS_GOOD = "green"
    STATUS_BAD = "red"


# ============================================================================
# MESSAGE HELPERS
# ============================================================================


def success(message: str, details: str | None = None):
    """Print success message in green with checkmark."""
    mark = _safe_symbol("✓", "+")
    console.print(f"[{Colors.SUCCESS}]{mark}[/{Colors.SUCCESS}] {message}")
    if details:
        console.print(f"  [{Colors.DIM}]{details}[/{Colors.DIM}]")


def error(message: str, details: str | None = None):
    """Print error message in red with X mark."""
    mark = _safe_symbol("✗", "x")
    console.print(f"[{Colors.ERROR}]{mark}[/{Colors.ERROR}] {message}")
    if details:
        console.print(f"  [{Colors.DIM}]{details}[/{Colors.DIM}]")


def warning(message: str, details: str | None = None):
    """Print warning message in yellow with warning symbol."""
    mark = _safe_symbol("⚠", "!")
    console.print(f"[{Colors.WARNING}]{mark}[/{Colors.WARNING}] {message}")
    if details:
        console.print(f"  [{Colors.DIM}]{details}[/{Colors.DIM}]")


def info(message: str, details: str | None = None, no_wrap: bool = False):
    """Print info message in blue with info symbol.

    Args:
        message: The message to display
        details: Optional additional details to display below
        no_wrap: If True, truncates instead of wrapping long lines
    """
    mark = _safe_symbol("ℹ", "i")
    if no_wrap:
        console.print(
            f"[{Colors.INFO}]{mark}[/{Colors.INFO}]  {message}",
            overflow="ellipsis",
            no_wrap=True,
        )
    else:
        console.print(f"[{Colors.INFO}]{mark}[/{Colors.INFO}]  {message}")
    if details:
        console.print(f"  [{Colors.DIM}]{details}[/{Colors.DIM}]")


def step(message: str):
    """Print step indicator for multi-step operations."""
    mark = _safe_symbol("→", ">")
    console.print(f"[{Colors.PROMPT}]{mark}[/{Colors.PROMPT}] {message}")


def header(title: str, subtitle: str | None = None):
    """Print section header with optional subtitle."""
    console.print(f"\n[{Colors.HIGHLIGHT}]=== {title} ===[/{Colors.HIGHLIGHT}]")
    if subtitle:
        console.print(f"[{Colors.DIM}]{subtitle}[/{Colors.DIM}]")
    console.print()


def heading(title: str, subtitle: str | None = None):
    """Backward-compatible alias for :func:`header`."""
    header(title, subtitle)


def subheader(title: str):
    """Print subsection header."""
    console.print(f"[{Colors.ACCENT}]{title}[/{Colors.ACCENT}]")


def dim(message: str):
    """Print dimmed/muted message."""
    console.print(f"[{Colors.DIM}]{message}[/{Colors.DIM}]")


def kv(label: str, value: object, indent: int = 2):
    """Print one aligned ``label: value`` detail line.

    Callers were already using ``ch.kv(...)`` — it just did not exist, so every
    one of those lines raised AttributeError the moment it ran. It is a real
    primitive (detail views print rows of these), so it exists now rather than
    being rewritten away at each call site.
    """
    console.print(f"{' ' * indent}[{Colors.DIM}]{label}:[/{Colors.DIM}] {value}")


# Field names whose string value is replaced outright in a JSON document — the
# same names the serialized-text "JSON fields" pattern in navig.core.security
# matched, so moving JSON redaction from text to values loses no coverage.
_RAW_JSON_SENSITIVE_FIELD = re.compile(
    r"(api[_-]?key|token|secret|password|passwd|access[_-]?token|"
    r"refresh[_-]?token|auth[_-]?token|private[_-]?key)",
    re.IGNORECASE,
)


def _redact_json_document(text: str) -> str | None:
    """Redact a JSON document value by value; ``None`` when *text* is not JSON.

    Running the text patterns over serialized JSON splices replacements into
    escape sequences (``\\"`` became ``\\***REDACTED***``), which leaves a
    document ``json.loads`` refuses. Redacting decoded string values and
    re-serializing keeps the output valid. When nothing changes the original
    text is returned untouched, so clean output stays byte-identical.
    """
    import json

    from navig.core.security import redact_sensitive_text

    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return None
    try:
        data = json.loads(stripped)
    except ValueError:
        return None

    changed = False

    def _walk(value: object, key: str | None = None) -> object:
        nonlocal changed
        if isinstance(value, dict):
            return {k: _walk(v, k if isinstance(k, str) else None) for k, v in value.items()}
        if isinstance(value, list):
            return [_walk(item, key) for item in value]
        if isinstance(value, str) and value:
            if key is not None and _RAW_JSON_SENSITIVE_FIELD.fullmatch(key):
                if value != "***REDACTED***":
                    changed = True
                return "***REDACTED***"
            redacted = redact_sensitive_text(value)
            if redacted != value:
                changed = True
            return redacted
        return value

    result = _walk(data)
    if not changed:
        return text
    indent: int | None = None
    lines = stripped.splitlines()
    if len(lines) > 1:
        indent = (len(lines[1]) - len(lines[1].lstrip(" "))) or 2
    return json.dumps(result, indent=indent, ensure_ascii=text.isascii())


def _redact_raw_output(text: str) -> str:
    """Redact sensitive key=value patterns from text before raw output."""
    from navig.core.security import redact_sensitive_text

    as_json = _redact_json_document(text)
    if as_json is not None:
        return as_json
    return redact_sensitive_text(text)


def raw_print(message: str):
    """Print raw text without formatting (for --raw flag)."""
    print(_redact_raw_output(str(message)))


def emit_json(
    data: object,
    *,
    indent: int | None = 2,
    sort_keys: bool = False,
    ensure_ascii: bool = True,
    default: object = str,
) -> None:
    """Machine-readable JSON to stdout — THE approved emitter for ``--json`` output.

    Writes exactly ``json.dumps(data) + "\\n"`` via builtin ``print``: no Rich
    console, so no markup interpretation, no width-dependent wrapping, no color.

    Never route ``--json`` payloads through the Rich console:
    ``console.print(json.dumps(...))`` hard-wraps at the console width (80 when
    piped), inserting newlines inside string values — the output no longer
    parses. ``print_json`` below (Rich Syntax, ``word_wrap=True``) wraps the
    same way. Both corruptions are invisible on short payloads and only bite
    when a value grows past the terminal width, in the consumer's parser.

    In ``--json`` mode stdout belongs to the payload: exactly one document,
    parseable by ``json.loads``; narration goes to stderr or is suppressed.
    ``tests/cli/test_json_stdout_tripwire.py`` enforces this for every verb
    that declares ``--json`` in the command schema.
    """
    import json

    print(
        json.dumps(
            data,
            indent=indent,
            sort_keys=sort_keys,
            ensure_ascii=ensure_ascii,
            default=default,  # type: ignore[arg-type]
        )
    )


# ============================================================================
# PANELS
# ============================================================================


def panel(
    content: str,
    title: str | None = None,
    style: str = "cyan",
    border_style: str = "cyan",
):
    """Display content in a bordered panel."""
    _ensure_rich()
    console.print(_Panel(content, title=title, style=style, border_style=border_style))


def success_panel(message: str, title: str = "Success"):
    """Display success message in green panel."""
    panel(message, title=title, style=Colors.SUCCESS, border_style=Colors.SUCCESS)


def error_panel(message: str, title: str = "Error"):
    """Display error message in red panel."""
    panel(message, title=title, style=Colors.ERROR, border_style=Colors.ERROR)


def warning_panel(message: str, title: str = "Warning"):
    """Display warning message in yellow panel."""
    panel(message, title=title, style=Colors.WARNING, border_style=Colors.WARNING)


# ============================================================================
# TABLES
# ============================================================================


def create_table(
    title: str | None = None,
    columns: list[dict[str, str]] | None = None,
    show_header: bool = True,
    show_lines: bool = False,
):
    """
    Create a Rich table with standard styling.

    Args:
        title: Optional table title
        columns: List of dicts with 'name', 'style', 'justify' keys
        show_header: Whether to show column headers
        show_lines: Whether to show row lines

    Returns:
        Configured Rich Table instance

    Example:
        table = create_table("Servers", [
            {"name": "Name", "style": "cyan"},
            {"name": "Host", "style": "green"},
        ])
        table.add_row("prod", "10.0.0.1")
        print_table(table)
    """
    _ensure_rich()
    table = _Table(
        title=title,
        show_header=show_header,
        show_lines=show_lines,
        header_style="bold cyan",
    )

    if columns:
        for col in columns:
            table.add_column(
                col.get("name", ""),
                style=col.get("style", "white"),
                justify=col.get("justify", "left"),
            )

    return table


def print_table(table):
    """Print a Rich table to console."""
    console.print(table)


def format_db_output(stdout: str, query_type: str | None = None) -> None:
    """
    Format database query output with minimal colors for token efficiency.

    Only highlights critical schema elements:
    - PRI keys (bold)
    - auto_increment (dim)

    Args:
        stdout: Raw tab-separated output from database
        query_type: Optional hint ('describe', 'select', 'show')
    """
    if not stdout or not stdout.strip():
        return

    lines = stdout.strip().split("\n")
    if not lines:
        return

    # Parse header and rows
    header = lines[0].split("\t")
    rows = [line.split("\t") for line in lines[1:] if line.strip()]

    if not rows:
        # Just header, no data
        raw_print(stdout)
        return

    # Detect query type from headers if not provided
    if not query_type:
        header_lower = [h.lower() for h in header]
        if "field" in header_lower and "type" in header_lower:
            query_type = "describe"
        else:
            query_type = "select"

    # Create minimal table - no box, no colors on columns
    _ensure_rich()
    table = _Table(
        show_header=True,
        show_lines=False,
        header_style="bold",  # Just bold headers, no color
        box=None,
        padding=(0, 1),
    )

    # Add columns - no styling (saves tokens)
    for col_name in header:
        table.add_column(col_name)

    # Add rows - only highlight critical info
    for row in rows:
        formatted_row = []
        for i, val in enumerate(row):
            if i >= len(header):
                continue

            col_lower = header[i].lower() if i < len(header) else ""

            # Only color truly critical things (saves tokens)
            if query_type == "describe":
                if col_lower == "key" and val == "PRI":
                    val = "[bold]PRI[/]"  # Primary keys are important
                elif col_lower == "extra" and "auto_increment" in val.lower():
                    val = "[dim]AI[/]"  # Shorten to save tokens

            formatted_row.append(val)

        # Ensure row has same number of columns as header
        while len(formatted_row) < len(header):
            formatted_row.append("")

        table.add_row(*formatted_row[: len(header)])

    console.print(table)


def format_db_output_plain(stdout: str) -> None:
    """
    Print database output as-is for scripting/piping.
    No colors, no formatting, just raw output.
    """
    if stdout:
        raw_print(stdout)


# ============================================================================
# PROGRESS INDICATORS
# ============================================================================


def create_progress():
    """Create a progress bar with standard styling."""
    _ensure_rich()
    return _Progress(
        _SpinnerColumn(),
        _TextColumn("[progress.description]{task.description}"),
        _BarColumn(),
        _TaskProgressColumn(),
        console=console,
    )


def create_spinner(message: str = "Working...") -> "SpinnerContext":
    """Create a spinner for indeterminate operations.

    Args:
        message: The message to display next to the spinner

    Returns:
        A context manager that shows a spinner while active
    """
    return SpinnerContext(message)


class SpinnerContext:
    """Context manager for showing a spinner with a message."""

    def __init__(self, message: str):
        self.message = message
        self.status = None

    def __enter__(self):
        self.status = console.status(
            f"[{Colors.INFO}]{self.message}[/{Colors.INFO}]", spinner="dots"
        )
        self.status.__enter__()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.status:
            self.status.__exit__(exc_type, exc_val, exc_tb)
        return False


# ============================================================================
# SYNTAX HIGHLIGHTING
# ============================================================================


def print_code(
    code: str,
    language: str = "python",
    theme: str = "monokai",
    line_numbers: bool = False,
):
    """Print code with syntax highlighting."""
    Syntax = _get_syntax()
    syntax = Syntax(code, language, theme=theme, line_numbers=line_numbers, word_wrap=True)
    console.print(syntax)


def print_json(data: dict | list, indent: int = 2):
    """Print JSON with syntax highlighting — for HUMAN display only.

    Renders through Rich Syntax with ``word_wrap=True``, which hard-wraps long
    lines at the console width: the output is pretty but NOT reliably
    parseable once piped. For ``--json`` output use :func:`emit_json`.

    ``default=str``: a raw YAML config can carry YAML-native scalars (an unquoted
    ``2026-09-04`` loads as ``datetime.date``) that plain ``json.dumps`` rejects, which
    crashed ``navig config show`` on exactly the settings it exists to reveal.
    """
    import json

    json_str = json.dumps(data, indent=indent, default=str)
    print_code(json_str, language="json")


def print_yaml(yaml_content: str):
    """Print YAML with syntax highlighting."""
    print_code(yaml_content, language="yaml")


def print_sql(sql: str):
    """Print SQL with syntax highlighting."""
    print_code(sql, language="sql")


def print_path(path: str | Path):
    """Print file path with highlighting."""
    console.print(f"[{Colors.PATH}]{path}[/{Colors.PATH}]")


# ============================================================================
# TREE VIEWS
# ============================================================================


def create_tree(label: str, guide_style: str = "cyan"):
    """Create a tree structure for hierarchical data."""
    _ensure_rich()
    return _Tree(label, guide_style=guide_style)


# ============================================================================
# MARKDOWN
# ============================================================================


def print_markdown(markdown_text: str):
    """Print markdown with rich formatting."""
    Markdown = _get_markdown()
    md = Markdown(markdown_text)
    console.print(md)


# ============================================================================
# STATUS INDICATORS
# ============================================================================


def status_icon(is_good: bool) -> str:
    """Return colored status icon."""
    if is_good:
        mark = _safe_symbol("✓", "+")
        return f"[{Colors.STATUS_GOOD}]{mark}[/{Colors.STATUS_GOOD}]"
    else:
        mark = _safe_symbol("✗", "x")
        return f"[{Colors.STATUS_BAD}]{mark}[/{Colors.STATUS_BAD}]"


def status_text(text: str, is_good: bool) -> str:
    """Return colored status text."""
    color = Colors.STATUS_GOOD if is_good else Colors.STATUS_BAD
    return f"[{color}]{text}[/{color}]"


# ============================================================================
# SERVER-SPECIFIC HELPERS
# ============================================================================


def print_server_info(name: str, config: dict[str, Any]):
    """Print formatted server information."""
    table = create_table(
        title=f"Server: {name}",
        columns=[
            {"name": "Property", "style": "cyan"},
            {"name": "Value", "style": "green"},
        ],
    )

    table.add_row("Host", config.get("host", "N/A"))
    table.add_row("User", config.get("user", "N/A"))
    table.add_row("Port", str(config.get("port", 22)))

    if "database" in config:
        db = config["database"]
        table.add_row("Database", f"{db.get('type', 'N/A')} ({db.get('name', 'N/A')})")

    if "metadata" in config:
        meta = config["metadata"]
        if meta.get("os"):
            table.add_row("OS", meta["os"])
        if meta.get("php_version"):
            table.add_row("PHP", meta["php_version"])

    print_table(table)


def print_tunnel_status(tunnel_info: dict[str, Any], server_name: str):
    """Print formatted tunnel status."""
    table = create_table(
        title=f"Tunnel Status: {server_name}",
        columns=[
            {"name": "Property", "style": "cyan"},
            {"name": "Value", "style": "green"},
        ],
    )

    table.add_row("Status", status_text("RUNNING", True))
    table.add_row("Local Endpoint", f"127.0.0.1:{tunnel_info['local_port']}")
    table.add_row("Process ID", str(tunnel_info["pid"]))
    table.add_row("Started At", tunnel_info.get("started_at", "Unknown"))

    print_table(table)


# ============================================================================
# CONFIRMATION HELPERS
# ============================================================================
# OPERATION CONFIRMATION SYSTEM
# ============================================================================

# Operation type levels (lower number = more dangerous)
OPERATION_LEVELS = {
    "critical": 1,  # Most dangerous: DROP, DELETE, rm, service stop
    "standard": 2,  # State-changing: CREATE, UPDATE, uploads, config changes
    "verbose": 3,  # All operations including reads
}

# Confirmation level thresholds
# 'critical' level: only confirm critical operations (level <= 1)
# 'standard' level: confirm standard and critical (level <= 2)
# 'verbose' level: confirm all operations (level <= 3)
CONFIRMATION_THRESHOLDS = {
    "critical": 1,
    "standard": 2,
    "verbose": 3,
}


def requires_confirmation(
    operation_type: str,
    confirmation_level: str,
    execution_mode: str,
    auto_confirm: bool = False,
) -> bool:
    """
    Determine if an operation requires confirmation.

    Args:
        operation_type: Type of operation ('critical', 'standard', or 'verbose')
        confirmation_level: Configured confirmation level
        execution_mode: Configured execution mode ('interactive' or 'auto')
        auto_confirm: If True (--yes flag), bypass confirmation

    Returns:
        True if confirmation is required, False otherwise
    """
    # --yes flag bypasses all confirmation
    if auto_confirm:
        return False

    # Auto mode bypasses confirmation
    if execution_mode == "auto":
        return False

    # Check if operation level meets the confirmation threshold
    op_level = OPERATION_LEVELS.get(operation_type, 2)  # Default to standard
    threshold = CONFIRMATION_THRESHOLDS.get(confirmation_level, 2)  # Default to standard

    return op_level <= threshold


def _noninteractive_session() -> bool:
    """True when ``NAVIG_NONINTERACTIVE=1`` — no terminal exists to answer a prompt.

    Set by the deck console on the CLI child it spawns (``routes/cli.py``); a
    confirmation prompt there would block forever on stdin nobody can type into.
    """
    import os

    from navig.core.coerce import coerce_bool

    return coerce_bool(os.environ.get("NAVIG_NONINTERACTIVE"), default=False)


def confirm_operation(
    operation_name: str,
    operation_type: str = "standard",
    details: str | None = None,
    host: str | None = None,
    app: str | None = None,
    auto_confirm: bool = False,
    force_confirm: bool = False,
) -> bool:
    """
    Prompt user for confirmation based on configured level.

    This function checks the global execution mode and confirmation level
    settings, then prompts the user if confirmation is required.

    Args:
        operation_name: Name/description of the operation (e.g., "DROP DATABASE production_db")
        operation_type: Type of operation - 'critical', 'standard', or 'verbose'
        details: Optional additional details to display
        host: Optional host name for context
        app: Optional app name for context
        auto_confirm: If True (--yes flag), bypass confirmation
        force_confirm: If True (--confirm flag), force confirmation even in auto mode

    Returns:
        True if operation should proceed, False otherwise — including when the
        session is non-interactive (``NAVIG_NONINTERACTIVE=1``) and a prompt
        would be required: the operation is then refused, never auto-approved.

    Operation Types:
        - 'critical': Destructive operations (DROP, DELETE, rm, service stop)
        - 'standard': State-changing operations (CREATE, UPDATE, uploads)
        - 'verbose': All operations including read-only (SELECT, downloads)
    """
    from navig.config import get_config_manager

    config_manager = get_config_manager()
    execution_mode = config_manager.get_execution_mode()
    confirmation_level = config_manager.get_confirmation_level()

    # --confirm flag forces interactive mode for this command
    if force_confirm:
        execution_mode = "interactive"
        auto_confirm = False

    # Check if confirmation is needed
    if not requires_confirmation(operation_type, confirmation_level, execution_mode, auto_confirm):
        return True

    # A prompt is required here, but nobody can answer it: fail CLOSED (deny)
    # instead of hanging on stdin — auto-approving would defeat the point of the
    # confirmation. --yes (auto_confirm) already returned True above.
    if _noninteractive_session():
        error(
            f"non-interactive session: '{operation_name}' requires confirmation; "
            "re-run with --yes or from an interactive terminal"
        )
        return False

    # Build confirmation message
    console.print()

    # Choose icon and color based on operation type
    from navig.ui.icons import icon as _ni  # lazy: avoids startup Rich import

    if operation_type == "critical":
        op_icon = _ni("warn")
        title_color = Colors.ERROR
        title_text = "Confirm DESTRUCTIVE operation"
    elif operation_type == "standard":
        op_icon = _ni("note")
        title_color = Colors.WARNING
        title_text = "Confirm operation"
    else:
        op_icon = _ni("info")
        title_color = Colors.INFO
        title_text = "Confirm action"

    console.print(f"[{title_color}]{op_icon} {title_text}:[/{title_color}]")
    console.print(f"  [bold]{operation_name}[/bold]")

    if host:
        console.print(
            f"  [{Colors.DIM}]Host:[/{Colors.DIM}] [{Colors.SERVER}]{host}[/{Colors.SERVER}]"
        )
    if app:
        console.print(
            f"  [{Colors.DIM}]App:[/{Colors.DIM}] [{Colors.ACCENT}]{app}[/{Colors.ACCENT}]"
        )
    if details:
        console.print(f"  [{Colors.DIM}]{details}[/{Colors.DIM}]")

    console.print()

    # Default to Yes, except for critical operations (keep No for destructive ops)
    default = False if operation_type == "critical" else True

    return confirm_action("Are you sure you want to proceed?", default=default)


def classify_command(command: str) -> str:
    """
    Classify a shell command by its danger level.

    Args:
        command: Shell command to classify

    Returns:
        'critical', 'standard', or 'verbose'
    """
    command_lower = command.lower().strip()

    # Critical patterns (destructive operations)
    critical_patterns = [
        "rm ",
        "rm\t",
        "rmdir",
        "rm -rf",
        "rm -r",
        "drop database",
        "drop table",
        "truncate",
        "delete from",
        "delete ",
        "systemctl stop",
        "systemctl disable",
        "service stop",
        "service disable",
        "shutdown",
        "reboot",
        "halt",
        "poweroff",
        "dd if=",
        "mkfs",
        "fdisk",
        "parted",
        "userdel",
        "groupdel",
        ":(){:|:&};:",  # Fork bomb
    ]

    for pattern in critical_patterns:
        if pattern in command_lower:
            return "critical"

    # Standard patterns (state-changing operations)
    standard_patterns = [
        "create database",
        "create table",
        "alter table",
        "insert into",
        "update ",
        "replace into",
        "chmod",
        "chown",
        "chgrp",
        "mv ",
        "cp ",
        "ln ",
        "systemctl start",
        "systemctl restart",
        "systemctl enable",
        "service start",
        "service restart",
        "apt install",
        "apt remove",
        "apt upgrade",
        "yum install",
        "yum remove",
        "dnf install",
        "pip install",
        "npm install",
        "composer install",
        "git push",
        "git reset",
        "git checkout",
        "mysql ",
        "psql ",
        "redis-cli",
        "certbot",
        "ufw ",
        "iptables",
        "crontab",
        "at ",
    ]

    for pattern in standard_patterns:
        if pattern in command_lower:
            return "standard"

    # Default to verbose (read-only or unknown)
    return "verbose"


def classify_sql(query: str) -> str:
    """
    Classify an SQL query by its danger level: 'critical', 'standard', or 'verbose'.

    Delegates to ``navig.core.sql_classify`` — the one classifier the deck's DB route
    shares. It reads statement keywords (not substrings) and fails closed.
    """
    from navig.core.sql_classify import classify_sql as _classify

    return _classify(query)


def confirm_action(message: str, default: bool = True) -> bool:
    """
    Ask user for confirmation with rich formatting.

    Args:
        message: Question to ask
        default: Default answer if user presses Enter (default: True)

    Returns:
        True if user confirms, False otherwise
    """
    from rich.prompt import Confirm

    return Confirm.ask(f"[{Colors.PROMPT}]{message}[/{Colors.PROMPT}]", default=default)


def prompt_input(message: str, default: str | None = None, password: bool = False) -> str:
    """
    Prompt user for input with rich formatting.

    Args:
        message: Prompt message
        default: Default value
        password: Whether to hide input

    Returns:
        User input string
    """
    from rich.prompt import Prompt

    return Prompt.ask(
        f"[{Colors.PROMPT}]{message}[/{Colors.PROMPT}]",
        default=default,
        password=password,
    )


def prompt_choice(message: str, choices: list[str], default: str | None = None) -> str:
    """
    Prompt user to choose from list of options.

    Args:
        message: Prompt message
        choices: List of valid choices
        default: Default choice

    Returns:
        Selected choice
    """
    from rich.prompt import Prompt

    return Prompt.ask(
        f"[{Colors.PROMPT}]{message}[/{Colors.PROMPT}]",
        choices=choices,
        default=default,
    )


# ============================================================================
# UTILITY FUNCTIONS
# ============================================================================


def clear():
    """Clear the console screen."""
    console.clear()


def rule(title: str | None = None, style: str = "cyan"):
    """Print a horizontal rule with optional title."""
    console.rule(title, style=style)


def newline(count: int = 1):
    """Print one or more newlines."""
    for _ in range(count):
        console.print()


def get_console():
    """Get the global console instance for advanced usage."""
    return console


def format_bytes(n: int) -> str:
    """Format *n* bytes as a human-readable string (e.g. ``1.2 MB``)."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from *text*."""
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
