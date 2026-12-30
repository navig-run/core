"""
Cross-platform process management — find and kill processes by name, group,
or special selector (Chrome tab renderers, etc.).

Pure psutil-based — no shell-outs, no platform branches in the caller.
Returns plain dicts so the same module is usable from Telegram handlers,
the CLI, Deck REST routes, and tests.

`monitor.py` stays read-only by contract; destructive operations live here.
"""

from __future__ import annotations

import functools
import json
import logging
import math
import os
import posixpath
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import psutil  # type: ignore[import-untyped]
except ImportError:
    psutil = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# ─── Built-in process groups ────────────────────────────────────────────────
# group name → list of substring patterns matched (case-insensitive) against
# the psutil process name. "node" matches both "node" (Linux/Mac) and
# "node.exe" (Windows) because we use substring match.
KNOWN_GROUPS: dict[str, list[str]] = {
    "node":       ["node"],
    "python":     ["python", "pythonw"],
    "powershell": ["powershell", "pwsh"],
    "pwsh":       ["pwsh"],
    "conhost":    ["conhost"],
    "windows-terminal": ["windowsterminal"],
    "esbuild":    ["esbuild"],
    "git":        ["git"],
    # Special selectors handled by dedicated finders, not name match:
    #   "chrome-tabs"           → Chrome renderer procs excluding extension hosts
    #   "chrome-all-renderers"  → all Chrome renderer procs (tabs + extensions)
    #   "chrome"                → every chrome.exe (browser + GPU + renderers)
    #   "claude-idle"           → Claude Code sessions proven idle (see classify_claude_sessions)
}

# Groups requiring extra caution — these may include the running daemon
# or system-critical processes. Caller should warn the user.
SELF_RISKY_GROUPS: set[str] = {"python", "powershell", "pwsh"}


# ─── Types ──────────────────────────────────────────────────────────────────
ProcInfo = dict[str, Any]   # {pid, name, cmdline, username, created_at}
KillReport = dict[str, Any] # {killed: [...], failed: [...], skipped: [...], group, dry_run, ts}


def _psutil_available() -> bool:
    return psutil is not None


def _to_info(p: "psutil.Process") -> ProcInfo:
    try:
        cmdline = p.cmdline()
    except Exception:
        cmdline = []
    try:
        username = p.username()
    except Exception:
        username = ""
    try:
        created = datetime.fromtimestamp(p.create_time(), tz=timezone.utc).isoformat()
    except Exception:
        created = ""
    try:
        name = p.name()
    except Exception:
        name = ""
    return {
        "pid": p.pid,
        "name": name,
        "cmdline": cmdline,
        "username": username,
        "created_at": created,
    }


# ─── Finders ────────────────────────────────────────────────────────────────

def find_processes_by_name(patterns: list[str]) -> list[ProcInfo]:
    """Return processes whose `name()` contains any of the substring patterns
    (case-insensitive). Substring match handles `node` ↔ `node.exe` and
    Windows/Linux variants uniformly."""
    if not _psutil_available() or not patterns:
        return []
    needles = [p.lower() for p in patterns]
    out: list[ProcInfo] = []
    for p in psutil.process_iter(["name"]):
        try:
            n = (p.info.get("name") or "").lower()
            if not n:
                continue
            if any(needle in n for needle in needles):
                out.append(_to_info(p))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return out


def find_chrome_renderers(
    include_extensions: bool = False, include_automation: bool = False
) -> list[ProcInfo]:
    """Find Chrome renderer processes (each browser tab is one renderer).
    `include_extensions=False` excludes extension hosts so killing only kills tabs.

    Automation browsers are spared unless `include_automation=True`: a test
    harness, `navig cdp` or any other driver launches Chrome with an explicit
    --user-data-dir, and its renderers carry it; the operator's own Chrome /
    Beta / Dev run their default profile and never do. Crashing a harness
    browser's renderer silently fails someone's live test run.

    Works the same way on Win/Linux/Mac because Chrome uses the same
    command-line flags everywhere — psutil exposes cmdline uniformly.
    """
    if not _psutil_available():
        return []
    out: list[ProcInfo] = []
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (p.info.get("name") or "").lower()
            if "chrome" not in name and "chromium" not in name:
                continue
            cmd_parts = p.info.get("cmdline") or []
            cmd = " ".join(cmd_parts)
            if "--type=renderer" not in cmd:
                continue
            if not include_automation and "--user-data-dir=" in cmd:
                continue
            is_extension = "--extension-process" in cmd
            if is_extension and not include_extensions:
                continue
            out.append(_to_info(p))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return out


#: Install-folder name -> channel label. Every channel runs as chrome.exe; the
#: folder (…\Google\<folder>\Application\chrome.exe) is the only tell.
_CHROME_CHANNELS = {"chrome": "stable", "chrome beta": "beta", "chrome dev": "dev", "chrome sxs": "canary"}


def chrome_channel(cmdline: list[str]) -> str:
    """stable / beta / dev / canary from the executable path, else 'chromium'."""
    exe = (cmdline[0] if cmdline else "").replace("\\", "/").lower()
    parts = exe.split("/")
    if "application" in parts:
        folder = parts[parts.index("application") - 1]
        return _CHROME_CHANNELS.get(folder, folder or "chromium")
    return "chromium" if "chromium" in exe else "stable"


def find_chrome_extensions(
    channels: set[str] | None = None, include_automation: bool = False
) -> list[ProcInfo]:
    """Only Chrome's extension processes (renderers launched with
    --extension-process), optionally limited to some channels. Tabs untouched;
    automation browsers spared (see find_chrome_renderers)."""
    out = []
    for info in find_chrome_renderers(include_extensions=True, include_automation=include_automation):
        cmd = info.get("cmdline") or []
        if "--extension-process" not in cmd and "--extension-process" not in " ".join(cmd):
            continue
        info["channel"] = chrome_channel(cmd)
        if channels and info["channel"] not in channels:
            continue
        out.append(info)
    return out


def find_processes_by_group(group: str) -> list[ProcInfo]:
    """Find processes belonging to a built-in group or a special selector."""
    g = group.strip().lower()
    if g == "chrome-tabs":
        return find_chrome_renderers(include_extensions=False)
    if g in ("chrome-all-renderers", "chrome-renderers"):
        return find_chrome_renderers(include_extensions=True)
    if g == "chrome-extensions":
        return find_chrome_extensions()
    if g == "chrome":
        return find_processes_by_name(["chrome", "chromium"])
    if g == "claude-idle":
        return find_idle_claude_sessions()
    if g in KNOWN_GROUPS:
        return find_processes_by_name(KNOWN_GROUPS[g])
    # Fallback: treat as a name pattern itself
    return find_processes_by_name([g])


def available_ram_bytes() -> int | None:
    """System RAM available right now (psutil `virtual_memory().available`), or
    None when psutil is missing or the read fails — callers must treat None as
    "unknown", never as zero."""
    if not _psutil_available():
        return None
    try:
        return int(psutil.virtual_memory().available)
    except Exception:
        return None


# ─── Killers ────────────────────────────────────────────────────────────────

def _self_pids() -> set[int]:
    """PIDs to protect when exclude_self=True: this process + its parent."""
    out = {os.getpid()}
    if _psutil_available():
        try:
            out.add(psutil.Process(os.getpid()).ppid())
        except Exception:
            pass
    return out


def _safe_name(p: "psutil.Process") -> str:
    """Process name for a report line — a denied process may refuse even this."""
    try:
        return p.name()
    except Exception:  # noqa: BLE001
        return ""


def kill_processes(
    procs: list[ProcInfo],
    force: bool = False,
    exclude_self: bool = True,
    timeout: float = 3.0,
) -> KillReport:
    """Terminate (or kill if force=True) the given processes.

    - `force=False` → graceful `terminate()` (SIGTERM on POSIX, TerminateProcess on Win).
      If the process doesn't exit within `timeout`, falls back to `kill()`.
    - `force=True` → immediate `kill()` (SIGKILL on POSIX).
    - `exclude_self=True` → skip our own PID + parent PID (prevents NAVIG daemon
      from terminating itself when targeting "python" or "pwsh").
    """
    report: KillReport = {
        "killed": [],
        "failed": [],
        "skipped": [],
        "force": force,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    if not _psutil_available():
        report["failed"].append({"pid": 0, "name": "", "reason": "psutil not installed"})
        return report

    self_pids = _self_pids() if exclude_self else set()
    to_kill: list[psutil.Process] = []

    for info in procs:
        pid = info["pid"]
        if pid in self_pids:
            report["skipped"].append({**info, "reason": "self-protected"})
            continue
        try:
            to_kill.append(psutil.Process(pid))
        except psutil.NoSuchProcess:
            report["skipped"].append({**info, "reason": "already gone"})
        except psutil.AccessDenied:
            report["failed"].append({**info, "reason": "access denied"})

    if not to_kill:
        return report

    # Fire off the terminate/kill call. Only processes whose kill actually went
    # through are kept for the wait: psutil.wait_procs() calls OpenProcess on
    # every pid, and for an elevated target it raises psutil.AccessDenied
    # UNCAUGHT — which crashed `navig kill claude-idle` on 2026-10-15
    # (pid=146080, VS Code-owned) right after successfully killing its
    # sibling. A refused kill must end as a report entry, never an exception.
    waiting: list[psutil.Process] = []
    for p in to_kill:
        try:
            if force:
                p.kill()
            else:
                p.terminate()
            waiting.append(p)
        except psutil.NoSuchProcess:
            report["killed"].append({"pid": p.pid, "name": "", "reason": "already exited"})
        except psutil.AccessDenied as exc:
            report["failed"].append({"pid": p.pid, "name": _safe_name(p), "reason": f"access denied: {exc}"})
        except Exception as exc:
            report["failed"].append({"pid": p.pid, "name": "", "reason": str(exc)})

    # Wait, then escalate any survivors to kill()
    try:
        gone, alive = psutil.wait_procs(waiting, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - a wait failure must degrade, not crash the CLI
        report["failed"].extend(
            {"pid": p.pid, "name": _safe_name(p), "reason": f"wait failed: {exc}"} for p in waiting
        )
        gone, alive = [], []
    for p in gone:
        try:
            report["killed"].append({"pid": p.pid, "name": p.name() if p.is_running() else ""})
        except Exception:
            report["killed"].append({"pid": p.pid, "name": ""})

    for p in alive:
        try:
            p.kill()
            report["killed"].append({"pid": p.pid, "name": p.name(), "escalated": True})
        except psutil.NoSuchProcess:
            report["killed"].append({"pid": p.pid, "name": "", "escalated": True})
        except Exception as exc:
            report["failed"].append({"pid": p.pid, "name": "", "reason": f"escalation failed: {exc}"})

    return report


def kill_group(
    group: str,
    force: bool = False,
    dry_run: bool = False,
    exclude_self: bool = True,
) -> KillReport:
    """Find all processes in a group and kill them (or just enumerate if dry_run)."""
    procs = find_processes_by_group(group)
    if dry_run:
        return {
            "killed": [],
            "failed": [],
            "skipped": [],
            "candidates": procs,
            "group": group,
            "force": force,
            "dry_run": True,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
    report = kill_processes(procs, force=force, exclude_self=exclude_self)
    report["group"] = group
    report["dry_run"] = False
    report["candidates"] = procs
    return report


def list_known_groups() -> list[str]:
    """Names callable as group identifiers (for `/kill <group>` autocomplete)."""
    return sorted(KNOWN_GROUPS.keys()) + [
        "chrome", "chrome-tabs", "chrome-all-renderers", "chrome-extensions", "claude-idle",
    ]


# ─── Phantoms: parentless and/or suspended processes ─────────────────────────
# A leftover is NOT the same as an idle process: an orphaned CI gate is still
# doing real work for a session that has since gone away, and killing it loses
# that work. So every view here reports the parent, the suspension state and —
# when asked — a measured CPU delta, and the CLI never auto-kills from it.


#: Windows-critical processes that ARE mechanically parentless — csrss is
#: reparented when its launcher goes, wininit/winlogon outlive theirs — and are
#: therefore exactly what a naive "parent is gone" scan reports as phantoms.
#: Reporting them is noise; acting on them is impossible (the OS refuses) and,
#: had it been possible, fatal. Skipped outright, with the reason documented
#: rather than left as a mystery gap in the listing.
_SYSTEM_CRITICAL_NAMES: set[str] = {
    "system", "registry", "idle", "memory compression", "secure system",
    "smss", "csrss", "wininit", "winlogon", "lsass", "services", "svchost",
    "fontdrvhost", "dwm", "sihost", "taskhostw", "font cache", "daservice",
    "la57host", "memcompression",
}


def _is_system_process(name: str, username: str) -> bool:
    """True for Windows internals that are parentless by design, not leftovers."""
    if name.lower().removesuffix(".exe") in _SYSTEM_CRITICAL_NAMES:
        return True
    # SYSTEM-owned background work is the service manager's, never ours to reap.
    u = username.lower()
    return bool(u) and (
        "nt authority\\system" in u or u == "system" or "nt authority\\local service" in u
        or "nt authority\\network service" in u
    )


def _has_suspended_thread(p: "psutil.Process") -> bool:
    r"""True when the process has at least one thread parked in ``Suspended``.

    Task Manager's "Suspended" column is exactly this. Windows-only in
    practice; anywhere the wait reason is unavailable the answer is False
    ("not suspended") rather than an error — absence of evidence here must not
    fail an inventory.
    """
    try:
        return any(getattr(t, "wait_reason", None) == "Suspended" for t in p.threads())
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError, AttributeError, NotImplementedError):
        return False


def _cpu_by_process(pid: int) -> dict[tuple[int, float], float]:
    """CPU seconds of *pid* and every descendant, keyed by (pid, create time).

    Per process, never summed first: a worker that exits mid-sample would take its
    lifetime total out of the sum and hide what the rest of the tree burnt.
    """
    out: dict[tuple[int, float], float] = {}
    try:
        root = psutil.Process(pid)
        for proc in [root, *root.children(recursive=True)]:
            try:
                ct = proc.cpu_times()
                born = float(proc.create_time())
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            out[(int(proc.pid), born)] = float(getattr(ct, "user", 0.0)) + float(
                getattr(ct, "system", 0.0)
            )
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError, TypeError, ValueError):
        return out
    return out


def find_orphan_processes() -> list[ProcInfo]:
    r"""Every process whose parent no longer exists — the definition of a leftover.

    Returns plain dicts shaped like :class:`ProcInfo` plus ``ppid``,
    ``parent_alive`` and ``suspended``, so callers can sort and render them
    without touching psutil. Processes with a live parent are omitted: that is
    the whole distinction between "still owned" and "abandoned".

    Deliberately does NOT judge whether a leftover is safe to kill — that needs
    a CPU sample (see :func:`sample_cpu_delta`), and a parentless gate is still
    a gate.
    """
    if not _psutil_available():
        return []
    rows: list[ProcInfo] = []
    for p in psutil.process_iter(["pid", "ppid", "name", "cmdline", "username"]):
        try:
            ppid = int(p.info.get("ppid") or 0)
            if ppid <= 0:
                # System / Idle / kernel: no parent by definition, not an orphan.
                # On Windows a real leftover keeps its DEAD parent's stale ppid,
                # which pid_exists() below correctly reports as gone.
                continue
            name = p.info.get("name") or ""
            if _is_system_process(name, p.info.get("username") or ""):
                continue
            try:
                parent_alive = psutil.pid_exists(ppid)
            except OSError:
                continue  # probe failed — never claim "orphan" on an error
            if parent_alive:
                continue
            rows.append({
                "pid": int(p.info["pid"]),
                "ppid": ppid,
                "parent_alive": False,
                "name": name,
                "cmdline": p.info.get("cmdline") or [],
                "suspended": _has_suspended_thread(p),
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError, ValueError, TypeError):
            continue  # it exited between list and read — not a finding
    return rows


def sample_cpu_delta(procs: list[ProcInfo], seconds: float = 3.0) -> list[ProcInfo]:
    """Measure real CPU burn over *seconds* for each pid's whole tree.

    The one signal that separates a phantom from a gate a session still needs:
    a wedged leftover reads ``0.00`` while a live `npm run land` keeps climbing
    (measured: +2.44 s over a 6 s window). Returns the rows annotated with
    ``cpu_before`` / ``cpu_after`` / ``cpu_delta``; rows whose process vanished
    mid-sample keep 0.0 and are left for the caller to report as gone.
    """
    if not _psutil_available() or not procs:
        return procs
    before: dict[Any, dict[tuple[int, float], float]] = {}
    for row in procs:
        before[row.get("pid")] = _cpu_by_process(row.get("pid"))
    if seconds > 0:
        time.sleep(seconds)
    for row in procs:
        after = _cpu_by_process(row.get("pid"))
        start = before.get(row.get("pid"), {})
        row["cpu_before"] = round(sum(start.values()), 2)
        row["cpu_after"] = round(sum(after.values()), 2)
        # A process born inside the window spent all of its time inside it.
        row["cpu_delta"] = round(
            sum(max(0.0, total - start.get(key, 0.0)) for key, total in after.items()), 2
        )
    return procs


#: Shells and tools that exist to run something ELSE for somebody. A parentless
#: one of these has nobody left to collect it — that is what "leftover" means.
#: Deliberately NOT inferred from the command line: `kind` reads `tail` as its
#: own exe stem, which is indistinguishable from KeePass reading as `KeePass`.
#: A desktop app that outlives its launcher is NORMAL on Windows, so naming
#: apps by this list (and everything else as `app`) is the direction that
#: cannot talk an operator into killing their own KeePass.
_TOOL_NAMES: set[str] = {
    "bash", "sh", "cmd", "powershell", "pwsh", "windowsterminal", "conhost",
    "python", "pythonw", "py", "node", "npm", "npx", "pnpm", "yarn", "bun",
    "git", "sleep", "head", "tail", "timeout", "wscript", "cscript", "adb",
    "wsl", "timeout.exe", "rg", "grep", "findstr", "jq", "curl", "wget",
    "esbuild", "tsc", "tsserver", "deno", "make", "cmake", "ninja", "cargo",
}


def classify_phantoms(procs: list[ProcInfo]) -> list[ProcInfo]:
    """Tag each row with a verdict: ``leftover`` · ``app`` · ``working`` · ``unknown``.

    Order matters, and every step is a refusal to over-claim:

    - ``unknown`` when nothing was sampled. A 0 s sample must never read as
      "safe" — the cost of a false *dead* is a lost gate, the cost of a false
      *unknown* is one extra question.
    - ``working`` whenever CPU was burned in the window, whatever its parent.
      An orphaned `npm run land` is still somebody's gate.
    - otherwise idle: ``leftover`` only for a shell/tool (see
      :data:`_TOOL_NAMES`), ``app`` for a desktop program that simply
      outlived its launcher. Only ``leftover`` is a kill candidate.
    """
    for row in procs:
        if "cpu_delta" not in row:
            row["verdict"] = "unknown"
        elif row["cpu_delta"] > 0.01:
            row["verdict"] = "working"
        else:
            name = (row.get("name") or "").lower().removesuffix(".exe")
            row["verdict"] = "leftover" if name in _TOOL_NAMES else "app"
    return procs


#: Windows system processes that must never be named as a kill target, whatever
#: the operator typed. 0 = System Idle, 4 = System; killing either is refused
#: by the OS anyway, but refusing here says WHY instead of showing "access denied".
_UNKILLABLE_PIDS: set[int] = {0, 1, 2, 3, 4}


def processes_by_pid(spec: str) -> tuple[list[ProcInfo], list[str]]:
    r"""Resolve an explicit ``--pid`` list into rows, plus the tokens it rejected.

    Returns ``(rows, bad_tokens)`` rather than raising: a typo in one of five
    PIDs should kill the four that exist and report the fifth, not refuse all
    five. Empty rows means nothing matched — the caller decides what that
    exit code means. PIDs that are gone are reported as ``bad`` with a reason,
    because a silent no-op on a stale PID reads as success.
    """
    rows: list[ProcInfo] = []
    bad: list[str] = []
    if not _psutil_available():
        return [], [spec] if spec.strip() else []
    for tok in str(spec).replace(" ", "").split(","):
        if not tok:
            continue
        try:
            pid = int(tok)
        except ValueError:
            bad.append(tok)
            continue
        if pid in _UNKILLABLE_PIDS:
            bad.append(f"{pid} (system process)")
            continue
        try:
            p = psutil.Process(pid)
            rows.append({"pid": pid, "name": p.name(), "cmdline": p.cmdline()})
        except psutil.NoSuchProcess:
            bad.append(f"{pid} (no such process)")
        except psutil.AccessDenied:
            # It exists — just not ours to describe. Keep it: the kill attempt
            # then reports "access denied" for this exact pid, which is honest.
            rows.append({"pid": pid, "name": "?", "cmdline": []})
        except (OSError, ValueError, TypeError):
            bad.append(tok)
    return rows, bad


# ─── Read-only enrichment: memory, project, owner ───────────────────────────
# Answers "which project is this node.exe from, and is anyone still driving it?"
# Nothing here kills — describe_processes() only reads.

#: Process names (no ".exe", lowercase) that own a dev tree: an agent session,
#: an editor window or a terminal multiplexer. The nearest one up the parent
#: chain is reported as the process's owner.
OWNER_NAMES: frozenset[str] = frozenset(
    {
        "claude",
        "code",
        "vscodium",
        "cursor",
        "windsurf",
        "windowsterminal",
        "tmux",
        "screen",
        "sshd",
        "navig-os",
    }
)

# Interpreter flags whose NEXT argument is a value, not the script being run.
_VALUE_FLAGS = frozenset({"-r", "--require", "--import", "--loader", "--experimental-loader", "-c"})


def _mem_mb(p: "psutil.Process") -> float:
    """Private (commit) bytes on Windows — what actually exhausts the commit limit;
    RSS elsewhere, where psutil exposes no cheap private figure."""
    mi = p.memory_info()
    return (getattr(mi, "private", 0) or mi.rss) / 2**20


def project_of(cwd: str) -> str:
    """Label a working directory by its git repository.

    `<repo>` for a checkout (or any dir inside one), `<repo>:<worktree>` for a
    linked git worktree wherever it lives, and the folder name when no repo
    encloses it.
    """
    if not cwd:
        return ""
    p = Path(cwd)
    return repo_label(cwd) or p.name or str(p)


def project_from_cmdline(cmdline: list[str]) -> str:
    """Infer the project from the first command-line path inside a git repo.

    The fallback when the cwd is unreadable: on Windows psutil can read an
    elevated parent's child's cmdline but not its cwd. Paths outside any repo
    (node.exe itself, a global npx-cli.js) are skipped rather than mislabelled.
    """
    for arg in cmdline[1:]:
        if not arg or arg.startswith("-") or not (os.sep in arg or "/" in arg):
            continue
        path = os.path.normpath(arg.replace("/", os.sep))
        if not os.path.isabs(path):
            continue
        label = repo_label(os.path.dirname(path))
        if label:
            return label
    return ""


@functools.lru_cache(maxsize=1024)
def repo_label(path: str) -> str | None:
    """`repo` / `repo:worktree` for the git repo enclosing `path`, else None."""
    if not path:
        return None
    p = Path(path)
    for d in (p, *p.parents):
        git = d / ".git"
        if git.is_dir():
            return d.name
        if git.is_file():
            # A linked worktree's .git is a file: "gitdir: <main>/.git/worktrees/<slug>".
            try:
                line = git.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return d.name
            if line.startswith("gitdir:"):
                gd = Path(line[len("gitdir:") :].strip())
                if not gd.is_absolute():
                    gd = d / gd
                if gd.parent.name == "worktrees" and gd.parent.parent.name == ".git":
                    return f"{gd.parent.parent.parent.name}:{d.name}"
            return d.name
    return None


def process_kind(cmdline: list[str]) -> str:
    """Short label for what a process runs: the package for anything under
    node_modules (pnpm's nested layout included), else the script's stem."""
    if not cmdline:
        return ""
    args: list[str] = []
    skip = after_flag = module = False
    for a in cmdline[1:]:
        if not a:
            continue
        if module:  # `python -m pytest`: the module IS what runs
            args.append(a)
            break
        if skip:
            skip = False
            continue
        if a == "-m":
            module = True
            continue
        if a in _VALUE_FLAGS:
            skip = True
            continue
        if a.startswith("-"):
            after_flag = True
            continue
        # A bare word right after an unknown flag is that flag's value
        # (`--output-format stream-json`); a script or path is never bare.
        if after_flag and not any(ch in a for ch in "/\\."):
            after_flag = False
            continue
        args.append(a)
        break
    if not args:
        return Path(cmdline[0]).stem
    # Collapse ".bin/../next" (npm shims) so the package, not ".bin", is reported.
    first = posixpath.normpath(args[0].replace("\\", "/"))
    if "node_modules/" in first:
        tail = first.rsplit("node_modules/", 1)[1].split("/")
        return "/".join(tail[:2]) if tail[0].startswith("@") else tail[0]
    return Path(first).stem or first


def _ppid_map() -> dict[int, int]:
    """pid -> ppid in ONE snapshot.

    On Windows every Process.ppid() call takes a full system snapshot (~90 ms on a
    1,500-process box), so asking each process costs minutes; psutil's platform
    layer exposes the whole map from a single snapshot. Fall back to per-process
    reads where that private helper is missing.
    """
    fn = getattr(getattr(psutil, "_psplatform", None), "ppid_map", None)
    if callable(fn):
        try:
            return dict(fn())
        except Exception:
            pass
    out: dict[int, int] = {}
    for p in psutil.process_iter(["pid", "ppid"]):
        out[p.info["pid"]] = p.info.get("ppid") or 0
    return out


class _CreateTimes(dict):
    """pid -> create_time, read on first use: only ancestors actually walked pay
    for it (an elevated process's create_time costs ~120 ms on Windows)."""

    def __missing__(self, pid: int) -> float:
        try:
            value = psutil.Process(pid).create_time()
        except Exception:
            value = 0.0
        self[pid] = value
        return value


def _process_table() -> dict[int, tuple[str, int]]:
    """pid -> (name without .exe, ppid) for every visible process."""
    table: dict[int, tuple[str, int]] = {}
    if not _psutil_available():
        return table
    ppids = _ppid_map()
    for p in psutil.process_iter(["pid", "name"]):
        name = (p.info.get("name") or "").lower().removesuffix(".exe")
        table[p.info["pid"]] = (name, ppids.get(p.info["pid"], 0))
    return table


def owner_of(
    pid: int,
    table: dict[int, tuple[str, int]],
    create_times: dict[int, float] | None = None,
) -> tuple[str, bool]:
    """Walk up from `pid` to the nearest OWNER_NAMES ancestor.

    Returns (owner, detached). owner is "name[pid]" or "" when none is found.
    detached is True when the chain breaks at a parent that no longer exists —
    including a recycled PID (a "parent" created after its child), which Windows
    hands out freely. A detached tree is either deliberately backgrounded or a
    leftover whose launcher has gone.
    """
    entry = table.get(pid)
    if entry is None:
        return "", False
    ct = create_times if create_times is not None else _CreateTimes()
    child = pid
    cur = entry[1]
    seen: set[int] = {pid}
    while cur and cur not in seen:
        seen.add(cur)
        parent = table.get(cur)
        if parent is None:
            return "", True
        parent_ct, child_ct = ct[cur], ct[child]
        if parent_ct and child_ct and parent_ct > child_ct + 1:
            return "", True
        if parent[0] in OWNER_NAMES:
            return f"{parent[0]}[{cur}]", False
        child = cur
        cur = parent[1]
    return "", False


def describe_processes(procs: list[ProcInfo]) -> list[ProcInfo]:
    """Add mem_mb, cwd, project, kind, owner, detached, age_s and readable to each.

    When the cwd is unreadable (Windows: the process belongs to an elevated
    parent) the project is inferred from repo paths in the cmdline instead;
    readable=False means neither worked — run elevated to see it.
    """
    table = _process_table()
    create_times = _CreateTimes()
    now = time.time()
    out: list[ProcInfo] = []
    for info in procs:
        row: ProcInfo = {
            **info,
            "mem_mb": 0.0,
            "cwd": "",
            "project": "",
            "kind": "",
            "owner": "",
            "detached": False,
            "age_s": 0,
            "readable": True,
        }
        try:
            p = psutil.Process(info["pid"])
            row["mem_mb"] = round(_mem_mb(p), 1)
            row["age_s"] = int(now - create_times[info["pid"]]) if create_times[info["pid"]] else 0
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        cmdline = info.get("cmdline") or []
        try:
            row["cwd"] = p.cwd()
            row["project"] = project_of(row["cwd"])
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            row["project"] = project_from_cmdline(cmdline)
            row["readable"] = bool(row["project"])
        row["kind"] = process_kind(cmdline)
        row["owner"], row["detached"] = owner_of(info["pid"], table, create_times)
        out.append(row)
    return out


def summarize_by_project(rows: list[ProcInfo]) -> list[dict[str, Any]]:
    """Group described rows by project, biggest memory first."""
    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        key = r["project"] or ("<unreadable>" if not r["readable"] else "<unknown>")
        g = groups.setdefault(
            key,
            {
                "project": key,
                "count": 0,
                "mem_mb": 0.0,
                "kinds": {},
                "owners": set(),
                "detached": 0,
                "pids": [],
            },
        )
        g["count"] += 1
        g["mem_mb"] += r["mem_mb"]
        if r["kind"]:
            g["kinds"][r["kind"]] = g["kinds"].get(r["kind"], 0) + 1
        if r["owner"]:
            g["owners"].add(r["owner"])
        if r["detached"]:
            g["detached"] += 1
        g["pids"].append(r["pid"])
    out = []
    for g in groups.values():
        g["mem_mb"] = round(g["mem_mb"], 1)
        g["owners"] = sorted(g["owners"])
        g["kinds"] = dict(sorted(g["kinds"].items(), key=lambda kv: -kv[1]))
        out.append(g)
    return sorted(out, key=lambda g: -g["mem_mb"])


# ─── Idle Claude Code sessions ──────────────────────────────────────────────
# Each open chat tab in VS Code / VSCodium keeps a claude.exe alive (~0.5-0.9 GB)
# until the tab is closed; on 2026-10-03 56 of them held 35 GB, most 3-5 days
# untouched. Reaping one ends the process only — the conversation stays on disk
# and the tab can resume it. classify_claude_sessions() decides; it never kills.

#: Default idle threshold, in hours.
CLAUDE_IDLE_HOURS = 24.0

#: Child names that never mean work: the console host. Any other child (bash.exe,
#: cmd.exe, …) means a tool call is in flight, unless is_session_helper() knows it.
_IDLE_CHILDREN = frozenset({"conhost"})


def is_session_helper(cmdline: list[str]) -> bool:
    """True for a process Claude Code keeps alive as long as the session itself.

    navig's own MCP server (`navig mcp serve …`) and Claude's search server
    (claude.exe running as `rg --ant-search-server`). Counting them as a running tool
    made every session "active" once navig-recall was configured: on 2026-12-28, 43 of
    79 sessions had no other child, 15 of them untouched for over a day. Matched on the
    command line, never the name: `navig explore` or a real `rg` search is work.
    """
    if not cmdline:
        return False  # unreadable: assume it is work
    if "--ant-search-server" in cmdline[1:]:
        return True
    args = cmdline[1:]
    program = re.split(r"[\\/]", cmdline[0])[-1].lower().removesuffix(".exe")
    if re.fullmatch(r"python[\d.]*w?|py", program) and args[:2] == ["-m", "navig"]:
        program, args = "navig", args[2:]
    return program == "navig" and args[:2] == ["mcp", "serve"]


def _working_children(pids: set[int], ppids: dict[int, int]) -> dict[int, list[str]]:
    """session pid -> names of its children, minus the session's own helpers."""
    names = _process_table()
    out: dict[int, list[str]] = {}
    for pid, ppid in ppids.items():
        if ppid not in pids:
            continue
        name = names.get(pid, ("", 0))[0]
        if name not in _IDLE_CHILDREN:
            try:
                if is_session_helper(psutil.Process(pid).cmdline()):
                    continue
            except (psutil.Error, OSError):
                pass  # cannot tell what it runs: leave it counted as work
        out.setdefault(ppid, []).append(name)
    return out


_SESSION_ID_RE = re.compile(r"--(?:resume|session-id)[= ]([0-9a-fA-F]{8}-[0-9a-fA-F-]{27})")


def session_id_of(cmdline: list[str]) -> str:
    """The transcript id a Claude Code process was started with, or ""."""
    m = _SESSION_ID_RE.search(" ".join(cmdline))
    return m.group(1).lower() if m else ""


def claude_config_dirs() -> list[Path]:
    """Every Claude Code config dir with a projects/ folder: $CLAUDE_CONFIG_DIR,
    ~/.claude and any ~/.claude-* (parallel accounts/installs)."""
    home = Path.home()
    candidates = []
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        candidates.append(Path(env))
    candidates.append(home / ".claude")
    candidates.extend(sorted(p for p in home.glob(".claude-*") if p.is_dir()))
    out: list[Path] = []
    seen: set[str] = set()
    for d in candidates:
        key = str(d).lower()
        if key not in seen and (d / "projects").is_dir():
            seen.add(key)
            out.append(d)
    return out


def encode_project_dir(cwd: str) -> str:
    """Claude Code's projects/<name> for a cwd: every non-alphanumeric becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd).lower()


def transcript_index(
    config_dirs: list[Path],
) -> tuple[dict[str, float], dict[str, list[tuple[str, float]]]]:
    """(session id -> newest transcript mtime, project dir -> [(id, mtime)])."""
    by_sid: dict[str, float] = {}
    by_dir: dict[str, list[tuple[str, float]]] = {}
    for root in config_dirs:
        for f in (root / "projects").glob("*/*.jsonl"):
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            sid = f.stem.lower()
            by_sid[sid] = max(mtime, by_sid.get(sid, 0.0))
            by_dir.setdefault(f.parent.name.lower(), []).append((sid, mtime))
    return by_sid, by_dir


def session_registry(config_dirs: list[Path]) -> dict[int, dict[str, Any]]:
    """pid -> Claude Code's own record of that session (<config>/sessions/<pid>.json).

    It names the conversation the tab is on NOW, which the command line does not once
    the tab was cleared or never had an id, and whether it is waiting for an answer.
    """
    out: dict[int, dict[str, Any]] = {}
    for root in config_dirs:
        for f in (root / "sessions").glob("*.json"):
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            pid = rec.get("pid") if isinstance(rec, dict) else None
            if isinstance(pid, int) and _started(rec) >= _started(out.get(pid, {})):
                out[pid] = rec
    return out


def _started(rec: dict[str, Any]) -> float:
    """When a registry record's session started, in epoch seconds (0 = not recorded)."""
    ms = rec.get("startedAt")
    return ms / 1000 if isinstance(ms, (int, float)) else 0.0


def _ancestors(pid: int, ppids: dict[int, int]) -> set[int]:
    out: set[int] = set()
    cur = pid
    while cur and cur not in out:
        out.add(cur)
        cur = ppids.get(cur, 0)
    return out


def check_idle_hours(idle_hours: float) -> float:
    """``idle_hours`` when it is a usable threshold, else ValueError.

    A negative (or zero, or NaN) threshold makes every session with no running tool
    and a located transcript read as idle -- `navig kill claude-idle` would reap
    sessions written to a second ago.
    """
    if not math.isfinite(idle_hours) or idle_hours <= 0:
        raise ValueError(f"--idle-hours must be a positive number of hours, not {idle_hours:g}")
    return idle_hours


def classify_claude_sessions(
    rows: list[ProcInfo],
    idle_hours: float = CLAUDE_IDLE_HOURS,
    *,
    now: float | None = None,
    index: tuple[dict[str, float], dict[str, list[tuple[str, float]]]] | None = None,
    children: dict[int, list[str]] | None = None,
    self_chain: set[int] | None = None,
    registry: dict[int, dict[str, Any]] | None = None,
) -> list[ProcInfo]:
    """Add session_id, idle_h, verdict ('idle' | 'active' | 'young' | 'unknown') and
    reason to each described claude.exe row. Only 'idle' is ever safe to reap.
    Rows that are a session's helper (claude.exe as its search server) are dropped:
    judged alone they read as idle, and reaping one breaks a session in use.

    'young' = open for less than the threshold, so not judged. It used to be
    reported as 'active' with the reason "opened 19.8h ago": a claim of activity
    resting on age alone, which on 2026-10-10 labelled 79 of 84 sessions active.

    idle needs ALL of: no child but its console host and helpers (no tool running,
    see is_session_helper), not marked working or waiting for an answer in
    session_registry(), the process itself older than the threshold (a just-reopened
    tab is fresh), and
      * a --resume/--session-id transcript untouched for the threshold, or
      * without an id: no transcript in its project written within the threshold
        that no other live session owns (one would be this session's).
    Anything ambiguous is 'unknown'. The session running this code is 'self'.
    """
    now = now if now is not None else time.time()
    limit_s = check_idle_hours(idle_hours) * 3600
    by_sid, by_dir = index if index is not None else transcript_index(claude_config_dirs())
    if children is None or self_chain is None:
        ppids = _ppid_map() if _psutil_available() else {}
        if children is None:
            children = _working_children({r["pid"] for r in rows}, ppids)
        if self_chain is None:
            self_chain = _ancestors(os.getpid(), ppids)

    if registry is None:
        registry = session_registry(claude_config_dirs())

    rows = [r for r in rows if not is_session_helper(r.get("cmdline") or [])]
    status: dict[int, str] = {}
    for r in rows:
        r["session_id"] = session_id_of(r.get("cmdline") or [])
        rec = registry.get(r["pid"], {})
        # A record older than the process belongs to a previous owner of this pid.
        created = r.get("created_at")
        if rec and (not created or _started(rec) >= datetime.fromisoformat(created).timestamp() - 5):
            status[r["pid"]] = str(rec.get("status") or "")
            current = str(rec.get("sessionId") or "").lower()
            if current and (r["session_id"] or current in by_sid):
                r["session_id"] = current
    claimed = {r["session_id"] for r in rows if r["session_id"]}

    for r in rows:
        r["idle_h"] = None
        age_s = r.get("age_s") or 0
        busy = sorted({c for c in children.get(r["pid"], []) if c not in _IDLE_CHILDREN})
        if r["pid"] in self_chain:
            r["verdict"], r["reason"] = "self", "this command runs inside it"
            continue
        if busy:
            r["verdict"], r["reason"] = "active", f"tool running ({', '.join(busy)})"
            continue
        if status.get(r["pid"], "") not in ("", "idle"):
            r["verdict"], r["reason"] = "active", f"Claude reports it as {status[r['pid']]}"
            continue
        if age_s < limit_s:
            reason = f"opened {age_s / 3600:.1f}h ago (under {idle_hours:g}h)"
            mtime = by_sid.get(r["session_id"]) if r["session_id"] else None
            if mtime is not None:
                r["idle_h"] = round(min(now - mtime, age_s) / 3600, 1)
                reason += f"; transcript written {r['idle_h']:g}h ago"
            r["verdict"], r["reason"] = "young", reason
            continue
        sid = r["session_id"]
        if sid:
            mtime = by_sid.get(sid)
            if mtime is None:
                r["verdict"], r["reason"] = "unknown", "its transcript was not found"
                continue
            idle_s = min(now - mtime, age_s)
            r["idle_h"] = round(idle_s / 3600, 1)
            if idle_s >= limit_s:
                r["verdict"], r["reason"] = "idle", f"transcript untouched {idle_s / 3600:.0f}h"
            else:
                r["verdict"], r["reason"] = "active", f"transcript written {idle_s / 3600:.1f}h ago"
            continue
        if not r.get("cwd"):
            r["verdict"], r["reason"] = "unknown", "no session id and cwd unreadable (run elevated)"
            continue
        recent = [
            s for s, m in by_dir.get(encode_project_dir(r["cwd"]), [])
            if s not in claimed and now - m < limit_s
        ]
        if recent:
            r["verdict"], r["reason"] = "unknown", f"no session id; {len(recent)} recent transcript(s) in its project"
        else:
            r["idle_h"] = round(age_s / 3600, 1)
            r["verdict"], r["reason"] = "idle", f"no session id; nothing written in its project for {idle_hours:g}h"
    return rows


def find_idle_claude_sessions(idle_hours: float = CLAUDE_IDLE_HOURS) -> list[ProcInfo]:
    """Described + classified claude.exe processes whose verdict is 'idle'."""
    rows = describe_processes(find_processes_by_name(["claude"]))
    rows = [r for r in rows if (r.get("name") or "").lower().removesuffix(".exe") == "claude"]
    return [r for r in classify_claude_sessions(rows, idle_hours) if r["verdict"] == "idle"]


# ── roles + machine view (`navig procs --by role`, the header table) ────────────

#: What a process RUNS (``process_kind``) -> the job it does. Ordered: first match
#: wins. A kind matching nothing is reported as itself, so a new tool shows up by
#: name instead of vanishing into "other".
ROLE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("CI gate", ("ci-local", "ci-push", "push-gate", "heavy-slot", "ci-step-spawn", "ci-local-selection")),
    ("test runner", ("jest", "vitest", "pytest", "playwright", "mocha")),
    ("TypeScript", ("typescript", "tsc", "tsserver", "tsc-here", "tsx")),
    ("dev server", ("vite", "next", "wrangler", "workerd", "dev-run", "webpack", "esbuild", "edge-tls")),
    ("package manager", ("npm", "npx", "pnpm", "corepack", "yarn", "bun")),
    ("linter", ("eslint", "ruff", "prettier", "biome")),
    ("MCP server", ("mcp",)),
    ("agent", ("claude",)),
)


def role_of(kind: str) -> str:
    """The role a process kind plays; the kind itself when no rule matches."""
    k = (kind or "").lower()
    if not k:
        return "unknown"
    for role, needles in ROLE_RULES:
        if any(n == k or k.startswith(n + "-") or k.startswith(n + ".") or n in k.split("/") for n in needles):
            return role
    # One process per test FILE (node --test, a jest/vitest worker running `x.test`):
    # dozens of single-file rows otherwise bury the roles that matter. After the
    # rules, so the gate's own `ci-local-selection.test` stays a CI gate.
    if k.endswith((".test", ".spec")) or ".test." in k or ".spec." in k:
        return "test runner"
    return kind


def summarize_by_role(rows: list[ProcInfo]) -> list[dict[str, Any]]:
    """Group described rows by role (CI gate, TypeScript, …), biggest memory first."""
    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        role = role_of(r.get("kind") or "")
        g = groups.setdefault(
            role, {"role": role, "count": 0, "mem_mb": 0.0, "kinds": {}, "projects": set(), "detached": 0, "pids": []}
        )
        g["count"] += 1
        g["mem_mb"] += r["mem_mb"]
        if r.get("kind"):
            g["kinds"][r["kind"]] = g["kinds"].get(r["kind"], 0) + 1
        if r.get("project"):
            g["projects"].add(r["project"])
        if r.get("detached"):
            g["detached"] += 1
        g["pids"].append(r["pid"])
    out = []
    for g in groups.values():
        g["mem_mb"] = round(g["mem_mb"], 1)
        g["projects"] = sorted(g["projects"])
        g["kinds"] = dict(sorted(g["kinds"].items(), key=lambda kv: -kv[1]))
        out.append(g)
    return sorted(out, key=lambda g: -g["mem_mb"])


def machine_summary(top: int = 8, cpu_interval: float = 0.3) -> dict[str, Any]:
    """CPU, RAM, commit and the biggest process FAMILIES (by private memory).

    The family table is what a per-name view cannot show: 88 node processes
    looked like the problem on 2026-10-10, but they held 6.6 GB while 84 Claude
    Code sessions held 55 GB. Private memory (Windows commit, POSIX USS-ish RSS)
    is used rather than working set because it is what the page file must back.
    Never raises; a field it could not read is ``None``.
    """
    out: dict[str, Any] = {"cpu_percent": None, "ram_total_gb": None, "ram_free_gb": None,
                           "commit_used_gb": None, "commit_total_gb": None, "processes": 0, "families": []}
    if psutil is None:
        return out
    try:
        out["cpu_percent"] = psutil.cpu_percent(interval=cpu_interval)
        vm = psutil.virtual_memory()
        out["ram_total_gb"] = round(vm.total / 1024**3, 1)
        out["ram_free_gb"] = round(vm.available / 1024**3, 1)
        sw = psutil.swap_memory()  # on Windows: the page file, i.e. commit beyond RAM
        out["commit_total_gb"] = round((vm.total + sw.total) / 1024**3, 1)
        out["commit_used_gb"] = round((vm.total - vm.available + sw.used) / 1024**3, 1)
    except Exception as exc:  # noqa: BLE001
        logger.debug("machine_summary: memory read failed: %r", exc)
    fams: dict[str, list[float]] = {}
    for p in psutil.process_iter(["name"]):
        try:
            name = (p.info.get("name") or "?").lower().removesuffix(".exe")
            mi = p.memory_info()
            priv = getattr(mi, "private", None) or mi.rss
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue
        out["processes"] += 1
        f = fams.setdefault(name, [0, 0.0])
        f[0] += 1
        f[1] += priv
    ranked = sorted(fams.items(), key=lambda kv: -kv[1][1])[:top]
    out["families"] = [{"name": n, "count": int(c), "private_gb": round(b / 1024**3, 1)} for n, (c, b) in ranked]
    return out
