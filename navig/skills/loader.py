"""Unified skill discovery and loading.

Supports three SKILL.md formats:
  1. Full NAVIG frontmatter – id, name, version, category, tags, platforms, tools, safety
  2. Legacy NAVIG frontmatter – name, description, category, navig-commands, risk-level
  3. Plain SKILL.md – no frontmatter, id/name derived from folder name

Also supports `.skill.yaml` companion files for code-generated skills.

Usage::

    from navig.skills.loader import load_all_skills

    skills = load_all_skills()
    for s in skills:
        print(s.id, s.safety, s.tags)
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from navig.tools.interfaces import SkillSpec

# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------


class SkillSecurityError(ValueError):
    """Raised when a SKILL.md install spec fails security validation."""

    def __init__(self, field_name: str, value: str, reason: str) -> None:
        super().__init__(f"Skill security violation in '{field_name}': {reason} (value={value!r})")
        self.field_name = field_name
        self.value = value
        self.reason = reason


# Safe pattern for brew/apt package names (no version specifiers)
_SAFE_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@+._/\-]*$")
# Safe pattern for pip/npm/cargo — allows PEP 440 / semver version specifiers
_SAFE_VERSIONED_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9@+._/\-]*([ \t]*[!<>=~^]{1,2}[A-Za-z0-9._*+-]*)*$"
)


def _validate_install_spec(spec: dict[str, Any]) -> None:
    """
    Validate an ``install:`` frontmatter block against security constraints.

    Raises:
        SkillSecurityError: on the first violation found.
    """
    if not isinstance(spec, dict):
        return

    for mgr in ("brew", "apt"):
        pkg = spec.get(mgr)
        if pkg and isinstance(pkg, str):
            if not _SAFE_PACKAGE_RE.match(pkg):
                raise SkillSecurityError(
                    f"install.{mgr}",
                    pkg,
                    "package name contains disallowed characters",
                )

    for mgr in ("pip", "npm", "cargo"):
        pkg = spec.get(mgr)
        if pkg and isinstance(pkg, str):
            if not _SAFE_VERSIONED_RE.match(pkg):
                raise SkillSecurityError(
                    f"install.{mgr}",
                    pkg,
                    "package name contains disallowed characters",
                )

    go_pkg = spec.get("go")
    if go_pkg and isinstance(go_pkg, str):
        if "://" in go_pkg:
            raise SkillSecurityError(
                "install.go",
                go_pkg,
                "Go module path must not contain a URL scheme (://)",
            )
        # Same strict charset floor as brew/apt/pip/npm/cargo — block spaces and
        # shell metacharacters (;, &, |, `, $, leading -) even though no live
        # executor runs this block today (defense-in-depth).
        if not _SAFE_VERSIONED_RE.match(go_pkg):
            raise SkillSecurityError(
                "install.go",
                go_pkg,
                "Go module path contains disallowed characters",
            )

    dl = spec.get("download", {})
    if isinstance(dl, str):
        # String form (`download: "https://…"`) — validate it too, not just the dict form.
        if dl and not dl.startswith("https://"):
            raise SkillSecurityError("install.download", dl, "download URL must use https://")
    elif isinstance(dl, dict):
        url = dl.get("url", "")
        if url and not str(url).startswith("https://"):
            raise SkillSecurityError(
                "install.download.url",
                str(url),
                "download URL must use https://",
            )


# ---------------------------------------------------------------------------
# Public data contract
# ---------------------------------------------------------------------------


@dataclass
class Skill:
    """Canonical internal representation of a NAVIG skill."""

    id: str
    name: str
    version: str
    category: str
    tags: list[str]
    platforms: list[str]
    tools: list[str]
    safety: str  # safe | elevated | destructive
    body_markdown: str  # raw Markdown body (after the frontmatter)
    examples: list[str]  # extracted fenced bash blocks from Examples section
    source_path: Path

    # Optional enrichment fields (absent in legacy format = empty string)
    description: str = ""
    user_invocable: bool = True

    def to_spec(self) -> SkillSpec:
        """Convert this loaded text-definition into a typed runtime pipeline abstraction."""
        from navig.tools.interfaces import SkillSpec

        return SkillSpec(
            id=self.id,
            name=self.name,
            version=self.version,
            description=self.description,
            # For now tools are just defined as strings,
            # we'd instantiate actual ToolSpecs if we parsed them
            tools=[],
        )


# Internal helpers
# ---------------------------------------------------------------------------


_FENCE_OPEN = re.compile(r"^```[^\n]*\n")


def _unwrap_fenced_frontmatter(text: str) -> tuple[str, bool]:
    """Strip a code fence that wraps the whole file when frontmatter sits inside it.

    Fifteen builtin skills shipped with the whole file inside a triple-backtick ``skill`` fence
    and every declared field was silently discarded: ``_load_frontmatter`` reads
    frontmatter only at byte 0, so the loader fell through to deriving id/name from the
    folder. The file is valid Markdown and valid YAML once unwrapped, and a ``Skill`` was
    returned rather than an error -- the degraded result IS the documented plain-Markdown
    fallback. So a user who makes the same mistake in their own skill gets one that lists
    as present and has no description, with nothing to tell them why.

    Only fires for a wrapper-style fence (no info, ``skill``, ``markdown`` or ``md``) whose
    next line opens a frontmatter block and which does not close before the end, so a file
    that merely begins with a code sample -- even one showing frontmatter -- is untouched. Returns ``(text, unwrapped)``; the
    caller owns the warning, because it has the path.
    """
    m = _FENCE_OPEN.match(text)
    if not m:
        return text, False
    # A ```yaml (or any other language) block is a code sample, not a wrapper -- a skill
    # that documents frontmatter by opening with an example must keep it as Markdown.
    if m.group(0)[3:].strip().lower() not in _WRAPPER_FENCE_INFO:
        return text, False
    inner = text[m.end() :]
    if not inner.lstrip().startswith("---"):
        return text, False
    lines = inner.rstrip().splitlines()
    if lines and lines[-1].strip() == "```":
        inner = "\n".join(lines[:-1]) + "\n"
    elif _closes_at_top_level(lines):
        # No closing fence at the end, yet the opening fence closes somewhere earlier:
        # it wraps a leading sample, not the file.
        return text, False
    return inner.lstrip(), True


# Fence info strings a whole-file wrapper uses; anything else is a language-tagged sample.
_WRAPPER_FENCE_INFO = frozenset({"", "skill", "markdown", "md"})


def _closes_at_top_level(lines: list[str]) -> bool:
    """True when a bare ``` closes the opening fence (inner tagged blocks balanced out)."""
    depth = 0
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("```"):
            continue
        if stripped == "```":
            if depth == 0:
                return True
            depth -= 1
        else:
            depth += 1
    return False


def _load_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Return (frontmatter_dict, body_markdown) from a SKILL.md string.

    Handles:
    - Full/YAML frontmatter (starts with ``---``)
    - No frontmatter (empty dict returned, full text as body)
    """
    if not text.startswith("---"):
        return {}, text

    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text

    try:
        import yaml  # lazy — navig help must stay <50ms
    except ImportError:
        return {}, parts[2].lstrip()

    try:
        fm = yaml.safe_load(parts[1])
    except Exception:
        fm = {}
    if not isinstance(fm, dict):  # a list/scalar frontmatter would crash fm.get()
        fm = {}

    return fm, parts[2].lstrip()


def read_frontmatter(path: Path) -> dict[str, Any]:
    """The frontmatter of a skill file as a dict -- the ONE parser every surface uses.

    `commands/skills.py` carried its own copy of `_load_frontmatter` for `skill list`
    and `skill lint`. Two parsers for one format drift: when this module learned to
    unwrap a fenced frontmatter, the runtime loaded a skill's description while
    `navig skill list` still showed it blank -- the CLI and the agent disagreeing about
    the same file. The copy also let a non-mapping YAML value through (`safe_load(...)
    or {}` returns a list unchanged), which `fm.get()` then crashes on.

    Unreadable file -> ``{}``, like the plain-Markdown fallback. Callers that need to
    know WHETHER the file is well-formed (lint) should inspect the raw text themselves;
    this answers "what does the loader see", tolerance included.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):  # malformed UTF-8 is unreadable too -- never abort a listing
        return {}
    text, _ = _unwrap_fenced_frontmatter(text)
    fm, _body = _load_frontmatter(text)
    return fm


def _extract_examples(body: str) -> list[str]:
    """Pull fenced ```bash ... ``` blocks (or bare ``` ... ```) from an Examples section."""
    # Find the Examples section
    section_match = re.search(r"^#+ Examples?\s*\n(.*?)(?=^#+ |\Z)", body, re.MULTILINE | re.DOTALL)
    if not section_match:
        return []

    section = section_match.group(1)
    # Extract fenced code blocks
    return re.findall(r"```(?:bash|sh)?\s*\n(.*?)```", section, re.DOTALL)


def _slug(text: str) -> str:
    """Convert human name to kebab-case id."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


# ---------------------------------------------------------------------------
# Full frontmatter → Skill (format 1)
# ---------------------------------------------------------------------------


def _from_full_fm(fm: dict[str, Any], body: str, path: Path) -> Skill:
    """Parse format-1 SKILL.md: id, name, version, category, tags, platforms, tools, safety."""
    folder_slug = _slug(path.parent.name)

    def _list(key: str) -> list[str]:
        val = fm.get(key, [])
        if isinstance(val, list):
            return [str(v) for v in val]
        if isinstance(val, str):
            return [v.strip() for v in val.split(",") if v.strip()]
        return []

    return Skill(
        id=fm.get("id") or folder_slug,
        name=fm.get("name") or path.parent.name,
        version=str(fm.get("version", "1.0.0")),
        category=fm.get("category", "general"),
        tags=_list("tags"),
        platforms=_list("platforms") or ["linux", "macos", "windows"],
        tools=_list("tools") or _list("allowed-tools"),  # accept Claude's key too
        safety=fm.get("safety", "safe"),
        body_markdown=body,
        examples=_extract_examples(body),
        source_path=path,
        description=fm.get("description", ""),
        user_invocable=bool(fm.get("user_invocable", True)),
    )


# ---------------------------------------------------------------------------
# Legacy frontmatter → Skill (format 2)
# ---------------------------------------------------------------------------


def _from_legacy_fm(fm: dict[str, Any], body: str, path: Path) -> Skill:
    """Parse format-2 SKILL.md: name, description, category, risk-level, navig-commands."""
    folder_slug = _slug(path.parent.name)

    # Map legacy risk-level → safety
    risk = fm.get("risk-level", fm.get("risk_level", "safe"))
    safety_map = {"safe": "safe", "elevated": "elevated", "destructive": "destructive"}
    safety = safety_map.get(str(risk).lower(), "safe")

    # Extract platform hints from frontmatter
    raw_plat = fm.get("platforms")
    if isinstance(raw_plat, list):
        platforms = [str(p) for p in raw_plat]
    else:
        platforms = ["linux", "macos", "windows"]

    return Skill(
        id=fm.get("id") or folder_slug,
        name=fm.get("name") or path.parent.name,
        version=str(fm.get("version", "0.0.1")),
        category=fm.get("category", "general"),
        tags=[],
        platforms=platforms,
        tools=[],
        safety=safety,
        body_markdown=body,
        examples=_extract_examples(body),
        source_path=path,
        description=fm.get("description", ""),
        user_invocable=bool(fm.get("user-invocable", fm.get("user_invocable", True))),
    )


# ---------------------------------------------------------------------------
# No frontmatter → Skill (format 3)
# ---------------------------------------------------------------------------


def _from_plain_md(body: str, path: Path) -> Skill:
    """Parse format-3 SKILL.md: plain markdown, no frontmatter block."""
    folder_slug = _slug(path.parent.name)

    # Best-effort: pull first H1 as name
    name_match = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
    name = name_match.group(1).strip() if name_match else path.parent.name

    return Skill(
        id=folder_slug,
        name=name,
        version="0.0.1",
        category="general",
        tags=[],
        platforms=["linux", "macos", "windows"],
        tools=[],
        safety="safe",
        body_markdown=body,
        examples=_extract_examples(body),
        source_path=path,
    )


# ---------------------------------------------------------------------------
# Claude Code / Agent Skill frontmatter → Skill (format 4)
# ---------------------------------------------------------------------------


def _from_claude_fm(fm: dict[str, Any], body: str, path: Path) -> Skill:
    """Parse a Claude Code (Agent Skill) ``SKILL.md``.

    Claude skills use just ``name`` + ``description`` (and optionally
    ``allowed-tools``/``license``). We map them onto NAVIG's ``Skill`` so a skill
    authored for Claude Code runs unchanged in NAVIG — ``allowed-tools`` →
    ``tools``, defaulting to a safe, cross-platform, user-invocable skill.
    """
    folder_slug = _slug(path.parent.name)

    def _list(key: str) -> list[str]:
        val = fm.get(key, [])
        if isinstance(val, list):
            return [str(v) for v in val]
        if isinstance(val, str):
            return [v.strip() for v in val.split(",") if v.strip()]
        return []

    name = str(fm.get("name") or path.parent.name)
    return Skill(
        id=_slug(name) or folder_slug,
        name=name,
        version=str(fm.get("version", "1.0.0")),
        category=str(fm.get("category", "general")),
        tags=_list("tags") or _list("keywords"),
        platforms=_list("platforms") or ["linux", "macos", "windows"],
        tools=_list("allowed-tools") or _list("tools"),
        safety=str(fm.get("safety", "safe")),
        body_markdown=body,
        examples=_extract_examples(body),
        source_path=path,
        description=str(fm.get("description", "")),
        user_invocable=bool(fm.get("user_invocable", True)),
    )


# ---------------------------------------------------------------------------
# Public: parse a single SKILL.md file
# ---------------------------------------------------------------------------


def parse_skill_file(path: Path) -> Skill | None:
    """Parse a SKILL.md file into a ``Skill``.  Returns None on unrecoverable parse error."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("skills.loader: cannot read {}: {}", path, exc)
        return None

    text, unwrapped = _unwrap_fenced_frontmatter(text)
    if unwrapped:
        logger.warning(
            "skills.loader: {} wraps its frontmatter in a code fence -- unwrapped it, but "
            "the file should begin with `---`; other loaders will discard every field",
            path,
        )

    fm, body = _load_frontmatter(text)

    # --- Security: validate install spec before accepting the skill ---
    if fm and isinstance(fm.get("install"), dict):
        try:
            _validate_install_spec(fm["install"])
        except SkillSecurityError as sec_err:
            logger.warning("skills.loader: rejecting {} — {}", path, sec_err)
            return None

    if not fm:
        return _from_plain_md(body, path)

    # Distinguish formats by their marker fields. NAVIG-native first, then
    # legacy, then Claude Code (name + description, optionally allowed-tools).
    is_full = any(k in fm for k in ("id", "tags", "platforms", "tools", "safety"))
    is_legacy = any(k in fm for k in ("navig-commands", "risk-level", "risk_level"))
    is_claude = ("allowed-tools" in fm) or ("name" in fm and "description" in fm)

    if is_full:
        return _from_full_fm(fm, body, path)
    if is_legacy:
        return _from_legacy_fm(fm, body, path)
    if is_claude:
        return _from_claude_fm(fm, body, path)

    # Has frontmatter but unknown shape — attempt full, fall back to legacy
    try:
        return _from_full_fm(fm, body, path)
    except Exception:
        return _from_legacy_fm(fm, body, path)


# ---------------------------------------------------------------------------
# Public: discover skill directories
# ---------------------------------------------------------------------------


def get_skill_dirs() -> list[Path]:
    """Return all skill directory roots to scan, deduped and validated.

    Looks in:
    - navig package built-in skills (store + packages)
    - workspace ``navig-hub/skill-library`` and ``navig-hub/skills``
    - project-local ``.navig/skills``
    """
    candidates: list[Path] = []

    # Platform roots (builtin store, user store, packages)
    try:
        from navig.platform.paths import (
            builtin_store_dir,
            packages_dir,
            store_dir,
        )

        for root_fn in (builtin_store_dir, store_dir):
            try:
                d = root_fn() / "skills"
                if d.exists():
                    candidates.append(d)
                # Blocks emit a generated SKILL.md shim beside BLOCK.md — scanning
                # the blocks root makes installed blocks discoverable as skills.
                b = root_fn() / "blocks"
                if b.exists():
                    candidates.append(b)
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical
        for root_fn in (packages_dir,):
            try:
                root = root_fn()
                if root.exists():
                    for pkg in root.iterdir():
                        s = pkg / "skills"
                        if s.is_dir():
                            candidates.append(s)
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical
    except ImportError:
        pass  # optional dependency not installed; feature disabled

    # Walk up from this file to find workspace root
    here = Path(__file__).resolve()
    for _ in range(6):  # up to 6 levels
        here = here.parent
        community = here / "navig-hub"
        if community.exists():
            for sub in ("skill-library", "skills"):
                d = community / sub
                if d.exists():
                    candidates.append(d)
            break

    # Project/space-local skills — walk up to the nearest .navig/ (active workshop)
    try:
        from navig.platform.paths import project_root

        root = project_root()
        if root is not None:
            local_skills = root / ".navig" / "skills"
            if local_skills.exists():
                candidates.append(local_skills)
            local_blocks = root / ".navig" / "blocks"
            if local_blocks.exists():
                candidates.append(local_blocks)  # block shims discoverable as skills
    except Exception:  # noqa: BLE001
        pass  # best-effort; failure is non-critical

    # Installed plugins/packages — a CC/NAVIG plugin's `skills/` dir (the plugin
    # host discovers packages under ~/.navig/plugins). SKILL.md is the shared
    # format, so a Claude Code plugin's skills load unchanged.
    try:
        from navig.plugins.package import plugin_capability_dirs

        # Both plugin install shapes: package-format (~/.navig/plugins) AND pip
        # entry-point plugins that bundle skills/ inside their Python package.
        candidates.extend(plugin_capability_dirs("skills"))
    except Exception:  # noqa: BLE001
        pass  # best-effort; plugin host optional

    # External agents' skills — navig as a federated hub. SKILL.md is the shared
    # format (Format-4 parser handles Claude Code), so foreign skills "just work".
    try:
        home = Path.home()
        for ext in (
            home / ".claude" / "skills",
            home / ".hermes" / "skills",
        ):
            if ext.exists():
                candidates.append(ext)
    except Exception:  # noqa: BLE001
        pass  # best-effort; Claude/Hermes may not be installed

    # Deduplicate while preserving order
    seen: set[Path] = set()
    unique: list[Path] = []
    for p in candidates:
        resolved = p.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(p)

    return unique


# ---------------------------------------------------------------------------
# Public: load all skills
# ---------------------------------------------------------------------------


def load_all_skills(dirs: list[Path] | None = None) -> list[Skill]:
    """Scan ``dirs`` (or auto-discover) and return all parsed ``Skill`` objects.

    Deduplicates by ``(id, source_path.resolve())``.
    """
    if dirs is None:
        dirs = get_skill_dirs()

    skills: list[Skill] = []
    seen_files: set[Path] = set()
    seen_ids: set[str] = set()

    for d in dirs:
        for skill_file in sorted(d.rglob("SKILL.md")):
            resolved = skill_file.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)

            skill = parse_skill_file(skill_file)
            if skill is None:
                continue

            # If id collision, suffix with a hash of the file path to keep both. It must be
            # a STABLE hash: the builtin `hash()` is salted per process (PYTHONHASHSEED),
            # so the suffixed id — the key `/api/deck/skills/{id}` URLs are built from —
            # changed on every daemon restart and every saved link to it 404'd.
            if skill.id in seen_ids:
                suffix = hashlib.sha1(str(resolved).encode("utf-8")).hexdigest()[:6]
                skill = Skill(
                    **{**skill.__dict__, "id": f"{skill.id}-{suffix}"}  # type: ignore[arg-type]
                )
            seen_ids.add(skill.id)
            skills.append(skill)

    logger.debug("skills.loader: loaded {} skills from {} dir(s)", len(skills), len(dirs))
    return skills


# ---------------------------------------------------------------------------
# Convenience: index by id
# ---------------------------------------------------------------------------


def skills_by_id(skills: list[Skill] | None = None) -> dict[str, Skill]:
    """Return {skill.id: skill} mapping."""
    if skills is None:
        skills = load_all_skills()
    return {s.id: s for s in skills}
