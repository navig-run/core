"""Release slots — stage a whole runtime beside the live one, swap atomically, prove it, or put it back.

The in-place update (``uv pip install --upgrade navig`` into the running venv) has three
failure modes that bit the outpost brain repeatedly:

* a half-applied install leaves a venv that is neither the old release nor the new one;
* "verify" read the version back in-process and passed whatever it found;
* rollback reinstalled ``navig==<old>`` from PyPI — impossible when the old code was a wheel
  built from ``main`` (``3.34.0-13a770ac7``), and broken on the uv-built runtime with no pip.

A slot install removes all three. Every release is a complete venv under
``<runtime>/releases/<id>/``; ``<runtime>/venv`` is a symlink to the live one, so the systemd
unit (``…/runtime/venv/bin/python -m navig.daemon.entry``) and ``~/.local/bin/navig`` never
change. The pipeline::

    lock → disk check → stage (fresh venv, whole release set, one resolve)
         → post_stage hooks → smoke (version · daemon import · plugin set · navig floors)
         → swap symlink (previous ← old) → post_swap hooks → restart unit
         → health gate (active · no crash-loop · /health ok+canonical · reports the new release)
         → prune      |  any failure before the swap: discard the stage, nothing changed
                      |  failure after the swap: swap back, restart, re-gate, record an incident

Nothing here imports the rest of navig at module level: the slot manager must keep working
when the code it is replacing is the broken part. Every side effect goes through an injected
``runner`` / ``probe`` / ``sleep`` so the whole pipeline is unit-testable on any OS.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Written into every slot: what this release IS (the health gate and ``update status`` read it).
RELEASE_FILE = "navig-release.json"
#: The exact resolved set of a slot, beside :data:`RELEASE_FILE`.
LOCK_LIST = "navig-release.lock.txt"
#: Directory names under the runtime root.
RELEASES_DIR = "releases"
VENV_LINK = "venv"
PREVIOUS_LINK = "previous"
LOCK_FILE = "update.lock"

DEFAULT_UNIT = "navig-agent"
DEFAULT_HEALTH_URL = "http://127.0.0.1:8789/health"

Runner = Callable[..., subprocess.CompletedProcess]
Probe = Callable[[], dict | None]


class SlotError(RuntimeError):
    """A slot step failed. ``stage`` names where, so the report says what to look at."""

    def __init__(self, stage: str, message: str):
        super().__init__(f"{stage}: {message}")
        self.stage = stage
        self.message = message


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


@dataclass
class ReleaseSpec:
    """What to build: the release identity plus the install arguments that produce it.

    ``packages`` are passed to ``uv pip install`` as-is — wheel file paths (wheelhouse),
    ``name==version`` pins or bare names (PyPI) — so the WHOLE set resolves together and a
    plugin floor that the new core breaks fails the stage, not the live daemon.
    ``editables`` are local source dirs that were installed ``-e`` and are carried over the
    same way.
    """

    release_id: str
    version: str
    channel: str = "stable"
    commit: str | None = None
    packages: list[str] = field(default_factory=list)
    editables: list[str] = field(default_factory=list)
    #: Extra ``uv pip install`` flags, e.g. ``["--find-links", dir]``.
    install_args: list[str] = field(default_factory=list)
    #: Dists dropped on purpose (operator passed ``--drop``); recorded, never silent.
    dropped: list[str] = field(default_factory=list)
    #: Live third-party versions (``name -> version``) the resolve must keep unless a
    #: requirement forces a move. Empty = take the newest of everything.
    prefer: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "version": self.version,
            "channel": self.channel,
            "commit": self.commit,
            "packages": list(self.packages),
            "editables": list(self.editables),
            "dropped": list(self.dropped),
        }


@dataclass
class ApplyResult:
    ok: bool = False
    release_id: str | None = None
    previous_id: str | None = None
    rolled_back: bool = False
    steps: list[str] = field(default_factory=list)
    error: str | None = None
    #: Units that run from the runtime venv but were not restarted — still on the old code.
    stale_units: list[str] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "release_id": self.release_id,
            "previous_id": self.previous_id,
            "rolled_back": self.rolled_back,
            "steps": list(self.steps),
            "error": self.error,
            "stale_units": list(self.stale_units),
            "pruned": list(self.pruned),
            "warnings": list(self.warnings),
        }


# ---------------------------------------------------------------------------
# Helpers (pure, testable)
# ---------------------------------------------------------------------------


def normalize_dist(name: str) -> str:
    """PEP 503 normalisation: ``navig_media_core`` == ``navig-media-core``."""
    return re.sub(r"[-_.]+", "-", name).lower()


def make_release_id(version: str, commit: str | None = None, *, now: _dt.datetime | None = None) -> str:
    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).strftime("%Y%m%d%H%M%S")
    tag = (commit or "pypi")[:9]
    safe_version = re.sub(r"[^0-9A-Za-z.+-]", "-", version)
    return f"{safe_version}-{tag}-{stamp}"


def runtime_dir_from_prefix(prefix: str | os.PathLike[str] | None = None) -> Path:
    """The runtime root that owns *prefix* (default ``sys.prefix``).

    ``NAVIG_RUNTIME_DIR`` wins (tests, the disposable e2e runtime). Otherwise the prefix is
    either ``<runtime>/venv`` (unresolved, how the unit starts it) or
    ``<runtime>/releases/<id>`` (resolved).
    """
    env = os.environ.get("NAVIG_RUNTIME_DIR")
    if env:
        return Path(env).expanduser()
    p = Path(prefix or sys.prefix)
    if p.parent.name == RELEASES_DIR:
        return p.parent.parent
    return p.parent


def venv_python(venv: Path) -> Path:
    if sys.platform == "win32":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def venv_bin(venv: Path, name: str) -> Path:
    if sys.platform == "win32":
        return venv / "Scripts" / f"{name}.exe"
    return venv / "bin" / name


def base_interpreter(venv: Path) -> str | None:
    """The interpreter a venv was built on (``pyvenv.cfg`` ``home``), so a new slot matches it."""
    cfg = venv / "pyvenv.cfg"
    try:
        text = cfg.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "home" and value.strip():
            home = Path(value.strip())
            for name in ("python3", "python", "python.exe"):
                if (home / name).exists():
                    return str(home / name)
            return str(home / ("python.exe" if sys.platform == "win32" else "python3"))
    return None


def _guarded(runner: Runner) -> Runner:
    """Every subprocess failure becomes a :class:`SlotError`.

    The rollback boundary catches ``SlotError``. A ``TimeoutExpired`` from a hung restart
    or health probe (or an ``OSError`` from a missing binary) used to escape it and leave
    ``venv`` on the unverified slot — the one outcome the slot pipeline exists to prevent.
    """

    def run(cmd, *args, **kwargs):
        try:
            return runner(cmd, *args, **kwargs)
        except subprocess.TimeoutExpired as exc:
            raise SlotError("exec", f"`{' '.join(map(str, cmd))[:120]}` timed out after {exc.timeout}s") from exc
        except OSError as exc:
            raise SlotError("exec", f"`{' '.join(map(str, cmd))[:120]}` could not run: {exc}") from exc

    return run


def _default_runner(cmd: Sequence[str], timeout: float = 600.0, env: dict | None = None,
                    cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd), capture_output=True, text=True, timeout=timeout,
        env=env, cwd=cwd, encoding="utf-8", errors="replace",
    )


def http_probe(url: str = DEFAULT_HEALTH_URL, timeout: float = 3.0) -> Probe:
    """A ``/health`` probe: the parsed JSON body, or ``None`` when it does not answer."""

    def probe() -> dict | None:
        import urllib.request

        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 — loopback only
                body = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        except Exception:  # noqa: BLE001 — "not answering" is the signal
            return None
        # json_ok wraps payloads as {"ok": true, "data": {...}} on some builds.
        if isinstance(body, dict) and isinstance(body.get("data"), dict):
            merged = dict(body["data"])
            merged.setdefault("ok", body.get("ok", True))
            return merged
        return body if isinstance(body, dict) else None

    return probe


def health_matches(body: dict | None, spec: ReleaseSpec) -> tuple[bool, str]:
    """Does a ``/health`` body prove *spec* is the code answering?

    A build that reports ``release`` must report OURS; one that only reports ``version``
    must match it; a build that reports neither (pre-slot code, e.g. rolling back to a
    legacy release) can only be proven alive, which is all it can be asked for.
    """
    if not body:
        return False, "/health not answering"
    status_ok = body.get("ok") is True or body.get("status") == "ok"
    if not status_ok:
        return False, f"/health status {body.get('status')!r}"
    if body.get("canonical") is False:
        return False, "/health answered by a non-canonical gateway"
    release = body.get("release")
    if release:
        if release != spec.release_id:
            return False, f"/health reports release {release}, expected {spec.release_id}"
        return True, f"release {release}"
    version = body.get("version")
    if version:
        if str(version) != str(spec.version):
            return False, f"/health reports version {version}, expected {spec.version}"
        return True, f"version {version}"
    return True, "alive (this build reports no version)"


# ---------------------------------------------------------------------------
# Slot manager
# ---------------------------------------------------------------------------


class SlotManager:
    """Owns ``<runtime>/{releases,venv,previous,update.lock}`` and runs the apply pipeline."""

    def __init__(
        self,
        runtime_dir: str | os.PathLike[str] | None = None,
        *,
        unit: str = DEFAULT_UNIT,
        uv: str | None = None,
        runner: Runner | None = None,
        probe: Probe | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        keep: int = 2,
        health_timeout_s: float = 90.0,
        settle_s: float = 10.0,
        poll_s: float = 2.0,
        hooks: dict[str, list[str]] | None = None,
        rearm_units: Sequence[str] = (),
        min_free_factor: float = 1.5,
    ):
        self.root = Path(runtime_dir) if runtime_dir else runtime_dir_from_prefix()
        self.unit = unit
        self._uv = uv
        self._run = _guarded(runner or _default_runner)
        self._probe = probe or http_probe()
        self._sleep = sleep
        self._clock = clock
        self.keep = max(2, int(keep))
        self.health_timeout_s = float(health_timeout_s)
        self.settle_s = float(settle_s)
        self.poll_s = float(poll_s)
        self.hooks = {k: list(v or []) for k, v in (hooks or {}).items()}
        self.rearm_units = list(rearm_units)
        self.min_free_factor = float(min_free_factor)

    # -- paths ---------------------------------------------------------------

    @property
    def releases(self) -> Path:
        return self.root / RELEASES_DIR

    @property
    def venv(self) -> Path:
        return self.root / VENV_LINK

    @property
    def previous(self) -> Path:
        return self.root / PREVIOUS_LINK

    @property
    def lock_path(self) -> Path:
        return self.root / LOCK_FILE

    def uv(self) -> str:
        if self._uv:
            return self._uv
        exe = "uv.exe" if sys.platform == "win32" else "uv"
        bundled = self.root / exe
        if bundled.exists():
            return str(bundled)
        found = shutil.which("uv")
        if found:
            return found
        raise SlotError("stage", f"uv not found (looked in {bundled} and PATH)")

    # -- state ---------------------------------------------------------------

    def layout(self) -> str:
        """``slots`` (venv is our symlink) · ``legacy`` (a real venv dir) · ``missing``."""
        if self.venv.is_symlink():
            return "slots"
        if self.venv.is_dir():
            return "legacy"
        return "missing"

    @staticmethod
    def read_release(venv: Path) -> dict[str, Any] | None:
        try:
            return json.loads((venv / RELEASE_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def current_release(self) -> dict[str, Any] | None:
        return self.read_release(self.venv) if self.venv.exists() else None

    def previous_release(self) -> dict[str, Any] | None:
        return self.read_release(self.previous) if self.previous.exists() else None

    def list_releases(self) -> list[Path]:
        if not self.releases.is_dir():
            return []
        return sorted((p for p in self.releases.iterdir() if p.is_dir() and not p.is_symlink()),
                      key=lambda p: p.stat().st_mtime)

    def installed_dists(self, venv: Path | None = None) -> list[dict[str, Any]]:
        """Every dist in *venv*: name, version, and how it was installed (``direct_url.json``)."""
        py = venv_python(venv or self.venv)
        code = (
            "import json,importlib.metadata as m\n"
            "out=[]\n"
            "for d in m.distributions():\n"
            "  n=d.metadata.get('Name')\n"
            "  if not n: continue\n"
            "  du=d.read_text('direct_url.json')\n"
            "  out.append({'name':n,'version':d.version,'direct_url':json.loads(du) if du else None,"
            "'requires':d.requires or []})\n"
            "print(json.dumps(out))\n"
        )
        r = self._run([str(py), "-I", "-c", code], timeout=60)
        if r.returncode != 0:
            raise SlotError("inventory", (r.stderr or r.stdout or "could not list dists").strip()[:200])
        try:
            return json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise SlotError("inventory", f"unparseable dist list: {exc}") from exc

    # -- patched-in-place guard ---------------------------------------------

    def patched_files(self, venv: Path | None = None, package: str = "navig") -> list[str]:
        """Files of *package* in *venv* whose content no longer matches the wheel's RECORD.

        A slot install builds a FRESH venv, so anything patched into site-packages by hand
        (outpost's card seams) does not come along. That must be loud, not a surprise.
        """
        venv = venv or self.venv
        site = _site_packages(venv)
        if site is None:
            return []
        records = sorted(site.glob(f"{package}-*.dist-info/RECORD"))
        if not records:
            return []
        changed: list[str] = []
        try:
            lines = records[-1].read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        for line in lines:
            parts = line.rsplit(",", 2)
            if len(parts) != 3 or not parts[1].startswith("sha256="):
                continue
            rel, digest = parts[0], parts[1][len("sha256="):]
            if not rel.endswith(".py") or ".dist-info/" in rel:
                continue
            path = site / rel
            try:
                data = path.read_bytes()
            except OSError:
                continue
            import base64

            actual = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            if actual != digest:
                changed.append(rel)
        return changed

    # -- pipeline steps ------------------------------------------------------

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """One apply at a time per runtime. Non-blocking: a second apply fails fast."""
        self.root.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+", encoding="utf-8")  # noqa: SIM115 — held for the block
        try:
            try:
                # sys.platform, not os.name: mypy narrows only on sys.platform, and the
                # module-attr gate (run on Windows) otherwise sees fcntl's empty stub.
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise SlotError("lock", f"another update is running ({self.lock_path})") from exc
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps({"pid": os.getpid(), "started": _dt.datetime.now(_dt.timezone.utc).isoformat()}))
            fh.flush()
            yield
        finally:
            fh.close()

    def check_disk(self) -> None:
        need = _dir_size(self.venv.resolve()) * self.min_free_factor if self.venv.exists() else 0
        self.releases.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.releases).free
        if need and free < need:
            raise SlotError(
                "disk",
                f"{free // 2**20} MiB free under {self.releases}, a new slot needs ~{int(need) // 2**20} MiB "
                "— prune old releases (navig update prune) or free space",
            )

    def stage(self, spec: ReleaseSpec, interpreter: str | None = None) -> Path:
        """Build *spec* into a fresh slot. Returns the slot path; raises with the uv error."""
        target = self.releases / spec.release_id
        if target.exists():
            raise SlotError("stage", f"slot {target} already exists")
        uv = self.uv()
        interp = interpreter or (base_interpreter(self.venv.resolve()) if self.venv.exists() else None) or sys.executable
        # The slot is built at its FINAL path: console-script shebangs embed it, so building
        # under a temp name and renaming would leave every script pointing at a dead path.
        try:
            r = self._run([uv, "venv", str(target), "--python", interp, "--quiet"], timeout=300)
            if r.returncode != 0:
                raise SlotError("stage", f"uv venv failed: {_tail(r)}")
        except SlotError:
            shutil.rmtree(target, ignore_errors=True)
            raise
        # Resolve, then install the lock. A fresh venv has no installed versions for uv to
        # keep, so a bare install moved every third-party package to its newest release
        # (52 on outpost 2026-12-23, majors included) inside a small navig update, and no
        # /health probe can vouch for that. `uv pip compile` treats the pins already in its
        # output file as preferences: they stay unless a requirement forces a move.
        python = str(venv_python(target))
        wanted, lock = target / "navig-release.in.txt", target / LOCK_LIST
        wanted.write_text(
            "\n".join([*spec.packages, *(f"-e {e}" for e in spec.editables)]) + "\n", encoding="utf-8"
        )
        lock.write_text("".join(f"{n}=={v}\n" for n, v in sorted(spec.prefer.items())), encoding="utf-8")
        try:
            r = self._run(
                [uv, "pip", "compile", "--quiet", "--no-header", "--no-annotate", "--python", python,
                 *spec.install_args, str(wanted), "--output-file", str(lock)],
                timeout=600,
            )
            if r.returncode != 0:
                raise SlotError("stage", f"resolve failed: {_tail(r)}")
            r = self._run(
                [uv, "pip", "install", "--python", python, *spec.install_args, "-r", str(lock)], timeout=900
            )
            if r.returncode != 0:
                raise SlotError("stage", f"install failed: {_tail(r)}")
        except SlotError:
            shutil.rmtree(target, ignore_errors=True)
            raise
        release = spec.to_dict() | {
            "built_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            "interpreter": interp,
        }
        (target / RELEASE_FILE).write_text(json.dumps(release, indent=2), encoding="utf-8")
        return target

    def smoke(self, slot: Path, spec: ReleaseSpec, expect_dists: Sequence[str] = ()) -> list[str]:
        """Prove the staged slot works BEFORE it can go live. Returns warnings; raises on failure."""
        warnings: list[str] = []
        navig = venv_bin(slot, "navig")
        r = self._run([str(navig), "--version"], timeout=60)
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode != 0:
            raise SlotError("smoke", f"`navig --version` failed: {_tail(r)}")
        if spec.version not in out:
            raise SlotError("smoke", f"staged navig reports {out.strip()[:80]!r}, expected {spec.version}")
        r = self._run([str(venv_python(slot)), "-c", "import navig.daemon.entry"], timeout=120)
        if r.returncode != 0:
            raise SlotError("smoke", f"daemon entry does not import: {_tail(r)}")
        dists = self.installed_dists(slot)
        have = {normalize_dist(d["name"]): d for d in dists}
        missing = sorted(n for n in (normalize_dist(x) for x in expect_dists) if n not in have)
        if missing:
            raise SlotError("smoke", f"staged release lost installed dists: {', '.join(missing)}")
        floor_errors = check_navig_floors(dists)
        if floor_errors:
            raise SlotError("smoke", "; ".join(floor_errors))
        moved = [
            f"{n} {v} → {have[normalize_dist(n)]['version']}"
            for n, v in sorted(spec.prefer.items())
            if normalize_dist(n) in have and have[normalize_dist(n)]["version"] != v
        ]
        if moved:
            warnings.append(f"{len(moved)} third-party package(s) moved: {', '.join(moved)}")
        return warnings

    def adopt_legacy(self) -> str | None:
        """Turn a real-dir ``venv`` into the first slot (rename + link). Returns its id."""
        if self.layout() != "legacy":
            return None
        version = "unknown"
        try:
            for d in self.installed_dists(self.venv):
                if normalize_dist(d["name"]) == "navig":
                    version = d["version"]
                    break
        except SlotError:
            pass
        rid = f"legacy-{version}-{_dt.datetime.now(_dt.timezone.utc).strftime('%Y%m%d%H%M%S')}"
        self.releases.mkdir(parents=True, exist_ok=True)
        dest = self.releases / rid
        # rename(2) keeps every open file of the running daemon valid; the link follows at once.
        os.replace(self.venv, dest)
        try:
            _atomic_symlink(dest, self.venv)
        except OSError:
            os.replace(dest, self.venv)  # put it back exactly as it was
            raise
        if not (dest / RELEASE_FILE).exists():
            (dest / RELEASE_FILE).write_text(
                json.dumps({"release_id": rid, "version": version, "channel": "legacy", "adopted": True}, indent=2),
                encoding="utf-8",
            )
        return rid

    def swap(self, slot: Path) -> Path | None:
        """Point ``venv`` at *slot* and ``previous`` at what it pointed to. Returns the old target."""
        old = self.venv.resolve() if self.venv.is_symlink() else None
        _atomic_symlink(slot, self.venv)
        if old is not None and old != slot.resolve():
            _atomic_symlink(old, self.previous)
        return old

    def systemctl(self, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
        return self._run(["systemctl", "--user", *args], timeout=timeout)

    def _show(self, prop: str) -> str:
        r = self.systemctl("show", self.unit, "-p", prop, "--value", timeout=15)
        return (r.stdout or "").strip()

    def restart(self) -> None:
        r = self.systemctl("restart", self.unit)
        if r.returncode != 0:
            raise SlotError("restart", f"systemctl restart {self.unit}: {_tail(r)}")
        for u in self.rearm_units:
            self.systemctl("restart", u, timeout=30)  # a .path unit re-resolves the new slot

    def health_gate(self, spec: ReleaseSpec) -> tuple[bool, str]:
        """Healthy for ``settle_s`` straight, with no restart in between, inside the timeout."""
        deadline = self._clock() + self.health_timeout_s
        baseline = self._show("NRestarts")
        stable_since: float | None = None
        detail = "not checked"
        while self._clock() < deadline:
            active = self._show("ActiveState")
            nrestarts = self._show("NRestarts")
            if nrestarts != baseline:
                baseline = nrestarts
                stable_since = None
                detail = f"{self.unit} restarted by systemd (NRestarts={nrestarts}) — crash loop"
            elif active != "active":
                stable_since = None
                detail = f"{self.unit} is {active or 'unknown'}"
            else:
                ok, detail = health_matches(self._probe(), spec)
                if ok:
                    if stable_since is None:
                        stable_since = self._clock()
                    if self._clock() - stable_since >= self.settle_s:
                        return True, detail
                else:
                    stable_since = None
            self._sleep(self.poll_s)
        return False, detail

    def run_hooks(self, phase: str, slot: Path) -> None:
        env = {**os.environ, "NAVIG_STAGE_VENV": str(slot), "NAVIG_RUNTIME_DIR": str(self.root)}
        site = _site_packages(slot)
        if site is not None:
            env["NAVIG_STAGE_SITE_PACKAGES"] = str(site)
        for cmd in self.hooks.get(phase, []):
            r = self._run(["/bin/sh", "-c", cmd] if sys.platform != "win32" else ["cmd", "/c", cmd], timeout=300, env=env)
            if r.returncode != 0:
                raise SlotError(f"hook:{phase}", f"`{cmd}` exited {r.returncode}: {_tail(r)}")

    def prune(self) -> list[str]:
        """Keep the newest ``keep`` slots; never the live one, never ``previous``."""
        live = self.venv.resolve() if self.venv.exists() else None
        prev = self.previous.resolve() if self.previous.exists() else None
        slots = self.list_releases()
        protected = {p for p in (live, prev) if p is not None}
        removable = [s for s in slots if s.resolve() not in protected]
        excess = len(slots) - self.keep
        removed: list[str] = []
        for s in removable[: max(0, excess)]:
            shutil.rmtree(s, ignore_errors=True)
            removed.append(s.name)
        return removed

    def stale_units(self) -> list[str]:
        """Other user units that execute from this runtime — they keep the old code until restarted."""
        r = self.systemctl("list-units", "--type=service", "--state=active", "--no-legend", "--plain", timeout=15)
        names = [line.split()[0] for line in (r.stdout or "").splitlines() if line.strip()]
        markers = (str(self.venv), str(Path.home() / ".local" / "bin" / "navig"))
        rearmed = {u.removesuffix(".service") for u in self.rearm_units}
        stale = []
        for n in names:
            base = n.removesuffix(".service")
            # Not the unit we just restarted, and not the transient unit running this
            # very update (navig-update-<stamp>), which is about to exit anyway.
            # rearm_units were restarted right after it.
            if base == self.unit or base.startswith("navig-update-") or base in rearmed:
                continue
            exec_start = self.systemctl("show", n, "-p", "ExecStart", "--value", timeout=10).stdout or ""
            if any(m in exec_start for m in markers):
                stale.append(n.removesuffix(".service"))
        return stale

    # -- the pipeline --------------------------------------------------------

    def apply(
        self,
        spec: ReleaseSpec,
        *,
        expect_dists: Sequence[str] = (),
        allow_dropping_patches: bool = False,
        restart: bool = True,
        on_step: Callable[[str, str, str], None] | None = None,
    ) -> ApplyResult:
        res = ApplyResult(release_id=spec.release_id)

        def step(name: str, status: str, msg: str = "") -> None:
            res.steps.append(f"{name}:{status}" + (f":{msg[:80]}" if msg else ""))
            if on_step:
                try:
                    on_step(name, status, msg)
                except Exception:  # noqa: BLE001 — progress output must not break an apply
                    pass

        try:
            with self.locked():
                step("lock", "ok")
                self.check_disk()
                step("disk", "ok")

                patched = self.patched_files() if self.venv.exists() else []
                if patched and not self.hooks.get("post_stage") and not self.hooks.get("post_swap"):
                    msg = (
                        f"{len(patched)} file(s) in the live release were patched in place and would be "
                        f"dropped by a fresh slot (e.g. {', '.join(patched[:3])}). Configure "
                        "update.hooks.post_stage / post_swap to re-apply them, or pass --allow-dropping-patches"
                    )
                    if not allow_dropping_patches:
                        raise SlotError("patches", msg)
                    res.warnings.append(msg)

                step("stage", "running", spec.release_id)
                slot = self.stage(spec)
                step("stage", "ok")
                try:
                    self.run_hooks("post_stage", slot)
                    res.warnings += self.smoke(slot, spec, expect_dists)
                    step("smoke", "ok")
                except SlotError:
                    shutil.rmtree(slot, ignore_errors=True)
                    raise

                adopted = self.adopt_legacy()
                if adopted:
                    step("adopt", "ok", adopted)
                prior_previous = self.previous.resolve() if self.previous.is_symlink() else None
                old = self.swap(slot)
                res.previous_id = old.name if old else None
                step("swap", "ok", f"{res.previous_id} → {spec.release_id}")

                try:
                    self.run_hooks("post_swap", slot)
                    if not restart:
                        step("restart", "skip", "--no-restart: the daemon still runs the previous release")
                        res.ok = True
                        res.stale_units = [self.unit]
                        return res
                    self.restart()
                    step("restart", "ok")
                    ok, detail = self.health_gate(spec)
                    if not ok:
                        raise SlotError("health", detail)
                    step("health", "ok", detail)
                except SlotError as exc:
                    step(exc.stage, "fail", exc.message)
                    self._roll_back(old, spec, res, reason=str(exc), prior_previous=prior_previous)
                    return res

                res.pruned = self.prune()
                res.stale_units = self.stale_units()
                res.ok = True
                step("done", "ok")
                return res
        except SlotError as exc:
            res.error = str(exc)
            step(exc.stage, "fail", exc.message)
            return res

    def _roll_back(self, old: Path | None, spec: ReleaseSpec, res: ApplyResult, *, reason: str,
                   prior_previous: Path | None = None) -> None:
        res.error = reason
        res.rolled_back = True
        if old is None:
            res.error += " — no previous slot to roll back to"
            return
        _atomic_symlink(old, self.venv)
        # `previous` goes back to what it was before this apply, so the fallback chain the
        # operator had (and `update rollback previous`) survives a failed update.
        if prior_previous is not None and prior_previous.exists():
            _atomic_symlink(prior_previous, self.previous)
        prev_spec = ReleaseSpec(
            release_id=(self.read_release(old) or {}).get("release_id") or old.name,
            version=(self.read_release(old) or {}).get("version") or "",
        )
        try:
            self.restart()
            ok, detail = self.health_gate(prev_spec)
        except SlotError as exc:
            ok, detail = False, str(exc)
        res.steps.append(f"rollback:{'ok' if ok else 'fail'}:{detail[:80]}")
        if not ok:
            res.error += f" — ROLLBACK ALSO UNHEALTHY: {detail}"
        # The failed slot is neither live nor `previous` now: discard it, or every retry of
        # the same wheelhouse (same release id) would stop at "slot already exists".
        failed = self.releases / spec.release_id
        try:
            live = self.venv.resolve()
        except OSError:
            live = None
        if failed.is_dir() and live != failed.resolve():
            shutil.rmtree(failed, ignore_errors=True)
        _record_incident(
            "update_rolled_back",
            release=spec.release_id,
            restored=old.name,
            reason=reason[:300],
            restored_healthy=ok,
        )


# ---------------------------------------------------------------------------
# Floors: a plugin's ``navig>=X`` must hold against the staged core
# ---------------------------------------------------------------------------


def check_navig_floors(dists: Sequence[dict[str, Any]]) -> list[str]:
    """Every dist's ``Requires-Dist: navig…`` specifier must accept the staged core version.

    uv already refuses an unsatisfiable resolve for PyPI dists, but editables and wheel
    paths can slip past it; this is the explicit, named check.
    """
    try:
        from packaging.requirements import InvalidRequirement, Requirement
        from packaging.version import InvalidVersion, Version
    except ImportError:  # pragma: no cover — packaging ships with every navig install
        return []
    core = next((d for d in dists if normalize_dist(d.get("name", "")) == "navig"), None)
    if core is None:
        return ["staged release has no navig core"]
    try:
        core_v = Version(str(core["version"]))
    except InvalidVersion:
        return []
    errors = []
    for d in dists:
        for raw in d.get("requires") or []:
            try:
                req = Requirement(raw)
            except InvalidRequirement:
                continue
            if normalize_dist(req.name) != "navig" or req.marker is not None:
                continue
            if req.specifier and not req.specifier.contains(core_v, prereleases=True):
                errors.append(f"{d['name']} {d['version']} requires navig{req.specifier}, staged core is {core_v}")
    return errors


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _atomic_symlink(target: Path, link: Path) -> None:
    """Point *link* at *target* in one ``rename(2)`` — readers never see it missing."""
    tmp = link.with_name(f".{link.name}.swap-{os.getpid()}")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    os.symlink(str(target), str(tmp), target_is_directory=True)
    os.replace(tmp, link)


def _site_packages(venv: Path) -> Path | None:
    if sys.platform == "win32":
        p = venv / "Lib" / "site-packages"
        return p if p.is_dir() else None
    lib = venv / "lib"
    if not lib.is_dir():
        return None
    for d in sorted(lib.glob("python3*")):
        sp = d / "site-packages"
        if sp.is_dir():
            return sp
    return None


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _tail(r: subprocess.CompletedProcess, n: int = 300) -> str:
    text = ((r.stderr or "") + "\n" + (r.stdout or "")).strip()
    return text[-n:] if text else f"exit {r.returncode}"


def _record_incident(event: str, **data: Any) -> None:
    try:
        from navig.core.incidents import record

        record(event, **data)
    except Exception:  # noqa: BLE001 — an observation must never break the observed
        logger.warning("could not record incident %s", event)
