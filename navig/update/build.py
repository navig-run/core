"""Build a wheelhouse from a labs commit and push it to a host — the ``wheelhouse`` channel's supply side.

This replaces the hand procedure in ``docs/dev/outpost-brain-update.md`` Appendix A (detach a
checkout, ``python -m build`` the core, ``scp`` one wheel to ``/tmp``) with one that:

* builds from a clean detached worktree of an exact commit (never the dirty checkout);
* builds the core AND every plugin the target host has installed, so plugins move with the
  core instead of rotting at whatever wheel was last copied by hand;
* records commit + sha256 per wheel in ``manifest.json``;
* uploads into a hidden ``.<id>.partial`` directory and renames it into place only after
  every file's hash checks out on the far side — a half-copied wheelhouse is never visible.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from navig.update.slots import normalize_dist
from navig.update.wheelhouse import Manifest, WheelhouseError, default_root, write_manifest

Runner = Callable[..., subprocess.CompletedProcess]


def _run(cmd: Sequence[str], cwd: str | Path | None = None, timeout: float = 900) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(c) for c in cmd], cwd=str(cwd) if cwd else None, capture_output=True, text=True,
        timeout=timeout, encoding="utf-8", errors="replace",
    )


def _ok(r: subprocess.CompletedProcess, what: str) -> str:
    if r.returncode != 0:
        tail = ((r.stderr or "") + (r.stdout or "")).strip()[-400:]
        raise WheelhouseError(f"{what} failed: {tail or f'exit {r.returncode}'}")
    return (r.stdout or "").strip()


def labs_root(start: Path, runner: Runner = _run) -> Path:
    """The MAIN checkout of the labs repo that *start* belongs to (worktrees resolve to it)."""
    common = _ok(runner(["git", "-C", str(start), "rev-parse", "--path-format=absolute", "--git-common-dir"]),
                 "locate the labs repository")
    root = Path(common).parent
    if not (root / "core" / "pyproject.toml").is_file():
        raise WheelhouseError(f"{root} is not the NAVIG labs repository (no core/pyproject.toml)")
    return root


def _project_name(pyproject: Path) -> str | None:
    try:
        import tomllib
    except ImportError:  # pragma: no cover — 3.10
        import tomli as tomllib  # type: ignore[no-redef]
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    name = (data.get("project") or {}).get("name")
    return str(name) if name else None


def source_map(root: Path) -> dict[str, Path]:
    """Normalised dist name → project dir, for every buildable first-party project."""
    found: dict[str, Path] = {}
    candidates = [root / "core", root / "registry" / "sdk" / "python"]
    candidates += sorted(p.parent for p in (root / "plugins").glob("*/pyproject.toml"))
    candidates += sorted(p.parent for p in (root / "packages").glob("*/pyproject.toml"))
    for d in candidates:
        name = _project_name(d / "pyproject.toml")
        if name:
            found.setdefault(normalize_dist(name), d)
    return found


REMOTE_DISTS_CMD = (
    '"$HOME/.navig/runtime/venv/bin/python" -I -c '
    "\"import json,importlib.metadata as m;print(json.dumps(sorted({d.metadata['Name'] for d in m.distributions() if d.metadata['Name']})))\""
)


def remote_dists(server_config: dict[str, Any], remote_ops: Any) -> list[str]:
    r = remote_ops.execute_command(REMOTE_DISTS_CMD, server_config=server_config, timeout=60)
    out = (getattr(r, "stdout", "") or "").strip()
    try:
        return list(json.loads(out.splitlines()[-1]))
    except (ValueError, IndexError) as exc:
        raise WheelhouseError(f"could not list the host's installed dists: {out[-200:] or exc}") from exc


def plan_build(installed: Sequence[str], sources: dict[str, Path]) -> tuple[list[Path], list[str]]:
    """``(project dirs to build, installed navig dists with no source here)``. Core always first."""
    dirs: list[Path] = [sources["navig"]]
    unsourced: list[str] = []
    for name in installed:
        norm = normalize_dist(name)
        if norm == "navig" or not (norm.startswith("navig-")):
            continue
        d = sources.get(norm)
        if d is None:
            unsourced.append(name)
        elif d not in dirs:
            dirs.append(d)
    return dirs, unsourced


def _builder(uv: str | None) -> list[str]:
    if uv:
        return [uv, "build", "--wheel", "--quiet"]
    return [sys.executable, "-m", "build", "--wheel"]


def build_wheelhouse(
    root: Path,
    *,
    ref: str = "origin/main",
    names: Sequence[str] = (),
    out_root: Path | None = None,
    uv: str | None = None,
    fetch: bool = True,
    runner: Runner = _run,
    on_step: Callable[[str], None] | None = None,
) -> tuple[Manifest, list[str]]:
    """Build *ref*'s core + the plugins in *names*. Returns ``(manifest, unsourced dist names)``."""
    say = on_step or (lambda _m: None)
    out_root = out_root or default_root()
    if fetch:
        say("fetch origin")
        _ok(runner(["git", "-C", str(root), "fetch", "--quiet", "origin"], timeout=180), "git fetch")
    sha = _ok(runner(["git", "-C", str(root), "rev-parse", f"{ref}^{{commit}}"]), f"resolve {ref}")
    short = sha[:9]
    wt = root / ".dev" / "worktrees" / f"wheelhouse-{short}"
    if wt.exists():
        runner(["git", "-C", str(root), "worktree", "remove", "--force", str(wt)])
    say(f"checkout {short} (clean, detached)")
    _ok(runner(["git", "-C", str(root), "worktree", "add", "--detach", str(wt), sha], timeout=300),
        "git worktree add")
    out_root.mkdir(parents=True, exist_ok=True)
    stage = out_root / f".building-{short}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    try:
        dirs, unsourced = plan_build(names, source_map(wt))
        for d in dirs:
            say(f"build {d.relative_to(wt).as_posix()}")
            _ok(runner([*_builder(uv), "--out-dir", str(stage), str(d)], cwd=wt, timeout=900),
                f"build {d.name}")
        manifest = write_manifest(stage, commit=sha)
        final = out_root / manifest.id
        if final.exists():
            shutil.rmtree(final)
        os.replace(stage, final)
        manifest.path = final
        return manifest, unsourced
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        runner(["git", "-C", str(root), "worktree", "remove", "--force", str(wt)], timeout=120)


def remote_commit(server_config: dict[str, Any], remote_ops: Any) -> str | None:
    """The commit the host's navig was built from, when it can tell (``version --json``)."""
    from navig.update.checker import REMOTE_VERSION_CMD

    r = remote_ops.execute_command(REMOTE_VERSION_CMD, server_config=server_config, timeout=60)
    # The output is indented JSON, possibly after a notice line: parse from the first brace.
    # Reading only the last line ("}") made this None for every host, so the guard never ran.
    out = getattr(r, "stdout", "") or ""
    try:
        data, _end = json.JSONDecoder().raw_decode(out[out.index("{"):])
    except ValueError:
        return None
    return data.get("commit") or None


def contains_commit(root: Path, build_commit: str, installed_commit: str,
                    runner: Runner = _run) -> bool | None:
    """Does *build_commit* contain *installed_commit*? None when git does not know it.

    The brain is shipped to from several sessions; on 2026-12-15 one installed a build of a
    stale ``main`` 26 minutes after another had shipped the Feed, and silently removed it.
    A push that would move the brain BACKWARDS is refused unless asked for explicitly.
    """
    known = runner(["git", "-C", str(root), "cat-file", "-e", f"{installed_commit}^{{commit}}"])
    if known.returncode != 0:
        return None
    r = runner(["git", "-C", str(root), "merge-base", "--is-ancestor", installed_commit, build_commit])
    return r.returncode == 0


def push_wheelhouse(manifest: Manifest, server_config: dict[str, Any], remote_ops: Any,
                    on_step: Callable[[str], None] | None = None) -> str:
    """Copy *manifest*'s wheelhouse to the host; returns the remote directory."""
    say = on_step or (lambda _m: None)
    if manifest.path is None:
        raise WheelhouseError("manifest has no local directory")
    r = remote_ops.execute_command(
        f'mkdir -p "$HOME/.navig/wheelhouse/.{manifest.id}.partial" && echo "$HOME"',
        server_config=server_config, timeout=30,
    )
    home = (getattr(r, "stdout", "") or "").strip().splitlines()[-1:] or [""]
    home = home[0]
    if getattr(r, "returncode", 1) != 0 or not home.startswith("/"):
        raise WheelhouseError(f"could not prepare the remote wheelhouse: {(getattr(r, 'stderr', '') or '')[-200:]}")
    partial = f"{home}/.navig/wheelhouse/.{manifest.id}.partial"
    final = f"{home}/.navig/wheelhouse/{manifest.id}"
    files = [w.file for w in manifest.wheels] + ["manifest.json"]
    for name in files:
        say(f"upload {name}")
        if not remote_ops.upload_file(manifest.path / name, f"{partial}/{name}", server_config):
            raise WheelhouseError(f"upload of {name} failed")
    say("verify hashes on the host")
    expected = "\n".join(f"{w.sha256}  {w.file}" for w in manifest.wheels)
    check = (
        f'cd "{partial}" && printf %s "{expected}\n" | sha256sum -c --quiet - '
        f'&& rm -rf "{final}" && mv "{partial}" "{final}" && echo PUSHED'
    )
    r = remote_ops.execute_command(check, server_config=server_config, timeout=120)
    if "PUSHED" not in (getattr(r, "stdout", "") or ""):
        raise WheelhouseError(f"remote hash check failed: {((getattr(r, 'stdout', '') or '') + (getattr(r, 'stderr', '') or ''))[-300:]}")
    return final
