"""Release set — what a slot must contain so that nothing installed today is lost tomorrow.

The core is never updated alone: a fresh slot gets the new core AND every ``navig-*`` plugin
the live runtime has, resolved together. The rules, per dist in the live venv:

* the channel provides it (a wheelhouse wheel, or the core pin) → install that;
* it was installed from a local path that still exists (an editable ``navig-outpost``
  checkout, a wheel file still on disk) → carry it over the same way;
* it is a ``navig-*`` dist with no local source → resolve it by name from the index
  (on the ``stable`` channel that is how plugins get their updates);
* anything else is named in the new resolve too, unpinned: an optional extra such as
  ``discord.py`` (``navig[discord]``) or ``twilio`` is not a dependency of the bare core,
  so leaving it to the resolve silently dropped working channels. Naming every live dist
  keeps them, at the live version unless the new release forces a move (``prefer``;
  ``--upgrade-deps`` takes the newest instead), and makes the smoke
  test refuse a slot that lost any of them.

Dropping a dist is explicit (``drop``) and recorded in the release file — never silent.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from navig.update.slots import ReleaseSpec, make_release_id, normalize_dist
from navig.update.wheelhouse import Manifest


def _local_path(direct_url: dict[str, Any] | None) -> tuple[Path | None, bool]:
    if not direct_url:
        return None, False
    url = str(direct_url.get("url") or "")
    if not url.startswith("file://"):
        return None, False
    # url2pathname, not unquote: file:///E:/x must become E:\x on Windows, not /E:/x.
    path = Path(url2pathname(urlparse(url).path))
    editable = bool((direct_url.get("dir_info") or {}).get("editable"))
    return (path if path.exists() else None), editable


#: Installer tooling a venv may carry; never part of what the release must contain.
_NEVER_CARRY = frozenset({"pip", "setuptools", "wheel", "uv"})


def is_navig_family(name: str) -> bool:
    n = normalize_dist(name)
    return n == "navig" or n.startswith("navig-")


def build_spec(
    live_dists: Sequence[dict[str, Any]],
    *,
    channel: str,
    core_version: str,
    manifest: Manifest | None = None,
    drop: Sequence[str] = (),
    upgrade_deps: bool = False,
) -> tuple[ReleaseSpec, list[str]]:
    """Return ``(spec, expect_dists)`` — what to install, and what must exist afterwards."""
    dropped = {normalize_dist(d) for d in drop}
    packages: list[str] = []
    editables: list[str] = []
    expect: list[str] = []
    prefer: dict[str, str] = {}

    if manifest is not None:
        if manifest.path is None:
            raise ValueError("wheelhouse manifest has no directory")
        core = manifest.wheel_for("navig")
        if core is None:
            raise ValueError(f"wheelhouse {manifest.id} has no navig core wheel")
        packages.append(str(manifest.path / core.file))
    else:
        packages.append(f"navig=={core_version}")
    expect.append("navig")

    for d in live_dists:
        name = d.get("name") or ""
        norm = normalize_dist(name)
        if norm == "navig" or norm in dropped:
            continue
        path, editable = _local_path(d.get("direct_url"))
        family = is_navig_family(name)
        wheel = manifest.wheel_for(name) if (manifest is not None and family) else None
        if wheel is not None:
            packages.append(str(manifest.path / wheel.file))  # type: ignore[union-attr]
        elif path is not None and editable:
            editables.append(str(path))
        elif path is not None and path.is_file() and path.suffix == ".whl":
            packages.append(str(path))
        elif family:
            packages.append(name)
        elif norm in _NEVER_CARRY:
            continue  # the venv's own tooling, not part of the release
        else:
            packages.append(name)  # optional extras survive; uv picks a compatible version
            if not upgrade_deps and path is None and d.get("version"):
                prefer[name] = str(d["version"])  # and keeps today's unless forced to move
        expect.append(name)

    # Any wheel the wheelhouse ships that is not installed yet is a NEW first-party plugin
    # only if the operator asked for it — a wheelhouse built for another host must not
    # silently add plugins here. So: manifest wheels beyond the live set are ignored.

    release_id = manifest.id if manifest is not None else make_release_id(core_version)
    commit = manifest.commit if manifest is not None else None
    spec = ReleaseSpec(
        release_id=release_id,
        version=manifest.core_version if manifest is not None else core_version,
        channel=channel,
        commit=commit,
        packages=packages,
        editables=editables,
        dropped=sorted(dropped),
        prefer=prefer,
    )
    return spec, expect
