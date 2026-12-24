"""Wheelhouse — a self-describing set of wheels built from one commit (the ``wheelhouse`` channel).

Fixes reach the outpost brain between releases as wheels built from ``main``. Until now that
was ``/tmp/navig-3.34.0-13a770ac7-py3-none-any.whl`` copied by hand, one file per plugin, with
nothing recording which commit each came from. A wheelhouse is that same set with a manifest::

    ~/.navig/wheelhouse/<id>/
        manifest.json      {"schema": 1, "id", "commit", "core_version", "built_at",
                            "wheels": [{"name", "version", "file", "sha256"}]}
        navig-3.34.0-py3-none-any.whl
        navig_telegram-0.1.6-py3-none-any.whl
        …

``navig update build`` writes one; ``navig update push --host`` copies it; the
``wheelhouse`` update source reads the newest; the slot installer installs its wheels by
path (so a same-version PyPI release can never shadow the commit you built) after checking
every hash.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MANIFEST = "manifest.json"
SCHEMA = 1

_WHEEL_RE = re.compile(r"^(?P<name>[A-Za-z0-9_.]+?)-(?P<version>[^-]+)(-\d[^-]*)?-[^-]+-[^-]+-[^-]+\.whl$")


class WheelhouseError(RuntimeError):
    pass


def default_root() -> Path:
    env = os.environ.get("NAVIG_WHEELHOUSE_DIR")
    if env:
        return Path(env).expanduser()
    from navig.platform.paths import config_dir

    # ~/.navig/wheelhouse by default; follows NAVIG_CONFIG_DIR like every other store.
    return config_dir() / "wheelhouse"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_wheel_name(filename: str) -> tuple[str, str] | None:
    m = _WHEEL_RE.match(filename)
    if not m:
        return None
    return m.group("name"), m.group("version")


@dataclass
class WheelEntry:
    name: str
    version: str
    file: str
    sha256: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "version": self.version, "file": self.file, "sha256": self.sha256}


@dataclass
class Manifest:
    id: str
    commit: str | None
    core_version: str
    built_at: str
    wheels: list[WheelEntry] = field(default_factory=list)
    schema: int = SCHEMA
    #: Directory the manifest was read from (not serialised).
    path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "id": self.id,
            "commit": self.commit,
            "core_version": self.core_version,
            "built_at": self.built_at,
            "wheels": [w.to_dict() for w in self.wheels],
        }

    def wheel_for(self, dist: str) -> WheelEntry | None:
        from navig.update.slots import normalize_dist

        want = normalize_dist(dist)
        return next((w for w in self.wheels if normalize_dist(w.name) == want), None)

    @classmethod
    def from_dict(cls, data: dict[str, Any], path: Path | None = None) -> Manifest:
        if int(data.get("schema", 0)) != SCHEMA:
            raise WheelhouseError(f"unsupported wheelhouse schema {data.get('schema')!r}")
        try:
            wheels = [WheelEntry(**{k: str(w[k]) for k in ("name", "version", "file", "sha256")})
                      for w in data.get("wheels", [])]
            return cls(
                id=str(data["id"]),
                commit=data.get("commit"),
                core_version=str(data["core_version"]),
                built_at=str(data["built_at"]),
                wheels=wheels,
                path=path,
            )
        except (KeyError, TypeError) as exc:
            raise WheelhouseError(f"malformed manifest: {exc}") from exc


def write_manifest(directory: Path, *, commit: str | None, built_at: str | None = None,
                   release_id: str | None = None) -> Manifest:
    """Describe every ``*.whl`` in *directory* and write ``manifest.json`` beside them."""
    wheels: list[WheelEntry] = []
    for whl in sorted(directory.glob("*.whl")):
        parsed = parse_wheel_name(whl.name)
        if not parsed:
            raise WheelhouseError(f"not a wheel filename: {whl.name}")
        name, version = parsed
        wheels.append(WheelEntry(name=name, version=version, file=whl.name, sha256=sha256_file(whl)))
    from navig.update.slots import make_release_id, normalize_dist

    core = next((w for w in wheels if normalize_dist(w.name) == "navig"), None)
    if core is None:
        raise WheelhouseError(f"no navig core wheel in {directory}")
    built_at = built_at or _dt.datetime.now(_dt.timezone.utc).isoformat()
    manifest = Manifest(
        id=release_id or make_release_id(core.version, commit),
        commit=commit,
        core_version=core.version,
        built_at=built_at,
        wheels=wheels,
        path=directory,
    )
    tmp = directory / f".{MANIFEST}.tmp"
    tmp.write_text(json.dumps(manifest.to_dict(), indent=2), encoding="utf-8")
    os.replace(tmp, directory / MANIFEST)
    return manifest


def read_manifest(directory: Path) -> Manifest:
    try:
        data = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise WheelhouseError(f"no {MANIFEST} in {directory}") from exc
    except ValueError as exc:
        raise WheelhouseError(f"unreadable {MANIFEST} in {directory}: {exc}") from exc
    return Manifest.from_dict(data, path=directory)


def verify(manifest: Manifest) -> None:
    """Every listed wheel exists and hashes to what the manifest says. Raises on the first lie."""
    if manifest.path is None:
        raise WheelhouseError("manifest has no directory")
    for w in manifest.wheels:
        p = manifest.path / w.file
        if not p.is_file():
            raise WheelhouseError(f"missing wheel {w.file}")
        actual = sha256_file(p)
        if actual != w.sha256:
            raise WheelhouseError(f"hash mismatch for {w.file}: manifest {w.sha256[:12]}…, file {actual[:12]}…")


def list_manifests(root: Path | None = None) -> list[Manifest]:
    """Readable wheelhouses under *root*, oldest → newest by ``built_at``. Broken ones are skipped."""
    root = root or default_root()
    out: list[Manifest] = []
    if not root.is_dir():
        return out
    for d in root.iterdir():
        if not d.is_dir() or d.name.startswith("."):
            continue
        try:
            out.append(read_manifest(d))
        except WheelhouseError:
            continue
    return sorted(out, key=lambda m: m.built_at)


def latest_manifest(root: Path | None = None) -> Manifest | None:
    ms = list_manifests(root)
    return ms[-1] if ms else None
