"""
Community asset installer — install/manage skills, playbooks, workflows, etc.

Extracted from navig/cli/__init__.py.
"""

from __future__ import annotations

import re
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import typer

from navig import console_helper as ch

# Asset-type prefixes we accept in a spec (`<type>:owner/repo`).
# `persona` was missing: `persona:owner/repo` fell to the default type and installed the
# persona into the skills store, where no persona loader looks.
_KNOWN_TYPES = {
    "skill", "space", "plugin", "formation", "prompt", "playbook", "workflow", "webapp", "block",
    "lens", "persona",
}

# Legacy install types that normalize INTO the block format (no breaking rename —
# a `playbook:`/`workflow:` spec installs as a block with a minimal generated manifest).
_TYPE_ALIASES = {"playbook": "block", "workflow": "block"}


class CatalogUnavailable(RuntimeError):
    """This install carries no Bay catalog, so there is nothing to search."""


# ============================================================================
# Community asset installer (GitHub-backed)
# ============================================================================
# Resolves specs like:
#   github:navig-run/registry/cli-skills/developer/git-ops   (community pillar)
#   skill:owner/repo[@ref]                                     (whole-repo asset)
# and installs the folder into the local store so the loaders discover it.


def _parse_spec(spec: str, default_type: str = "skill") -> dict:
    """Parse an install spec into {type, owner, repo, ref, subpath, id}."""
    s = spec.strip()
    ref = "main"
    if "@" in s:
        s, ref = s.rsplit("@", 1)

    asset_type = default_type
    explicit = False  # an explicit `skill:`/`space:`/… scheme wins over path inference
    if ":" in s:
        prefix, rest = s.split(":", 1)
        prefix = prefix.lower()
        if prefix == "github":
            s = rest
        elif prefix in _KNOWN_TYPES:
            asset_type, s, explicit = prefix, rest, True
        else:
            s = rest  # unknown scheme — treat remainder as a path

    parts = [p for p in s.strip("/").split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"invalid spec '{spec}' — expected owner/repo[/path][@ref]")

    owner, repo = parts[0], parts[1]
    # Our registry was `community` until 2026-10-16: an old command still installs.
    from navig.registry_repo import canonical_repo

    repo = canonical_repo(owner, repo)
    subpath = parts[2:]
    asset_id = subpath[-1] if subpath else repo

    # Infer type from the community pillar segment when present — but only when
    # the caller did NOT pin the type via a scheme prefix (e.g. `skill:`). A path
    # like `.../packages/.../skills-registry/x` must not be mis-read as a package.
    if subpath and not explicit:
        head = subpath[0].lower()
        if "space" in head:
            asset_type = "space"
        elif "skill" in head:
            asset_type = "skill"
        elif "persona" in head:
            asset_type = "persona"
        elif "package" in head or head in ("packs", "pack", "plugins", "plugin"):
            asset_type = "package"
        elif "prompt" in head:
            asset_type = "prompt"
        elif "formation" in head:
            asset_type = "formation"
        elif "webapp" in head:
            asset_type = "webapp"
        elif head in ("lens", "lenses"):
            asset_type = "lens"
        elif "block" in head or "playbook" in head or "workflow" in head:
            asset_type = "block"

    # Normalize legacy types into the block format (playbook/workflow → block).
    asset_type = _TYPE_ALIASES.get(asset_type, asset_type)

    return {"type": asset_type, "owner": owner, "repo": repo, "ref": ref, "subpath": subpath, "id": asset_id}


def _dest_for(asset_type: str, asset_id: str, install_root: Path | None = None) -> Path:
    """Resolve the install destination so the relevant loader will discover it.

    ``install_root`` overrides the global user store with a caller-chosen dir
    (e.g. a project's ``.navig/skills`` for a project-local install — which
    ``skills.loader.get_skill_dirs`` scans via ``find_app_root``).
    """
    if install_root is not None:
        return install_root / asset_id

    from navig.platform.paths import config_dir, spaces_dir, store_dir

    if asset_type == "space":
        return spaces_dir() / asset_id
    if asset_type == "persona":
        return config_dir() / "personas" / asset_id
    if asset_type in ("package", "plugin"):
        # NOT packages_dir() — that is `~/.navig/packs`, retired with the handler-pack
        # removal in 2026-07 and scanned by nothing, so a plugin "installed" here was
        # silently unreachable. And NOT the fall-through to `skills/` that "plugin"
        # used to take, which put a plugin where a skill loader would look for it.
        # Plugins are installed through the plugin host; this branch exists only so a
        # stray caller lands somewhere a loader actually scans.
        from navig.platform.paths import plugins_dir

        return plugins_dir() / asset_id
    if asset_type == "formation":
        return store_dir() / "formations" / asset_id
    if asset_type == "prompt":
        return store_dir() / "prompts" / asset_id
    if asset_type == "webapp":
        # config_dir(), not Path.home() — every other asset type here honours the
        # configured NAVIG dir (via store_dir()); only webapp hardcoded the real home, so
        # an install under a custom NAVIG_CONFIG_DIR landed in ~/.navig anyway. Identical
        # for a default install (config_dir() IS ~/.navig), so nothing moves.
        return config_dir() / "webapps" / asset_id
    if asset_type == "block":
        return store_dir() / "blocks" / asset_id
    # skills (and unknown types) live in the user content store under skills/
    return store_dir() / "skills" / asset_id


def _install_package_via_host(info: dict, *, dry_run: bool) -> None:
    """Install a plugin through the plugin host — the one place plugins are installed.

    `navig install plugin:<spec>` used to fall through to the generic asset flow and
    write into `packages_dir()` (`~/.navig/packs`), a directory nothing has scanned
    since the handler-pack retirement in 2026-07. The command printed a success line
    and installed nothing usable — the worst shape a bug can take, because nothing
    looks wrong until someone looks for the plugin.

    `navig store install` was already the canonical verb (`docs/plugin-spec.md` →
    Naming: "Canonical verbs: `navig store install / remove`"), so this FORWARDS to the
    same dispatcher rather than growing a second install path. Two install paths is
    how the two end up disagreeing.

    Two cases are refused instead of quietly doing something else: the host clones
    `git clone --depth 1 <url>` and cannot honour a ref, and it installs a repository
    root, so a sub-path spec would install the wrong thing. Installing the default
    branch when a tag was asked for is not a partial success — it is the wrong version.
    """
    ref, subpath = info.get("ref") or "main", info.get("subpath")
    owner, repo = info.get("owner"), info.get("repo")

    if subpath:
        ch.error(
            f"'{info['id']}' is a sub-path of a larger repository; the plugin host "
            "installs a repository root.\n"
            "Use:  navig store install <local-dir | .zip | git-url | name>"
        )
        raise typer.Exit(2)
    if ref not in ("main", "master", "HEAD"):
        ch.error(
            f"the plugin host installs the default branch, not '@{ref}'.\n"
            "Use:  navig store install <path-or-git-url> once the branch exists, "
            "or clone it yourself."
        )
        raise typer.Exit(2)
    if not owner or not repo:
        ch.error(
            f"cannot derive a plugin source from '{info['id']}'.\n"
            "Use:  navig store install <local-dir | .zip | git-url | name>"
        )
        raise typer.Exit(2)

    source = f"https://github.com/{owner}/{repo}"
    if dry_run:
        ch.info(f"dry-run · would install plugin from {source}")
        ch.info("          (validated through the plugin host, then wired)")
        return

    from navig.hub import apply_action

    ch.info(f"Installing plugin from {source} ...")
    result = apply_action(f"plugin:{source}", "install")
    if not result.get("ok"):
        ch.error(result.get("message", "plugin install failed"))
        raise typer.Exit(1)
    ch.success(result.get("message", "installed"))


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    """Extract guarding against path traversal (zip-slip)."""
    dest = dest.resolve()
    for member in tar.getmembers():
        target = (dest / member.name).resolve()
        # Strict containment — a bare prefix check passes sibling dirs
        # (e.g. `<dest>-evil`), is_relative_to does not.
        if not target.is_relative_to(dest):
            raise ValueError(f"unsafe path in archive: {member.name}")
    tar.extractall(dest)  # noqa: S202 — members validated above


# Top-level dirs that hold USER STATE — never destroyed or overwritten by an install.
_PROTECTED_STATE = {"memory", "plans", "inbox", "state"}


def _is_protected_state(parts: tuple[str, ...]) -> bool:
    """True if a path (relative parts) lives under a protected state dir, at the
    root or inside ``.navig/`` (e.g. ``memory/x``, ``.navig/plans/y``)."""
    if not parts:
        return False
    if parts[0] in _PROTECTED_STATE:
        return True
    return parts[0] == ".navig" and len(parts) > 1 and parts[1] in _PROTECTED_STATE


def _merge_additive(src: Path, dest: Path, *, capabilities_only: bool = False) -> dict[str, int]:
    """Copy *src* → *dest* **additively** — the safe replacement for rmtree+copytree.

    - capability files (skills, manifest, prompts, …) are refreshed (overwritten);
    - existing user **state** (memory/plans/inbox/state) is *never* overwritten;
    - missing state is seeded on a fresh install unless *capabilities_only* (upgrade).

    Returns ``{"added", "refreshed", "preserved"}`` counts.
    """
    stats = {"added": 0, "refreshed": 0, "preserved": 0}
    for f in src.rglob("*"):
        if not f.is_file():
            continue
        rel = f.relative_to(src)
        target = dest / rel
        protected = _is_protected_state(rel.parts)
        exists = target.exists()
        if protected and capabilities_only:
            continue  # upgrade: leave state entirely alone (don't even seed)
        if protected and exists:
            stats["preserved"] += 1
            continue  # never overwrite a user's state
        stats["refreshed" if exists else "added"] += 1
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, target)
        # Published spaces ship state only as `<name>.example.<ext>` (no one's real memory
        # or routes in a public repo). Seed the live file from it on install so inbox
        # routing and memory work at once; an existing live file is never touched.
        live = _live_name_for_example(target) if protected else None
        if live is not None and not live.exists():
            shutil.copy2(f, live)
            stats["added"] += 1
    return stats


def _live_name_for_example(path: Path) -> Path | None:
    """``routes.example.yaml`` → ``routes.yaml``; None for a file that is not an example."""
    stem, dot, ext = path.name.rpartition(".")
    if not dot or not stem.endswith(".example") or stem == ".example":
        return None
    return path.with_name(f"{stem[: -len('.example')]}.{ext}")


_COMMIT_ID = re.compile(r"[0-9a-f]{40}")


def _archive_commit(tar: tarfile.TarFile) -> str | None:
    """The commit a GitHub archive was cut from, or None when it does not say.

    GitHub writes the commit id as the comment of the archive's pax global header (the
    same value `git get-tar-commit-id` reads). It is what lets `install freeze` pin an
    asset to the exact tree that is on disk, whatever branch or tag was asked for.
    """
    sha = str((tar.pax_headers or {}).get("comment", "")).strip()
    return sha if _COMMIT_ID.fullmatch(sha) else None


def _download_subtree(
    owner: str, repo: str, ref: str, subpath: list[str], dest: Path, force: bool,
    *, additive: bool = False, capabilities_only: bool = False,
    meta: dict | None = None,
) -> dict[str, int] | None:
    """Download <owner>/<repo>@<ref>, place <subpath> into <dest>.

    ``additive=True`` merges (never deletes state); otherwise the legacy
    rmtree+copytree (force-overwrite) path — used only for pure-capability skills.
    ``meta``, when given, receives ``{"commit": <sha or None>}`` for the archive fetched.
    """
    url = f"https://codeload.github.com/{owner}/{repo}/tar.gz/{ref}"
    with tempfile.TemporaryDirectory() as td:
        tgz = Path(td) / "asset.tar.gz"
        req = urllib.request.Request(url, headers={"User-Agent": "navig-cli"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(tgz, "wb") as f:  # noqa: S310 — https only
            shutil.copyfileobj(resp, f)

        extract_dir = Path(td) / "x"
        extract_dir.mkdir()
        with tarfile.open(tgz, "r:gz") as tar:
            if meta is not None:
                meta["commit"] = _archive_commit(tar)
            _safe_extract(tar, extract_dir)

        roots = [p for p in extract_dir.iterdir() if p.is_dir()]
        if not roots:
            raise ValueError("downloaded archive was empty")
        src = roots[0]
        for seg in subpath:
            src = src / seg
        if not src.is_dir():
            raise ValueError(f"path '{'/'.join(subpath)}' not found in {owner}/{repo}@{ref}")

        if additive:
            dest.mkdir(parents=True, exist_ok=True)
            return _merge_additive(src, dest, capabilities_only=capabilities_only)

        if dest.exists():
            if not force:
                raise FileExistsError(str(dest))
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest)
        return None


# Asset types installed **additively** (merge capabilities, preserve user state)
# rather than via destructive rmtree+copytree. Skills are pure capability → legacy path.
_ADDITIVE_TYPES = {"space", "persona", "package"}


def install_asset(
    spec: str,
    force: bool = False,
    dry_run: bool = False,
    default_type: str = "skill",
    *,
    upgrade: bool = False,
    install_root: Path | None = None,
):
    """Install a community asset from GitHub into the local store.

    Spaces/personas/packages install **additively**: capability files are
    refreshed and merged into the registry, but ``memory``/``plans``/``inbox``/
    ``state`` are never destroyed or overwritten. ``upgrade=True`` refreshes
    capabilities only and leaves all state untouched.

    ``install_root`` installs into a caller-chosen dir (``install_root/<id>``)
    instead of the global user store — e.g. a project's ``.navig/skills`` for a
    project-local install.
    """
    info = _parse_spec(spec, default_type)
    if info["type"] == "lens":
        _install_lens(info, force=force or upgrade, dry_run=dry_run)
        return
    if info["type"] in ("package", "plugin"):
        # BOTH spellings reach here. `plugin:owner/repo` parses to type "plugin"
        # (explicit prefix), while `github:owner/repo/plugins/x` infers "package" —
        # and `_dest_for` had a branch for neither, so they went to the skills store
        # and the retired packs dir respectively. Two names for one asset type, two
        # different wrong destinations.
        if install_root is not None:
            # The plugin host has one install root; a caller-chosen dir is not a thing
            # it can do. Silently ignoring it would install somewhere the caller did not
            # ask for, which for a plugin means commands appearing from nowhere.
            ch.error(
                "plugins cannot be installed to a custom root; the plugin host owns "
                f"one install location.\nGot install_root={install_root}."
            )
            raise typer.Exit(2)
        _install_package_via_host(info, dry_run=dry_run)
        return
    dest = _dest_for(info["type"], info["id"], install_root=install_root)
    additive = info["type"] in _ADDITIVE_TYPES

    # Non-additive (skills): keep the "already installed → need --force" guard.
    # Additive types are safe to re-merge; require --force/--upgrade only to refresh
    # an *existing* one (so a bare re-run doesn't silently overwrite customizations).
    if dest.exists() and not dry_run:
        if not additive and not force:
            ch.warning(f"'{info['id']}' already installed at {dest}. Use --force to overwrite.")
            return
        if additive and not force and not upgrade:
            ch.warning(
                f"'{info['id']}' already installed at {dest}. "
                "Use --force to refresh capabilities (state preserved) or --upgrade for capabilities-only."
            )
            return

    src_label = f"github:{info['owner']}/{info['repo']}"
    if info["subpath"]:
        src_label += "/" + "/".join(info["subpath"])

    if dry_run:
        mode = "additively merge" if additive else "install"
        ch.info(f"dry-run · would {mode} {info['type']} '{info['id']}'")
        ch.info(f"          from {src_label}@{info['ref']}")
        ch.info(f"          into {dest}")
        if additive:
            ch.info("          (memory/plans/inbox/state preserved)")
        return

    ch.info(f"Installing {info['type']} '{info['id']}' from {src_label} ...")

    # Try the requested ref, then fall back main->master.
    refs = [info["ref"]] + (["master"] if info["ref"] == "main" else [])
    last_err: Exception | None = None
    merge_stats: dict[str, int] | None = None
    fetched: dict = {}
    used_ref = info["ref"]
    for ref in refs:
        try:
            merge_stats = _download_subtree(
                info["owner"], info["repo"], ref, info["subpath"], dest, force,
                additive=additive, capabilities_only=upgrade, meta=fetched,
            )
            last_err = None
            used_ref = ref
            break
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code == 404:
                continue  # try next ref
            break
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_err = exc
            break
    if last_err is not None:
        ch.warning(f"Could not install '{spec}': {last_err}")
        raise ValueError(str(last_err))

    _report_installed(info, dest, merge_stats, additive=additive)
    if install_root is None:
        # Only the user store is recorded: it is what `list`, `freeze` and `update` read.
        _record_install(info, dest, ref=used_ref, commit=fetched.get("commit"))


def _report_installed(
    info: dict, dest: Path, merge_stats: dict[str, int] | None, *, additive: bool
) -> None:
    """Say what landed, after the kind's own check (a skill parses, a block finalizes)."""
    if additive:
        # Register the workshop in the spaces registry (enabled) so it's switchable.
        if info["type"] == "space":
            try:
                from navig.spaces import registry as _registry  # noqa: PLC0415

                _registry.register(dest, id=info["id"], name=info["id"], source="root", enabled=True)
            except Exception:  # noqa: BLE001
                pass
        if merge_stats is not None:
            ch.info(
                f"✓ {info['type']} '{info['id']}' → {dest}  "
                f"(+{merge_stats['added']} new · {merge_stats['refreshed']} refreshed · "
                f"{merge_stats['preserved']} state files preserved)"
            )
        return

    # Validate skills load.
    if info["type"] == "skill":
        try:
            from navig.skills.loader import parse_skill_file

            skill = parse_skill_file(dest / "SKILL.md")
            if skill:
                ch.info(f"✓ Installed skill '{skill.name}' → {dest}")
            else:
                ch.warning(f"Installed to {dest}, but SKILL.md did not parse — check the asset.")
        except Exception as exc:  # noqa: BLE001
            # This branch used to print "✓ Installed" and drop the exception. Parsing
            # SKILL.md is the ONLY validation this install does, so the one case where
            # it blew up was also the one case that claimed success — while the branch
            # right above it, for the milder "returned nothing", correctly warned.
            ch.warning(f"Installed to {dest}, but SKILL.md could not be read — {exc}")
    elif info["type"] == "block":
        _finalize_block_install(dest, info["id"])
    else:
        ch.info(f"✓ Installed {info['type']} '{info['id']}' → {dest}")


def _install_lens(info: dict, *, force: bool, dry_run: bool) -> None:
    """A Lens is ONE file (``.user.js``), installed through the Lens store — not a folder
    copied into ``store_dir()`` — so it gets the same parse/syntax/@require checks as
    ``navig lens add`` and shows up in every browser host. ``…/<id>`` resolves to
    ``…/<id>/lens.user.js``; a path ending in ``.user.js`` is taken as-is."""
    from navig.lenses import LensFetchError, LensFormatError, LensStore, fetch_text

    path = "/".join(info["subpath"])
    if not path.endswith(".user.js"):
        path = f"{path}/lens.user.js" if path else "lens.user.js"
    refs = [info["ref"]] + (["master"] if info["ref"] == "main" else [])
    urls = [f"https://raw.githubusercontent.com/{info['owner']}/{info['repo']}/{r}/{path}" for r in refs]
    if dry_run:
        ch.info(f"dry-run · would install lens from {urls[0]}")
        return

    store = LensStore()
    last: Exception | None = None
    for url in urls:
        try:
            source = fetch_text(url)
        except LensFetchError as exc:
            last = exc
            continue
        try:
            existing = store.get(store.preview(source).id)
            if existing is not None and not force:
                ch.warning(f"Lens '{existing.id}' already installed. Use --force to update it.")
                return
            rec = store.save(source, origin="bay", install_url=url)
        except LensFormatError as exc:
            raise ValueError(f"not a valid lens: {exc}") from exc
        ch.info(f"✓ Installed lens '{rec.name}' ({rec.id}) — {'on' if rec.enabled else 'off'}")
        for w in rec.manifest.warnings if rec.manifest else []:
            ch.warning(w)
        return
    ch.warning(f"Could not install lens from {urls[0]}: {last}")
    raise ValueError(str(last))


def _finalize_block_install(dest: Path, asset_id: str) -> None:
    """Post-install for blocks: normalize legacy assets, pin the digest in the
    project lockfile, and generate the SKILL.md shim so the block is discoverable
    as a skill by NAVIG's skill surfaces (and, in a wired project, under .claude/)."""
    from navig.blocks.loader import normalize_legacy_asset, parse_block_file, write_skill_shim

    try:
        if not (dest / "BLOCK.md").exists():
            normalize_legacy_asset(dest, asset_id)  # playbook/workflow → minimal block
        block = parse_block_file(dest / "BLOCK.md")
    except Exception as exc:  # noqa: BLE001
        ch.warning(f"Installed to {dest}, but BLOCK.md did not parse — {exc}")
        return

    if block is None:
        ch.warning(f"Installed to {dest}, but no BLOCK.md was found.")
        return

    # Parts of the install that can fail WITHOUT the files failing to land. Collected
    # rather than printed inline so the final line can say whether it was complete —
    # every one of these used to be followed by an unqualified green ✓.
    degraded: list[str] = []

    # Pin the digest into the project lockfile (tamper evidence on re-apply).
    try:
        from datetime import datetime, timezone

        from navig.blocks.policy import write_lock_entry
        from navig.platform.paths import find_app_root

        root = find_app_root()
        if root is not None:
            write_lock_entry(
                root, block.id, version=block.version, digest=block.digest,
                source=f"store:{dest.name}", trust="first-party",
                installed_at=datetime.now(timezone.utc).isoformat(),
            )
    except Exception as exc:  # noqa: BLE001
        # ch.dim is the quietest sink there is, and what is lost here is the block's
        # TAMPER EVIDENCE: without the pinned digest, a later `navig apply` cannot tell
        # that the block on disk is the one that was installed. For the paid tier the
        # verified receipt is the entire product claim, so this is a warning.
        degraded.append(f"digest not pinned in the lockfile ({exc}) — no tamper "
                        "evidence when this block is re-applied")

    try:
        write_skill_shim(dest)
    except Exception as exc:  # noqa: BLE001
        # Silent `pass` before. The shim is what makes an installed block show up in
        # the skill surfaces (and under .claude/ in a wired project) — without it the
        # block is installed and invisible, which reads exactly like a failed install.
        degraded.append(f"skill shim not written ({exc}) — this block will not appear "
                        "in skill surfaces")

    if degraded:
        ch.warning(f"Installed block '{block.name}' ({block.id} v{block.version}) → {dest}")
        for item in degraded:
            ch.warning(f"  ✗ {item}")
    else:
        ch.info(f"✓ Installed block '{block.name}' ({block.id} v{block.version}) → {dest}")
    ch.dim(f"  apply: navig apply {block.id}")


# ============================================================================
# Install record — where each installed asset came from
# ============================================================================
# One JSON file beside the store's typed folders. Without it an install left no trace of
# its source: `freeze` had nothing to print and `update` needed the spec typed again.
# The folders stay the truth for WHAT is installed; this file only adds where it came from.


def _record_file() -> Path:
    from navig.platform.paths import store_dir

    return store_dir() / "installed.json"


def _load_records() -> dict[str, dict]:
    """`{"<type>/<name>": record}` — read-only, empty when absent or unreadable."""
    from navig.core.json_io import load_json_safe

    data = load_json_safe(_record_file(), default={})
    assets = data.get("assets") if isinstance(data, dict) else None
    if not isinstance(assets, dict):
        return {}
    return {k: v for k, v in assets.items() if isinstance(v, dict)}


def _record_install(info: dict, dest: Path, *, ref: str, commit: str | None) -> None:
    """Remember the source of what was just installed. Never fails the install."""
    from datetime import datetime, timezone

    from navig.core.json_io import atomic_write_json, load_json_for_update

    key = f"{info['type']}/{info['id']}"
    try:
        target = _record_file()
        data = load_json_for_update(target, default={"version": 1, "assets": {}})
        assets = data.setdefault("assets", {})
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        previous = assets.get(key) if isinstance(assets.get(key), dict) else {}
        assets[key] = {
            "type": info["type"],
            "name": info["id"],
            "source": "/".join([info["owner"], info["repo"], *info["subpath"]]),
            "ref": ref,
            "commit": commit,
            "installed_at": previous.get("installed_at") or now,
            "updated_at": now,
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(data, target)
    except Exception as exc:  # noqa: BLE001 — the asset is installed; only its record is lost
        ch.warning(
            f"Installed, but its source could not be recorded ({exc}). "
            f"'navig install update {info['id']}' will need the full spec."
        )


def _forget_record(typ: str, name: str) -> None:
    """Drop the record of a removed asset. A failure here leaves a harmless stale entry."""
    from navig.core.json_io import atomic_write_json, load_json_for_update

    try:
        target = _record_file()
        if not target.is_file():
            return
        data = load_json_for_update(target, default={"version": 1, "assets": {}})
        if isinstance(data.get("assets"), dict) and data["assets"].pop(f"{typ}/{name}", None):
            atomic_write_json(data, target)
    except Exception as exc:  # noqa: BLE001
        ch.dim(f"  (install record not updated: {exc})")


def _spec_of(record: dict, *, pinned: bool = False) -> str:
    """The spec that reinstalls a recorded asset: at its ref, or *pinned* to its commit."""
    ref = (record.get("commit") if pinned else None) or record.get("ref") or "main"
    return f"{record['type']}:{record['source']}@{ref}"


def _split_kind(spec: str) -> tuple[str | None, str]:
    """`space:ops`, `space/ops`, `skill:owner/repo/x` or `ops` → (kind or None, folder name)."""
    kinds = {typ for typ, _root in _install_roots()}
    body = spec.strip().split("@", 1)[0]
    head, sep, rest = body.partition(":")
    if sep and head.lower() in kinds:
        return head.lower(), _asset_name(rest)
    parts = [p for p in body.strip("/").split("/") if p]
    if not sep and len(parts) == 2 and parts[0].lower() in kinds:
        return parts[0].lower(), parts[1]
    return None, _asset_name(body)


def _matching_assets(spec: str) -> list[tuple[str, str, Path]]:
    kind, name = _split_kind(spec)
    return [row for row in _installed_assets() if row[1] == name and kind in (None, row[0])]


def _one_installed(spec: str) -> tuple[str, str, Path] | None:
    """The single installed asset *spec* names; None when absent, exit 1 when ambiguous."""
    matches = _matching_assets(spec)
    if len(matches) > 1:
        name = matches[0][1]
        kinds = " and a ".join(typ for typ, _n, _p in matches)
        ch.error(f"'{name}' is installed as a {kinds}. Say which one, e.g. {matches[0][0]}:{name}")
        raise typer.Exit(1)
    return matches[0] if matches else None


def _install_roots() -> list[tuple[str, Path]]:
    """Every directory `install add` writes into, by asset type — the read side of `_dest_for`.

    The list used to name two of them (skills, spaces), so a block, persona, formation,
    prompt or webapp that `install add` had just written was missing from `install list`.
    Plugins are absent on purpose: the plugin host installs and lists them
    (`navig store list`).
    """
    from navig.platform.paths import config_dir, spaces_dir, store_dir

    return [
        ("skill", store_dir() / "skills"),
        ("space", spaces_dir()),
        ("block", store_dir() / "blocks"),
        ("persona", config_dir() / "personas"),
        ("formation", store_dir() / "formations"),
        ("prompt", store_dir() / "prompts"),
        ("webapp", config_dir() / "webapps"),
    ]


def _installed_assets() -> list[tuple[str, str, Path]]:
    found: list[tuple[str, str, Path]] = []
    for typ, root in _install_roots():
        if root.is_dir():
            found += [(typ, d.name, d) for d in sorted(root.iterdir()) if d.is_dir()]
    return found


def _asset_name(spec: str) -> str:
    """`skill:owner/repo`, `github:…/git-ops` or a bare name → the installed folder name."""
    return spec.split(":")[-1].strip("/").split("/")[-1]


#: The file or folder each kind's loader reads. Its absence is the one fault `status`
#: can state as a fact; kinds without an entry here are only checked for being non-empty.
#: A space is judged by the space system's own rule (``.navig/`` or a root manifest).
_ENTRY_POINT = {"skill": "SKILL.md"}


def _asset_fault(typ: str, path: Path) -> str | None:
    """Why this installed asset cannot load, or None. Structural only — nothing is run."""
    try:
        if not any(path.iterdir()):
            return "the folder is empty"
    except OSError as exc:
        return f"unreadable: {exc}"
    if typ == "space":
        from navig.spaces.space_manifest import is_space_dir

        if not is_space_dir(path):
            return "no .navig/ folder or space manifest"
    entry = _ENTRY_POINT.get(typ)
    if entry and not (path / entry).exists():
        return f"{entry} is missing"
    return None


def list_assets(plain: bool = False):
    """List assets installed into the local store."""
    found = _installed_assets()

    if not found:
        ch.info("Nothing installed yet. See what is available: navig install browse")
        return

    if plain:
        for typ, name, path in found:
            ch.raw_print(f"{typ}\t{name}\t{path}")
        return

    from navig.console_helper import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Type", style="dim", no_wrap=True)
    table.add_column("Name", style="cyan", no_wrap=True)
    table.add_column("Path")
    for typ, name, path in found:
        table.add_row(typ, name, str(path))
    ch.console.print(table)
    ch.dim(f"\n{len(found)} installed. Check them: navig install status")


_REMOVAL_LOSES = {
    "space": "The folder and everything in it is removed, including its memory, plans and "
             "inbox. This cannot be undone.",
}


def remove_asset(spec: str, force: bool = False):
    """Remove one installed asset of any kind, by name, `type:name` or its full spec.

    Asks first unless *force*. It used to delete at once — `--force` promised to "skip
    confirmation" that did not exist — and a Space folder holds memory, plans and inbox.
    It also knew two of the seven kinds, so a block or persona could be installed and
    listed but not removed.
    """
    match = _one_installed(spec)
    if match is None:
        # Nothing was removed: that is a usage error (exit 2), not a success.
        ch.error(f"'{_split_kind(spec)[1]}' is not installed.")
        raise typer.Exit(2)
    typ, name, dest = match
    if not ch.confirm_operation(
        operation_name=f"Delete {typ} '{name}' ({dest})",
        operation_type="critical",
        details=_REMOVAL_LOSES.get(
            typ, "The folder and everything in it is removed. This cannot be undone."
        ),
        auto_confirm=force,
    ):
        ch.warning(f"Nothing removed: '{name}' is still installed.")
        raise typer.Exit(1)
    shutil.rmtree(dest)
    if typ == "space":
        # The registry row pointed at the folder that is now gone; leaving it listed a
        # space that cannot be opened. No tombstone: a reinstall must be discoverable.
        try:
            from navig.spaces import registry as _registry  # noqa: PLC0415

            _registry.forget(str(dest), remember=False)
        except Exception as exc:  # noqa: BLE001
            ch.warning(
                f"Removed, but the spaces registry still lists it ({exc}): navig space forget {name}"
            )
    _forget_record(typ, name)
    ch.info(f"✓ Removed {typ} '{name}' ({dest})")


def _is_bare_name(spec: str) -> bool:
    """True for `git-ops` or `skill:git-ops` — a name, not a source to download."""
    return "/" not in spec.split(":", 1)[-1].strip("/")


def _recorded_spec(spec: str) -> str:
    """The source spec of the installed asset *spec* names. Exits 1 when it cannot be known."""
    match = _one_installed(spec)
    if match is None:
        ch.error(f"'{_split_kind(spec)[1]}' is not installed.")
        ch.info("  Installed assets: navig install list")
        raise typer.Exit(1)
    typ, name, _path = match
    record = _load_records().get(f"{typ}/{name}")
    if not record or not record.get("source"):
        ch.error(
            f"No source is recorded for {typ} '{name}' "
            "(installed before records were kept, or by hand)."
        )
        ch.info("  Give its full spec once: navig install update <type>:<owner>/<repo>/<path>")
        raise typer.Exit(1)
    return _spec_of(record)


def update_assets(spec: str | None = None, dry_run: bool = False, all_assets: bool = False):
    """Reinstall an asset from its source: by installed name, by full spec, or all of them."""
    if all_assets:
        _update_all(dry_run=dry_run)
        return
    if not spec:
        # Nothing was updated; the help used to promise "omit to update all".
        ch.error("Name the asset to update (navig install update <name>), or pass --all.")
        ch.info("  Installed assets: navig install list")
        raise typer.Exit(1)
    install_asset(
        _recorded_spec(spec) if _is_bare_name(spec) else spec, force=True, dry_run=dry_run
    )


def _update_all(*, dry_run: bool) -> None:
    records = _load_records()
    installed = _installed_assets()
    known = [
        (typ, name, records[f"{typ}/{name}"])
        for typ, name, _p in installed
        if (records.get(f"{typ}/{name}") or {}).get("source")
    ]
    unknown = len(installed) - len(known)
    if not known:
        ch.error("No installed asset has a recorded source, so there is nothing to update from.")
        ch.info("  Update one by its full spec: navig install update <type>:<owner>/<repo>/<path>")
        raise typer.Exit(1)
    failed: list[str] = []
    for typ, name, record in known:
        try:
            install_asset(_spec_of(record), force=True, dry_run=dry_run)
        except (ValueError, OSError, SystemExit, typer.Exit) as exc:
            failed.append(f"{typ}/{name}: {exc}")
    done = len(known) - len(failed)
    line = f"{done} of {len(known)} {'would be updated' if dry_run else 'updated'}"
    if unknown:
        line += f" · {unknown} skipped (no recorded source)"
    if failed:
        ch.error(line)
        for item in failed:
            ch.error(f"  ✗ {item}")
        raise typer.Exit(1)
    ch.info(f"✓ {line}")


def show_asset(spec: str):
    """Print what is on disk for one installed asset; exit 1 when it is not installed."""
    name = _split_kind(spec)[1]
    matches = _matching_assets(spec)
    if not matches:
        ch.error(f"'{name}' is not installed.")
        ch.info("  Installed assets: navig install list")
        raise typer.Exit(1)

    from datetime import datetime

    from navig.console_helper import Table

    records = _load_records()
    for typ, _name, path in matches:
        record = records.get(f"{typ}/{name}") or {}
        files = [f for f in path.rglob("*") if f.is_file()]
        size = sum(f.stat().st_size for f in files)
        newest = max((f.stat().st_mtime for f in files), default=path.stat().st_mtime)
        fault = _asset_fault(typ, path)
        table = Table(box=None, show_header=False, padding=(0, 2))
        table.add_column("Field", style="dim", no_wrap=True)
        table.add_column("Value")
        table.add_row("Name", name)
        table.add_row("Type", typ)
        table.add_row("Path", str(path))
        if record.get("source"):
            at = f"@{record.get('ref') or 'main'}"
            if record.get("commit"):
                at += f"  (commit {record['commit'][:12]})"
            table.add_row("Source", f"{record['source']}{at}")
            table.add_row(
                "Installed", str(record.get("updated_at") or record.get("installed_at") or "—")
            )
        else:
            table.add_row("Source", "[dim]○ not recorded[/dim]")
        table.add_row("Files", f"{len(files)}  ({size / 1024:.0f} KB)")
        table.add_row("Last changed", datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M"))
        table.add_row("State", f"[red]✗ {fault}[/red]" if fault else "[green]● ok[/green]")
        ch.console.print(table)
    if any(_asset_fault(typ, path) for typ, _n, path in matches):
        ch.dim(f"\nReinstall it from its source: navig install update {name}")


def freeze_rows() -> list[dict]:
    """Every installed asset with the spec that reinstalls the exact tree on disk.

    ``spec`` is None when no source is recorded; ``pinned`` is False when the archive did
    not name its commit, so the spec follows a branch or tag instead.
    """
    records = _load_records()
    rows: list[dict] = []
    for typ, name, _path in _installed_assets():
        record = records.get(f"{typ}/{name}") or {}
        has_source = bool(record.get("source"))
        rows.append({
            "type": typ,
            "name": name,
            "spec": _spec_of(record, pinned=True) if has_source else None,
            "pinned": bool(has_source and record.get("commit")),
        })
    return rows


def freeze_assets(plain: bool = False, json_out: bool = False):
    """Print installed assets as specs pinned to the commit each was installed from.

    One spec per line, so the output is a lock file: `navig install add --from <file>`
    restores it. Lines starting with `#` say what could not be pinned. *plain* is kept
    for callers of the old signature; the output is always plain.
    """
    rows = freeze_rows()
    if json_out:
        ch.emit_json({"assets": rows}, ensure_ascii=False)
        return
    for row in rows:
        if row["spec"] is None:
            ch.raw_print(
                f"# {row['type']} {row['name']}: no source recorded, cannot be reinstalled from here"
            )
            continue
        if not row["pinned"]:
            ch.raw_print(
                f"# {row['type']} {row['name']}: commit unknown, the next line follows its branch or tag"
            )
        ch.raw_print(row["spec"])


def install_from_file(path: Path, *, force: bool = False, dry_run: bool = False) -> None:
    """Install every spec in a lock file written by `install freeze`. Exits 1 on any failure."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        ch.error(f"Cannot read {path}: {exc}")
        raise typer.Exit(1) from exc
    specs = [ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]
    if not specs:
        ch.error(f"{path} names nothing to install.")
        raise typer.Exit(1)
    failed: list[str] = []
    for spec in specs:
        try:
            install_asset(spec, force=force, dry_run=dry_run)
        except (ValueError, OSError, SystemExit, typer.Exit) as exc:
            failed.append(f"{spec}: {exc}")
    if failed:
        ch.error(f"{len(specs) - len(failed)} of {len(specs)} installed from {path}")
        for item in failed:
            ch.error(f"  ✗ {item}")
        raise typer.Exit(1)
    verb = "would be installed" if dry_run else "handled"
    ch.info(f"✓ {len(specs)} of {len(specs)} {verb} from {path}")


def status_assets(json_out: bool = False) -> None:
    """Check that every installed asset still has what its loader reads.

    Structural, not behavioural: a skill needs its `SKILL.md`, a space its `.navig/`, and
    every kind a non-empty folder. Exits 1 when any asset fails, so a script can gate on it.
    """
    rows = [
        {"type": typ, "name": name, "path": str(path), "fault": _asset_fault(typ, path)}
        for typ, name, path in _installed_assets()
    ]
    broken = [r for r in rows if r["fault"]]

    if json_out:
        ch.emit_json({"ok": not broken, "assets": rows}, ensure_ascii=False)
    elif not rows:
        ch.info("Nothing installed yet. See what is available: navig install browse")
    else:
        from navig.console_helper import Table

        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Type", style="dim", no_wrap=True)
        table.add_column("Name", style="cyan", no_wrap=True)
        table.add_column("State", no_wrap=True)
        table.add_column("Next step")
        for r in rows:
            if r["fault"]:
                table.add_row(
                    r["type"], r["name"], f"[red]✗ {r['fault']}[/red]",
                    f"navig install show {r['name']}",
                )
            else:
                table.add_row(r["type"], r["name"], "[green]● ok[/green]", "[dim]—[/dim]")
        ch.console.print(table)
        if broken:
            ch.dim(f"\n{len(broken)} of {len(rows)} cannot load. Reinstall: navig install update <name>")
        else:
            ch.dim(f"\n{len(rows)} installed, all present. Find more: navig install browse")
    if broken:
        raise typer.Exit(1)


def browse_assets(
    asset_type: str | None = None,
    force_refresh: bool = False,
) -> list[dict]:
    """Every item in the Bay catalog, projected to what the installer prints.

    The catalog is the one the daemon serves at ``/api/deck/bay`` and the ``navig_bay_list``
    MCP tool reads (``gather_bay_items``); it ships inside the package, so this needs no
    network and ``force_refresh`` has nothing to refetch. Raises :class:`CatalogUnavailable`
    when the install carries no catalog — an empty list would read as "nothing exists".
    """
    from navig.gateway.deck.routes.catalog import gather_bay_items

    data = gather_bay_items(kind=asset_type or None)
    if data.get("source") == "unavailable":
        raise CatalogUnavailable("no Bay catalog in this install")
    return [
        {
            "type": str(item.get("kind") or "?"),
            "name": str(item.get("slug") or item.get("name") or "?"),
            "title": str(item.get("name") or ""),
            "description": str(item.get("tagline") or item.get("description") or ""),
            "tags": list(item.get("tags") or []),
            "install": str(item.get("install") or ""),
            "installed": item.get("installed"),
        }
        for item in data.get("items", [])
    ]


def search_assets(
    query: str,
    asset_type: str | None = None,
    force_refresh: bool = False,
) -> list[dict]:
    """Catalog items in which every word of *query* starts a word of the item.

    Name, description and tags are searched. A query word matches the start of a word,
    not any substring: `git` finds `git-ops` and `github`, not "digital". Items whose
    name matches come first.
    """
    import re

    words = [w for w in re.split(r"[^a-z0-9]+", query.lower()) if w]
    found: list[tuple[bool, dict]] = []
    for asset in browse_assets(asset_type=asset_type, force_refresh=force_refresh):
        name_tokens = re.split(r"[^a-z0-9]+", f"{asset['name']} {asset['title']}".lower())
        tokens = name_tokens + re.split(
            r"[^a-z0-9]+",
            " ".join([asset["type"], asset["description"], *asset["tags"]]).lower(),
        )
        if words and all(any(t.startswith(w) for t in tokens) for w in words):
            in_name = any(t.startswith(w) for t in name_tokens for w in words)
            found.append((not in_name, asset))
    return [asset for _rank, asset in sorted(found, key=lambda pair: pair[0])]


def _installed_cell(asset: dict) -> str:
    state = asset.get("installed")
    if state is True:
        return "[green]● installed[/green]"
    if state is False:
        return "[dim]○ —[/dim]"
    return "[dim]?[/dim]"  # a kind this machine cannot enumerate: unknown, not "no"


def _catalog_or_exit(fetch):  # noqa: ANN001, ANN202
    try:
        return fetch()
    except CatalogUnavailable as exc:
        ch.error("The Bay catalog is not available in this install.")
        ch.info("  Browse it online: https://navig.run/bay")
        raise typer.Exit(1) from exc


# ============================================================================
# install_app — Typer CLI group (extracted from navig/cli/__init__.py)
# ============================================================================

install_app = typer.Typer(
    help=(
        "Install community assets (skills, playbooks, workflows, …) from GitHub. "
        "(A package on a remote host: navig host maintenance install <package>.)"
    ),
    invoke_without_command=True,
    no_args_is_help=False,
)


@install_app.callback()
def install_callback(ctx: typer.Context):
    """Install community assets from GitHub into store/."""
    if ctx.invoked_subcommand is None:
        list_assets()
        raise typer.Exit()


@install_app.command("add")
def install_add(
    ctx: typer.Context,
    spec: str = typer.Argument(None, help="type:owner/repo[/path][@ref]  e.g. skill:myuser/my-skill"),
    force: bool = typer.Option(False, "--force", "-f", help="Refresh capabilities if already installed (state preserved for spaces)."),
    upgrade: bool = typer.Option(False, "--upgrade", "-u", help="Update capabilities only — never touch memory/plans/inbox/state."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing files."),
    from_file: Path = typer.Option(None, "--from", help="Install every spec in a lock file written by `navig install freeze`."),
):
    """Install an asset from GitHub.

    SPEC format: <type>:<owner>/<repo>[/path][@ref]

    Types: skill, space, block (playbook and workflow install as blocks), persona,
    formation, prompt, webapp, lens, plugin

    Spaces/personas install **additively** — capabilities merge & refresh,
    but your ``memory``/``plans``/``inbox``/``state`` are never overwritten.

    Examples:

      navig install add skill:myuser/my-skill

      navig install add space:myorg/ops-space@v1.2.0 --upgrade

      navig install add --from navig.lock
    """
    if from_file is not None:
        if spec:
            ch.error("Give a spec or --from <file>, not both.")
            raise typer.Exit(1)
        from navig.platform.paths import resolve_user_path

        install_from_file(resolve_user_path(from_file), force=force, dry_run=dry_run)
        return
    if not spec:
        ch.error("Name what to install, e.g. navig install add skill:myuser/my-skill")
        ch.info("  See what is available: navig install browse")
        raise typer.Exit(1)
    try:
        install_asset(spec, force=force, dry_run=dry_run, upgrade=upgrade)
    except (ValueError, SystemExit) as exc:
        raise typer.Exit(1) from exc


@install_app.command("list")
def install_list(
    ctx: typer.Context,
    plain: bool = typer.Option(False, "--plain", help="Plain output for scripting."),
):
    """List installed assets: skills, spaces, blocks, personas, formations, prompts, webapps."""
    list_assets(plain=plain)


@install_app.command("remove")
def install_remove(
    ctx: typer.Context,
    spec: str = typer.Argument(..., help="The installed name, type:name when two kinds share it, or the full spec."),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation."),
):
    """Remove an installed asset of any kind. Asks first; the folder is deleted."""
    try:
        remove_asset(spec, force=force)
    except (ValueError, SystemExit) as exc:
        raise typer.Exit(1) from exc


@install_app.command("update")
def install_update(
    ctx: typer.Context,
    spec: str = typer.Argument(None, help="The installed name, or a full spec."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without changes."),
    all_assets: bool = typer.Option(False, "--all", help="Update every installed asset that has a recorded source."),
):
    """Update an installed asset by reinstalling it from the source it was installed from."""
    try:
        update_assets(spec, dry_run=dry_run, all_assets=all_assets)
    except (ValueError, SystemExit) as exc:
        raise typer.Exit(1) from exc


@install_app.command("upgrade")
def install_upgrade(
    ctx: typer.Context,
    spec: str = typer.Argument(None, help="The installed name, or a full spec."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without changes."),
):
    """Upgrade an asset's **capabilities only** — memory/plans/inbox/state untouched."""
    if not spec:
        ch.error("Name the asset to upgrade, e.g. navig install upgrade space:navig-run/…")
        raise typer.Exit(1)
    try:
        install_asset(
            _recorded_spec(spec) if _is_bare_name(spec) else spec, upgrade=True, dry_run=dry_run
        )
    except (ValueError, SystemExit) as exc:
        raise typer.Exit(1) from exc


@install_app.command("show")
def install_show(
    ctx: typer.Context,
    spec: str = typer.Argument(..., help="The installed name, or the spec it was installed from."),
):
    """Show where an installed asset lives, its size, and whether it can load."""
    try:
        show_asset(spec)
    except (ValueError, SystemExit) as exc:
        raise typer.Exit(1) from exc


@install_app.command("freeze")
def install_freeze(
    ctx: typer.Context,
    plain: bool = typer.Option(False, "--plain", hidden=True, help="Accepted for old scripts; the output is always plain."),
    json_out: bool = typer.Option(False, "--json", help="JSON output."),
):
    """Print installed assets as specs pinned to their commit — a lock file.

    Restore it with: navig install add --from <file>
    """
    freeze_assets(plain=plain, json_out=json_out)


@install_app.command("status")
def install_status(
    ctx: typer.Context,
    json_out: bool = typer.Option(False, "--json", help="JSON output."),
):
    """Check that every installed asset still has the files its loader reads."""
    status_assets(json_out=json_out)


@install_app.command("search")
def install_search(
    ctx: typer.Context,
    query: str = typer.Argument(..., help="Search query (name, description, tags)"),
    type_filter: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Only this kind: skill, space, plugin, block, persona, prompt, lens, …",
    ),
    refresh: bool = typer.Option(
        False, "--refresh", help="Accepted for compatibility: the catalog ships with NAVIG."
    ),
    plain: bool = typer.Option(False, "--plain", help="Plain output for scripting."),
    json_out: bool = typer.Option(False, "--json", help="JSON output."),
) -> None:
    """
    Search the Bay catalog: skills, spaces, plugins, blocks and personas.

    Every word must match (name, description or tags). Each result carries the exact
    command that installs it.

    Examples:
        navig install search docker
        navig install search backup --type space
        navig install search git --json
    """
    results = _catalog_or_exit(
        lambda: search_assets(query, asset_type=type_filter, force_refresh=refresh)
    )

    if json_out:
        ch.emit_json(results, ensure_ascii=False)
        return

    if not results:
        ch.warning(f"Nothing in the catalog matches {query!r}.")
        ch.dim("  The whole catalog: navig install browse")
        return

    if plain:
        for asset in results:
            # raw: Rich would expand the tabs a script splits on
            ch.raw_print(f"{asset['type']}\t{asset['name']}\t{asset['install']}")
        return

    from navig.console_helper import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Type", style="dim", no_wrap=True)
    table.add_column("Name", style="cyan", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Description")
    for asset in results:
        table.add_row(asset["type"], asset["name"], _installed_cell(asset), asset["description"])
    ch.console.print(table)

    ch.console.print()
    for asset in results[:5]:
        ch.console.print(f"  [dim]{asset['name']}:[/dim] {asset['install']}", soft_wrap=True)
    more = "" if len(results) <= 5 else "  (install commands for all: --plain)"
    ch.dim(f"\n{len(results)} result(s).{more}")


@install_app.command("browse")
def install_browse(
    ctx: typer.Context,
    type_filter: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Only this kind: skill, space, plugin, block, persona, prompt, lens, …",
    ),
    refresh: bool = typer.Option(
        False, "--refresh", help="Accepted for compatibility: the catalog ships with NAVIG."
    ),
    plain: bool = typer.Option(False, "--plain", help="Plain output for scripting."),
    json_out: bool = typer.Option(False, "--json", help="JSON output."),
) -> None:
    """
    Browse the Bay catalog: everything NAVIG can install.

    Examples:
        navig install browse
        navig install browse --type skill
        navig install browse --type space --plain
    """
    assets = _catalog_or_exit(
        lambda: browse_assets(asset_type=type_filter, force_refresh=refresh)
    )

    if json_out:
        ch.emit_json(assets, ensure_ascii=False)
        return

    if not assets:
        ch.warning(f"The catalog has nothing of type {type_filter!r}.")
        ch.dim("  Every kind: navig install browse")
        return

    if plain:
        for asset in assets:
            # raw: Rich would expand the tabs a script splits on
            ch.raw_print(f"{asset['type']}\t{asset['name']}\t{asset['install']}")
        return

    from navig.console_helper import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Type", style="dim", no_wrap=True)
    table.add_column("Name", style="cyan", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Description")
    for asset in sorted(assets, key=lambda a: (a["type"], a["name"])):
        table.add_row(asset["type"], asset["name"], _installed_cell(asset), asset["description"])
    ch.console.print(table)
    ch.dim(f"\n{len(assets)} item(s). How to install one: navig install search <name>")
