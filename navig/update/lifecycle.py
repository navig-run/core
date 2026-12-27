"""UpdateEngine — the core lifecycle for navig update.

Lifecycle per node:
  discover → compare → (skip if up-to-date) → backup_version →
  install → verify → commit  |  (on failure) → rollback → record
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

from navig.update.checker import VersionChecker
from navig.update.history import UpdateHistory
from navig.update.models import NodeResult, UpdatePlan, UpdateResult, VersionInfo
from navig.update.sources import _BaseSource
from navig.update.targets import UpdateTarget

# ProgressCallback(node_id, step, status, message)
ProgressCallback = Callable[[str, str, str, str], None]


def _run_rollback_command(
    cmd: list[str], timeout: int
) -> tuple[subprocess.CompletedProcess | None, str | None]:
    """Run a local rollback install, handling the Windows navig.exe lock.

    Windows refuses to delete a running ``Scripts\\navig.exe`` (os error 32), and a
    uv-installed launcher cannot even be renamed while it runs — the lock `navig upgrade`
    already works around. When the command runs through that launcher the install is
    deferred until this process exits and the log path is returned instead of a result;
    otherwise the running launcher is parked and restored when the install fails.
    """
    if sys.platform == "win32":
        from navig.commands.upgrade import (
            _defer_windows_upgrade,
            _LauncherLocked,
            _park_running_launcher,
            _restore_launcher,
        )

        try:
            parked = _park_running_launcher()
        except _LauncherLocked:
            log = _defer_windows_upgrade(cmd)
            if log is None:
                raise RuntimeError(
                    "Windows keeps the running navig.exe locked and the rollback could not "
                    "be scheduled; re-run the installer instead"
                ) from None
            return None, str(log)
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                encoding="utf-8",
                errors="replace",
            )
        except Exception:
            _restore_launcher(parked)
            raise
        _restore_launcher(parked)  # no-op when the install wrote a new launcher
        return r, None
    r = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )
    return r, None


class UpdateEngine:
    """Orchestrates update operations across one or more targets."""

    def __init__(
        self,
        targets: list[UpdateTarget],
        source: _BaseSource,
        remote_ops: Any = None,
        cache_dir: str | None = None,
        config: dict | None = None,
    ):
        self._targets = targets
        self._source = source
        self._config = config or {}
        self._cache_dir = cache_dir
        self._history = UpdateHistory(cache_dir=cache_dir)

        if remote_ops is None:
            try:
                from navig.config import ConfigManager
                from navig.remote import RemoteOperations

                remote_ops = RemoteOperations(ConfigManager())
            except Exception:
                remote_ops = None
        self._remote_ops = remote_ops

        # Shared latest-version cache so we only hit the source once
        self._version_cache: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Phase 1: plan
    # ------------------------------------------------------------------

    def plan(self, force: bool = False) -> UpdatePlan:
        """Check all targets and produce an UpdatePlan."""
        checker = VersionChecker(self._source, self._remote_ops, self._version_cache)
        version_infos: dict[str, VersionInfo] = {}
        to_update: list[UpdateTarget] = []
        up_to_date: list[UpdateTarget] = []
        unreachable: list[UpdateTarget] = []

        for t in self._targets:
            if t.is_local:
                vi = checker.check_local()
            else:
                vi = checker.check_ssh(t.node_id, t.server_config or {})
            version_infos[t.node_id] = vi

            if not vi.reachable:
                unreachable.append(t)
            elif force or vi.needs_update:
                to_update.append(t)
            else:
                up_to_date.append(t)

        return UpdatePlan(
            targets=self._targets,
            version_infos=version_infos,
            to_update=to_update,
            up_to_date=up_to_date,
            unreachable=unreachable,
        )

    # ------------------------------------------------------------------
    # Phase 2: run
    # ------------------------------------------------------------------

    def run(
        self,
        dry_run: bool = False,
        force: bool = False,
        skip_backup: bool = False,
        auto_rollback: bool = True,
        channel: str = "stable",
        on_progress: ProgressCallback | None = None,
        restart: bool = True,
    ) -> UpdateResult:
        """Execute updates. Returns an UpdateResult.

        ``restart`` (default True): after a verified LOCAL install, reload the running
        daemon so the new code goes live. Without it, an editable/pip install refreshes
        disk while the running bot keeps executing the code it loaded at boot.
        """
        t_global = time.monotonic()
        self._restart = restart
        p = self.plan(force=force)

        node_results: list[NodeResult] = []

        # Nodes that are unreachable
        for t in p.unreachable:
            vi = p.version_infos.get(t.node_id)
            source_failed = bool(vi and vi.error and vi.error.startswith(("source error", "Could not determine")))
            nr = NodeResult(
                node_id=t.node_id,
                ok=False,
                old_version=vi.current if vi else "unknown",
                skipped=True,
                skip_reason="source error" if source_failed else "unreachable",
                error=vi.error if vi else "unreachable",
            )
            node_results.append(nr)

        # Nodes already up-to-date
        for t in p.up_to_date:
            vi = p.version_infos.get(t.node_id)
            nr = NodeResult(
                node_id=t.node_id,
                ok=True,
                old_version=vi.current if vi else "unknown",
                new_version=vi.current if vi else None,
                skipped=True,
                skip_reason="already up-to-date",
            )
            node_results.append(nr)
            self._emit(on_progress, t.node_id, "check", "skip", "already up-to-date")

        # Nodes that need updating
        for t in p.to_update:
            if dry_run:
                vi = p.version_infos.get(t.node_id)
                nr = NodeResult(
                    node_id=t.node_id,
                    ok=True,
                    old_version=vi.current if vi else "unknown",
                    new_version=vi.latest if vi else None,
                    skipped=True,
                    skip_reason="dry-run",
                )
                node_results.append(nr)
                continue

            nr = self._run_one(
                t,
                p.version_infos.get(t.node_id),
                skip_backup=skip_backup,
                auto_rollback=auto_rollback,
                channel=channel,
                on_progress=on_progress,
            )
            node_results.append(nr)
            self._record_history(nr, channel)

        return UpdateResult(
            plan=p,
            node_results=node_results,
            dry_run=dry_run,
            total_elapsed_seconds=time.monotonic() - t_global,
        )

    # ------------------------------------------------------------------
    # Per-node lifecycle
    # ------------------------------------------------------------------

    def _run_one(self, *args, **kwargs) -> NodeResult:
        try:
            return self._run_one_inner(*args, **kwargs)
        finally:
            snap = getattr(self, "_snapshot_path", None)
            if snap:
                try:
                    os.unlink(snap)
                except OSError:
                    pass
                self._snapshot_path = None

    def _run_one_inner(
        self,
        target: UpdateTarget,
        vi: VersionInfo | None,
        skip_backup: bool,
        auto_rollback: bool,
        channel: str,
        on_progress: ProgressCallback | None,
    ) -> NodeResult:
        t0 = time.monotonic()
        old_version = vi.current if vi else "unknown"
        nr = NodeResult(node_id=target.node_id, old_version=old_version)

        def _step(step: str, fn: Callable) -> bool:
            self._emit(on_progress, target.node_id, step, "running", "")
            try:
                fn()
                nr.steps.append(f"{step}:ok")
                self._emit(on_progress, target.node_id, step, "ok", "")
                return True
            except Exception as exc:
                nr.steps.append(f"{step}:fail:{str(exc)[:80]}")
                nr.ok = False
                nr.error = str(exc)[:200]
                self._emit(on_progress, target.node_id, step, "fail", str(exc)[:80])
                return False

        # Release slots: a systemd-supervised runtime is updated by staging a whole new
        # venv, swapping it in and proving it healthy — or putting the old one back.
        if target.is_local:
            mgr = self._slot_manager()
            if mgr is not None:
                self._run_slots(mgr, vi, nr, channel=channel, on_progress=on_progress)
                nr.elapsed_seconds = time.monotonic() - t0
                return nr

        # In-place: snapshot what is installed so a rollback restores THIS state, not
        # "navig==<old> from PyPI" (which does not exist for a wheel built from main).
        snapshot: str | None = None
        if target.is_local and not skip_backup:
            snapshot = self._freeze_snapshot()
            self._snapshot_path = snapshot
            if snapshot:
                nr.steps.append("backup:ok")
        self._expected_version = vi.latest if vi else None
        self._install_type = vi.install_type if vi else "unknown"

        # Install
        if target.is_local:
            ok = _step("install", lambda: self._install_local(channel))
        else:
            ok = _step("install", lambda: self._install_ssh(target, channel))

        def _rollback() -> str | None:
            deferred: list[str] = []

            def _do() -> None:
                log = self._rollback_node(target, old_version, snapshot)
                if log:
                    deferred.append(log)

            _step("rollback", _do)
            return deferred[0] if deferred else None

        def _note_deferred_rollback(log: str | None) -> None:
            if log:
                nr.warnings.append(
                    "Windows kept the running launcher locked; the rollback finishes after "
                    f"this command exits (log: {log})"
                )

        if not ok:
            if auto_rollback and old_version not in ("unknown", ""):
                log = _rollback()
                nr.rolled_back = True
                _note_deferred_rollback(log)
            nr.elapsed_seconds = time.monotonic() - t0
            return nr

        # Verify
        ok = _step("verify", lambda: self._verify_version(target, nr))

        if not ok and auto_rollback and old_version not in ("unknown", ""):
            log = _rollback()
            nr.rolled_back = True
            _note_deferred_rollback(log)

        # Reload the LOCAL daemon so the freshly-installed code goes live. Best-effort:
        # a reload issue is surfaced but never fails an already-applied update (disk is
        # updated, verify passed). Remote nodes reload themselves — _install_ssh delegates
        # to `navig update run` on the remote, which walks this same path there.
        if ok and target.is_local and getattr(self, "_restart", True):
            self._reload_local_daemon(nr, on_progress)

        nr.elapsed_seconds = time.monotonic() - t0
        return nr

    def _reload_local_daemon(
        self, nr: NodeResult, on_progress: ProgressCallback | None
    ) -> None:
        """Restart the local daemon so the new code is live. Never raises: a reload
        problem must not fail an install whose bits are already on disk (``ok`` stays
        True, nothing is rolled back) — but it marks the node ``restart_pending`` (e.g. an
        elevated daemon that needs a manual --admin restart), so the update is not
        reported as live."""
        self._emit(on_progress, nr.node_id, "reload", "running", "")
        try:
            from navig.commands.update import _step_reload_daemon

            try:
                interactive = bool(sys.stdin) and sys.stdin.isatty()
            except Exception:  # noqa: BLE001
                interactive = False
            res = _step_reload_daemon(interactive)
        except Exception as exc:  # noqa: BLE001
            nr.steps.append(f"reload:fail:{str(exc)[:80]}")
            nr.restart_pending = True
            nr.restart_note = f"daemon reload failed: {str(exc)[:80]} — run:  navig service restart"
            self._emit(on_progress, nr.node_id, "reload", "fail", str(exc)[:80])
            return
        if res.ok:
            nr.steps.append("reload:ok")
            self._emit(on_progress, nr.node_id, "reload", "ok", res.note)
        else:
            nr.steps.append(f"reload:warn:{res.note[:80]}")
            nr.restart_pending = True
            nr.restart_note = res.note
            self._emit(on_progress, nr.node_id, "reload", "skip", res.note)

    # ------------------------------------------------------------------
    # Install helpers
    # ------------------------------------------------------------------

    def _install_local(self, channel: str) -> None:
        from pathlib import Path

        from navig.commands.update import _is_navig_git_checkout, _step_git, _step_pypi

        src_dir = Path(__file__).resolve().parent.parent.parent
        # `.git` lives at the monorepo ROOT, not inside `core/`, so `(src_dir/".git").exists()`
        # was False on an editable install and this took the pip path (never pulling).
        is_git = _is_navig_git_checkout(src_dir)

        if is_git:
            result = _step_git(src_dir, force=True)
        else:
            result = _step_pypi(force=False)

        if not result.ok:
            raise RuntimeError(result.note or "Install step failed")

    def _install_ssh(self, target: UpdateTarget, channel: str) -> None:
        if self._remote_ops is None:
            raise RuntimeError("No remote_ops available for SSH install")

        # Delegate to navig ON the remote node: it knows its own layout (slots with health
        # gate and rollback, or in-place). The old command merged stderr into stdout and then
        # looked for "error" in stderr (never true), and fell back to whatever `pip` was on
        # PATH, which is not the runtime venv's.
        from navig.update.checker import REMOTE_NAVIG

        run = " || ".join(
            f"{b} update run --force --json --channel {channel}" for b in REMOTE_NAVIG[:2]
        )
        # A slot apply stages a whole venv and waits out a health gate: minutes, not the
        # default few-second SSH budget.
        r = self._remote_ops.execute_command(
            run, server_config=target.server_config or {}, timeout=1800
        )
        rc = getattr(r, "returncode", 0)
        out = (getattr(r, "stdout", "") or "").strip()
        result = _last_json_object(out)
        if result is not None:
            self._remote_result = result
            if not result.get("success", False):
                nodes = result.get("nodes") or [{}]
                err = nodes[0].get("error") or "remote update reported failure"
                raise RuntimeError(f"remote update failed: {str(err)[:160]}")
            return
        if rc != 0:
            err = (getattr(r, "stderr", "") or out or f"exit {rc}").strip()
            raise RuntimeError(f"Remote install failed (rc={rc}): {err[-160:]}")
        raise RuntimeError("remote update printed no result (is navig on the node >= this version?)")

    # ------------------------------------------------------------------
    # Verify
    # ------------------------------------------------------------------

    def _verify_version(self, target: UpdateTarget, nr: NodeResult) -> None:
        if target.is_local:
            new_v = _fresh_version()
            expected = getattr(self, "_expected_version", None)
            if (
                expected
                and getattr(self, "_install_type", "") != "git"
                and new_v != expected
            ):
                nr.new_version = new_v
                raise RuntimeError(f"installed version is {new_v}, expected {expected}")
        else:
            if self._remote_ops is None:
                raise RuntimeError("No remote_ops for verify")
            import json as _json
            import re as _re

            from navig.update.checker import REMOTE_VERSION_CMD

            r = self._remote_ops.execute_command(
                REMOTE_VERSION_CMD,
                server_config=target.server_config or {},
            )
            output = (getattr(r, "stdout", "") or "").strip()
            try:
                data = _json.loads(output)
                new_v = data.get("version") or data.get("navig_version") or "?"
            except Exception:
                m = _re.search(r"\d+\.\d+\.\d+", output)
                new_v = m.group(0) if m else "?"
        nr.new_version = new_v

    # ------------------------------------------------------------------
    # Rollback
    # ------------------------------------------------------------------

    def _rollback_node(
        self, target: UpdateTarget, old_version: str, snapshot: str | None = None
    ) -> str | None:
        """Restore the previous release; returns the deferral log path on Windows.

        ``None`` means the rollback completed. A returned string means the running
        ``navig.exe`` could not be replaced in place and the install is scheduled to run
        right after this command exits.
        """
        from navig.commands.update import _find_uv

        uv = _find_uv()
        if target.is_local:
            commands: list[tuple[list[str], int]] = []
            if uv:
                if snapshot:
                    # Restore the exact pre-update set (core AND plugins), not just the pin.
                    commands.append((
                        [uv, "pip", "install", "--python", sys.executable, "-r", snapshot],
                        600,
                    ))
                commands.append((
                    [uv, "pip", "install", "--python", sys.executable, f"navig=={old_version}"],
                    120,
                ))
            else:
                commands.append((
                    [sys.executable, "-m", "pip", "install", f"navig=={old_version}", "-q"],
                    120,
                ))
            r = None
            for cmd, timeout in commands:
                r, deferred_log = _run_rollback_command(cmd, timeout)
                if deferred_log:
                    return deferred_log
                if r is not None and r.returncode == 0:
                    return None
            detail = ((r.stderr or r.stdout) if r is not None else "").strip()[-400:]
            raise RuntimeError(f"Rollback failed: {detail}")
        else:
            if self._remote_ops is None:
                raise RuntimeError("No remote_ops for rollback")
            remote = getattr(self, "_remote_result", None) or {}
            if any(n.get("rolled_back") for n in remote.get("nodes") or []):
                return None  # the remote slot pipeline already put its previous release back
            from navig.update.checker import REMOTE_NAVIG

            cmd = " || ".join(f"{b} update rollback {old_version} --yes" for b in REMOTE_NAVIG[:2])
            r = self._remote_ops.execute_command(cmd, server_config=target.server_config or {})
            if getattr(r, "returncode", 0) != 0:
                tail = (getattr(r, "stdout", "") or "")[-120:]
                raise RuntimeError(f"remote rollback failed: {tail}")
            return None

    # ------------------------------------------------------------------
    # Release slots
    # ------------------------------------------------------------------

    def _slot_manager(self):
        """A :class:`SlotManager` when this runtime should be updated by slots, else None.

        ``update.slots``: ``auto`` (default) uses slots on a uv-built runtime venv under a
        per-user systemd unit (the outpost brain); ``off`` never does. A git checkout is
        never slotted: it updates by pulling.
        """
        mode = str(self._config.get("slots", "auto")).strip().lower()
        if mode in ("off", "false", "0", "no") or sys.platform == "win32":
            return None
        from pathlib import Path

        from navig.commands.update import _is_navig_git_checkout
        from navig.update.slots import SlotManager, http_probe, runtime_dir_from_prefix

        if _is_navig_git_checkout(Path(__file__).resolve().parent.parent.parent):
            return None
        root = runtime_dir_from_prefix()
        venv = root / "venv"
        try:
            runs_here = venv.exists() and venv.resolve() == Path(sys.prefix).resolve()
        except OSError:
            runs_here = False
        if not runs_here:
            return None
        unit = str(self._config.get("unit") or "")
        if not unit:
            try:
                from navig.daemon.service_manager import supervising_systemd_unit

                sup = supervising_systemd_unit()
            except Exception:  # noqa: BLE001
                sup = None
            if not sup or not sup[1]:
                return None
            unit = sup[0]
        unit = unit.removesuffix(".service")
        hooks = self._config.get("hooks") or {}
        port = self._config.get("health_port") or 8789
        return SlotManager(
            root,
            unit=unit,
            probe=http_probe(f"http://127.0.0.1:{port}/health"),
            keep=int(self._config.get("keep_releases", 2) or 2),
            health_timeout_s=float(self._config.get("health_timeout_s", 90) or 90),
            hooks={k: list(v or []) for k, v in hooks.items()} if isinstance(hooks, dict) else {},
            rearm_units=list(self._config.get("rearm_units") or []),
        )

    def _run_slots(
        self,
        mgr,
        vi: VersionInfo | None,
        nr: NodeResult,
        *,
        channel: str,
        on_progress: ProgressCallback | None,
    ) -> None:
        from navig.update.release_set import build_spec
        from navig.update.slots import SlotError

        try:
            live = mgr.installed_dists()
            from navig.update.sources import source_manifest

            manifest = source_manifest(self._source)
            latest = (vi.latest if vi else None) or (manifest.core_version if manifest else None)
            if not latest:
                raise SlotError("plan", "no target version (the update source did not answer)")
            spec, expect = build_spec(
                live,
                channel=channel,
                core_version=latest,
                manifest=manifest,
                drop=list(self._config.get("drop") or []),
                upgrade_deps=bool(self._config.get("_upgrade_deps")),
            )
        except Exception as exc:  # noqa: BLE001 — a planning failure changes nothing
            nr.ok = False
            nr.error = str(exc)[:300]
            nr.steps.append(f"plan:fail:{str(exc)[:80]}")
            self._emit(on_progress, nr.node_id, "plan", "fail", str(exc)[:80])
            return

        def _on_step(step: str, status: str, msg: str) -> None:
            self._emit(on_progress, nr.node_id, step, status, msg)

        res = mgr.apply(
            spec,
            expect_dists=expect,
            allow_dropping_patches=bool(self._config.get("allow_dropping_patches")),
            restart=getattr(self, "_restart", True),
            on_step=_on_step,
        )
        nr.steps.extend(res.steps)
        nr.ok = res.ok
        nr.rolled_back = res.rolled_back
        nr.error = res.error
        nr.release_id = spec.release_id
        nr.previous_release = res.previous_id
        nr.warnings = list(res.warnings)
        if res.ok:
            nr.new_version = spec.version
            if not getattr(self, "_restart", True):
                nr.restart_pending = True
                nr.restart_note = f"--no-restart: run  systemctl --user restart {mgr.unit}"
            elif res.stale_units:
                nr.restart_note = (
                    "these units still run the previous release until restarted: "
                    + ", ".join(res.stale_units)
                )

    def _freeze_snapshot(self) -> str | None:
        """``uv pip freeze`` of this interpreter to a file — the in-place rollback target."""
        import tempfile

        from navig.commands.update import _find_uv

        uv = _find_uv()
        if not uv:
            return None
        try:
            r = subprocess.run(
                [uv, "pip", "freeze", "--python", sys.executable],
                capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace",
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode != 0 or not r.stdout.strip():
            return None
        fd, path = tempfile.mkstemp(prefix="navig-pre-update-", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(r.stdout)
        return path


    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------

    def _record_history(self, nr: NodeResult, channel: str) -> None:
        import datetime

        record = {
            "node_id": nr.node_id,
            "old_version": nr.old_version,
            "new_version": nr.new_version,
            "channel": channel,
            "ok": nr.ok,
            "elapsed_seconds": round(nr.elapsed_seconds, 2),
            "rolled_back": nr.rolled_back,
            "timestamp": datetime.datetime.now().isoformat() + "Z",  # utcnow() deprecated in Py3.12+
            "error": nr.error,
        }
        try:
            self._history.append(record)
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

    # ------------------------------------------------------------------
    # Utility
    # ------------------------------------------------------------------

    @staticmethod
    def _emit(
        cb: ProgressCallback | None,
        node_id: str,
        step: str,
        status: str,
        message: str,
    ) -> None:
        if cb:
            try:
                cb(node_id, step, status, message)
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical


def _fresh_version() -> str:
    """The version a NEW interpreter imports, not this process's already-loaded module."""
    try:
        r = subprocess.run(
            [sys.executable, "-c", "import navig; print(navig.__version__)"],
            capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace",
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().splitlines()[-1]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "?"


def _last_json_object(text: str) -> dict | None:
    """The last top-level JSON object in mixed output (progress lines, then ``--json``)."""
    candidates = []
    if text.startswith("{"):
        candidates.append(text)
    idx = text.rfind("\n{")
    if idx != -1:
        candidates.insert(0, text[idx + 1:])
    for c in candidates:
        try:
            data = json.loads(c)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None
