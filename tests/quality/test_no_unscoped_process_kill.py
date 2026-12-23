"""No unscoped, machine-wide process killer that targets navig's OWN processes.

Three separate bugs shipped the same catastrophe: a helper enumerated navig
processes by **command-line pattern** (``navig gateway start`` / ``navig.daemon.*`` /
``telegram_worker``) and then force-killed **every** match — with no ``NAVIG_CONFIG_DIR``
scoping. So an operation run under a *different* config dir (a second venv, a
temp-config shell, another brain on the same box) silently force-killed the operator's
LIVE gateway/daemon/worker, all lights green, no shutdown line:

- ``navig gateway start`` supersede + ``_free_port`` (#173 / the CLAUDE.md sharp edge),
- ``daemon/supervisor.py::_kill_orphan_daemons`` (#669), reachable via ``navig service stop``,
- ``navig bot stop`` / ``bot status`` (#672), a hand-rolled ``Get-CimInstance`` / ``pkill``.

Each was fixed the same way — scope the sweep by the process's effective config dir
(``single_instance.config_dir_of``) and never kill one you can't identify — but nothing
stopped a *fourth* from being written. This is the lock on that door.

It flags two shapes. (1) Any ``subprocess.*`` / ``os.system`` call that uses a
**command-line-match** primitive: ``pkill`` / ``pgrep`` (POSIX kill/enumerate by
pattern) or ``Get-CimInstance Win32_Process`` filtered on ``CommandLine`` (the WMI
cmdline enumeration). (2) The psutil-native form — a ``for x in psutil.process_iter(…)``
loop whose body force-kills (``.kill()`` / ``.terminate()`` / ``.send_signal()`` /
``os.kill``); enumerating the whole table and killing matches in-loop is the same
machine-wide sweep with no shell string to catch. It deliberately does NOT flag a kill
of a **specific known PID** (``taskkill /PID`` / a ``Get-CimInstance … -Filter
"ProcessId=…"`` read), a ``pkill`` in a help/hint STRING, or a ``process_iter`` loop
that only READS/lists — the danger is *pattern* enumeration feeding a kill.

The sanctioned scoped killer is ``navig.daemon.single_instance.kill_other_instances``
(pass ``config_dir=paths.config_dir()``). Legitimate cmdline-match sites that are NOT a
navig-brain kill — the scoped killer itself, browser-image cleanup, a remote SSH
``pkill`` — are an explicit ALLOWLIST, each with the reason it is safe. A new
unlisted site fails the build with a pointer to the helper.

What this proves: the *habit* (no raw cmdline-match kill outside the scoped helper),
not that every kill is provably scoped — the same tripwire shape as the SSRF-wiring and
orphan-task guards. Remaining gaps (deliberate): a *collect-pids-then-kill-in-a-separate-
loop* split evades the in-loop check, and scope is ``core/navig/`` only — plugins
(navig-mini, navig-antivirus) manage their OWN / remote / browser processes, a different
domain from the core config-dir brain, so they are out of scope here.
"""

from __future__ import annotations

import ast
from pathlib import Path

# core/tests/quality/<this> -> parents[2] == core, then /navig.
_NAVIG_ROOT = Path(__file__).resolve().parents[2] / "navig"

# Subprocess entry points whose command argument may carry a shell/CLI kill primitive.
_SUBPROCESS_FUNCS = frozenset(
    {"run", "Popen", "check_output", "call", "check_call", "getoutput", "getstatusoutput", "system"}
)

# Call sites that legitimately use a cmdline-match process primitive — each SAFE for a
# documented reason. Keyed by ``<path relative to core/navig>::<enclosing function>``
# (``<module>`` at top level), so an approval covers the reviewed function and nothing
# else: a NEW killer added anywhere — including elsewhere in an allowlisted file — fails
# the build, and test_allowlist_has_no_stale_entries proves each entry stays live.
_ALLOWLIST: dict[str, str] = {
    "daemon/single_instance.py::process_table": (
        "THE sanctioned scoped killer: kill_other_instances scopes every kill by "
        "config_dir_of; the WMI/ps enumeration here only builds the process table it filters"
    ),
    "daemon/supervisor.py::NavigDaemon._enumerate_navig_pids": (
        "_kill_orphan_daemons enumerator (_enumerate_navig_pids) — its results are scoped "
        "by config_dir_of before any kill (#669); _verify_daemon_pid reads a specific PID"
    ),
    "builtins/mini_control/plugin.py::cmd_deploy": (
        "a REMOTE `navig run --host <ssh>` pkill of the deployed agent.py on the SSH target "
        "— not a local navig process, cannot reach the operator's brain"
    ),
}


def _call_strings(node: ast.AST) -> list[str]:
    """Every string-constant value anywhere inside a Call node (argv items, f-string parts)."""
    return [
        n.value
        for n in ast.walk(node)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def _assigned_strings(scope: ast.AST | None, name: str) -> list[str]:
    """String constants assigned to ``name`` anywhere in ``scope``.

    ``cmd = ["pkill", "-f", "navig.daemon"]; subprocess.run(cmd)`` keeps every string out
    of the Call node, so the strings are followed back to the assignments in the
    enclosing function (or module) -- every one of them, which errs toward flagging.
    """
    if scope is None:
        return []
    found: list[str] = []
    for n in ast.walk(scope):
        if isinstance(n, ast.Assign):
            targets = n.targets
        elif isinstance(n, (ast.AugAssign, ast.AnnAssign)) and n.value is not None:
            targets = [n.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            found += _call_strings(n.value)
    return found


def _is_subprocess_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _SUBPROCESS_FUNCS
    )


def _cmdline_match_primitive(node: ast.Call, scope: ast.AST | None = None) -> str | None:
    """Return a label if this subprocess call uses a command-line-MATCH process primitive.

    ``scope`` is the enclosing function or module; a command passed as a bare name is
    resolved through its assignments there. Returns None for specific-PID kills and
    PID-filtered reads (both safe).
    """
    strings = _call_strings(node)
    for arg in [*node.args, *(k.value for k in node.keywords)]:
        if isinstance(arg, ast.Name):
            strings += _assigned_strings(scope, arg.id)
    s = " ".join(strings).lower()
    if "pkill" in s or "pgrep" in s:
        return "pkill/pgrep (cmdline-match process enumeration/kill)"
    # WMI: only a CommandLine *filter* (Where-Object / -like / -match) is a pattern
    # enumeration. `-Filter "ProcessId=N"` reads one known PID — not flagged.
    if (
        "get-ciminstance" in s
        and "win32_process" in s
        and "commandline" in s
        and ("where-object" in s or "-like" in s or "-match" in s)
    ):
        return "Get-CimInstance Win32_Process | CommandLine filter (cmdline-match enumeration)"
    return None


# Killing methods that, called inside a psutil.process_iter loop, turn a whole-table
# enumeration into a kill. os.kill(...) shares the ``kill`` attribute name and is caught too.
_KILL_METHODS = frozenset({"kill", "terminate", "send_signal"})
_PSUTIL_KILL_LOOP = "psutil.process_iter loop body calls ."


def _psutil_kill_loop(node: ast.AST) -> str | None:
    """Flag a ``for x in psutil.process_iter(...)`` loop whose body force-kills.

    Enumerating the whole process table and killing matches in the loop body is the
    psutil-native form of the machine-wide cmdline-match kill — no ``pkill``/``pgrep``/WMI
    string for the primitive detector to catch. A loop that only READS/lists is NOT
    flagged. The sanctioned killer builds its table with ``process_iter`` but kills
    OUTSIDE the loop (in ``kill_other_instances``), so its loop body never matches.
    """
    if not (
        isinstance(node, ast.For)
        and isinstance(node.iter, ast.Call)
        and isinstance(node.iter.func, ast.Attribute)
        and node.iter.func.attr == "process_iter"
    ):
        return None
    for inner in ast.walk(ast.Module(body=node.body, type_ignores=[])):
        if (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Attribute)
            and inner.func.attr in _KILL_METHODS
        ):
            return f"{_PSUTIL_KILL_LOOP}{inner.func.attr}() (enumerate-then-kill)"
    return None


def _tree_violations(tree: ast.Module, rel: str) -> list[tuple[str, int, str]]:
    """``(site, line, why)`` per violation; ``site`` is ``rel::<enclosing qualname>``."""
    out: list[tuple[str, int, str]] = []
    stack: list[tuple[ast.AST, str, ast.AST]] = [(tree, "", tree)]
    while stack:
        node, qual, scope = stack.pop()
        why = None
        if _is_subprocess_call(node):
            why = _cmdline_match_primitive(node, scope)
        elif isinstance(node, ast.For):
            why = _psutil_kill_loop(node)
        if why:
            out.append((f"{rel}::{qual or '<module>'}", node.lineno, why))
        child_qual, child_scope = qual, scope
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            child_qual = f"{qual}.{node.name}" if qual else node.name
            if not isinstance(node, ast.ClassDef):
                child_scope = node
        stack.extend((c, child_qual, child_scope) for c in ast.iter_child_nodes(node))
    return out


def _violations() -> list[tuple[str, int, str]]:
    out: list[tuple[str, int, str]] = []
    for path in _NAVIG_ROOT.rglob("*.py"):
        rel = path.relative_to(_NAVIG_ROOT).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        out += _tree_violations(tree, rel)
    return out


def _offenders(violations: list[tuple[str, int, str]]) -> list[tuple[str, int, str]]:
    """Violations the allowlist does not excuse.

    The allowlist documents why each file's *command-string* sites are safe. It never
    excuses a psutil enumerate-then-kill loop: a new one in an allowlisted file is the same
    machine-wide sweep, and no entry's reason covers it.
    """
    return [
        (rel, ln, why)
        for rel, ln, why in violations
        if rel not in _ALLOWLIST or why.startswith(_PSUTIL_KILL_LOOP)
    ]


def test_no_unscoped_navig_process_killer():
    offenders = _offenders(_violations())
    assert not offenders, (
        "Unscoped command-line-match process killer(s) found. Route the kill through "
        "navig.daemon.single_instance.kill_other_instances(patterns, config_dir=paths.config_dir()) "
        "— which scopes every kill by config_dir_of — or add an allowlist entry with the "
        "reason it is not a navig-brain kill:\n"
        + "\n".join(f"  {rel}:{ln}  {why}" for rel, ln, why in offenders)
    )


def test_allowlist_has_no_stale_entries():
    flagged = {rel for rel, _, _ in _violations()}
    stale = sorted(rel for rel in _ALLOWLIST if rel not in flagged)
    assert not stale, (
        "Allowlist entries no longer contain a flagged primitive (remove them so the "
        f"list stays honest): {stale}"
    )


# ── detector teeth: real bug shape flags, safe shapes don't ──────────────────


def _first_call(src: str) -> ast.Call:
    tree = ast.parse(src)
    return next(n for n in ast.walk(tree) if isinstance(n, ast.Call))


def _first_subprocess_call(src: str) -> ast.Call:
    tree = ast.parse(src)
    return next(n for n in ast.walk(tree) if _is_subprocess_call(n))


def test_detector_flags_unscoped_pkill():
    node = _first_subprocess_call('subprocess.run(["pkill", "-f", "navig gateway start"])')
    assert _cmdline_match_primitive(node) is not None


def test_detector_flags_wmi_commandline_like():
    node = _first_subprocess_call(
        'subprocess.run(["powershell", "-Command", '
        '"Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like \'*navig gateway*\' }"])'
    )
    assert _cmdline_match_primitive(node) is not None


def test_detector_ignores_specific_pid_taskkill():
    node = _first_subprocess_call('subprocess.run(["taskkill", "/F", "/PID", str(pid), "/T"])')
    assert _cmdline_match_primitive(node) is None


def test_detector_ignores_processid_filter_read():
    # `_verify_daemon_pid` reads ONE known PID's cmdline — not a pattern enumeration.
    node = _first_subprocess_call(
        'subprocess.run(["powershell", "-Command", '
        'f\'(Get-CimInstance Win32_Process -Filter "ProcessId={pid}").CommandLine\'])'
    )
    assert _cmdline_match_primitive(node) is None


def _first_for(src: str) -> ast.For:
    return next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.For))


def test_detector_flags_psutil_iter_then_kill():
    src = (
        "for p in psutil.process_iter(['pid', 'cmdline']):\n"
        "    if 'navig gateway' in ' '.join(p.info['cmdline'] or []):\n"
        "        p.kill()\n"
    )
    assert _psutil_kill_loop(_first_for(src)) is not None


def test_detector_flags_psutil_iter_then_os_kill():
    src = "for p in psutil.process_iter(['pid']):\n    os.kill(p.pid, signal.SIGKILL)\n"
    assert _psutil_kill_loop(_first_for(src)) is not None


def test_detector_ignores_psutil_iter_listing():
    # A process_iter loop that only READS/lists (no kill) is fine — monitor/processes list,
    # and the scoped killer's table build (kill happens in a separate loop).
    src = (
        "for p in psutil.process_iter(['pid', 'name']):\n"
        "    rows.append((p.info['pid'], p.info['name']))\n"
    )
    assert _psutil_kill_loop(_first_for(src)) is None


def test_detector_flags_pkill_via_local_variable():
    src = (
        "def stop():\n"
        "    cmd = ['pkill', '-f', 'navig.daemon']\n"
        "    subprocess.run(cmd)\n"
    )
    assert _tree_violations(ast.parse(src), "x.py") == [
        ("x.py::stop", 3, "pkill/pgrep (cmdline-match process enumeration/kill)")
    ]


def test_detector_ignores_a_local_variable_with_a_specific_pid():
    src = "def stop(pid):\n    cmd = ['taskkill', '/F', '/PID', str(pid)]\n    subprocess.run(cmd)\n"
    assert _tree_violations(ast.parse(src), "x.py") == []


def test_an_allowlisted_file_still_reports_a_new_killer_elsewhere():
    """The allowlist approves a reviewed FUNCTION, not every future call in its file."""
    src = (
        "def process_table():\n"
        "    subprocess.run(['pgrep', '-af', 'navig'])\n"
        "def new_sweep():\n"
        "    subprocess.run(['pkill', '-f', 'navig gateway'])\n"
    )
    sites = [site for site, _ln, _why in _tree_violations(ast.parse(src), "daemon/single_instance.py")]
    assert "daemon/single_instance.py::process_table" in _ALLOWLIST
    assert [s for s in sites if s not in _ALLOWLIST] == ["daemon/single_instance.py::new_sweep"]


def test_detector_ignores_pkill_in_a_hint_string():
    # `pkill` in a help/hint string is not a subprocess call, so it is never a violation.
    assert not _is_subprocess_call(_first_call('ch.info("kill it manually: pkill -f navig gateway")'))


def test_allowlist_does_not_excuse_a_psutil_kill_loop():
    # A process_iter kill loop added to an allowlisted module must still fail the build;
    # only that file's documented command-string sites are excused.
    SITE = "daemon/supervisor.py::NavigDaemon._enumerate_navig_pids"
    why = _psutil_kill_loop(_first_for("for p in psutil.process_iter():\n    p.kill()\n"))
    assert why is not None
    assert _offenders([(SITE, 1, why)]) == [(SITE, 1, why)]
    cmd = "pkill/pgrep (cmdline-match process enumeration/kill)"
    assert _offenders([(SITE, 2, cmd)]) == []
