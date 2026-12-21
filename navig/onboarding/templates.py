"""Business templates — declarative configuration recipes for guided setup.

A template (``navig/onboarding/templates/*.yaml``) lists capabilities NAVIG already
has. Each item names what proves it is available (``requires``) and the one typed
operation that sets it up (``op``); :mod:`navig.onboarding.plan` judges availability
against the real install and applies the operations. A template never carries a
command, a script or a path — only an ``op.type`` from :data:`OP_TYPES`, so a template
(or a model's suggestion of one) can never make NAVIG run something arbitrary.

Loading validates every file. A malformed template is reported by :func:`load_all`
(``errors``) and left out — it is never half-applied.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

TEMPLATE_DIR = Path(__file__).parent / "templates"

#: The operations a template item may ask for. Implemented in navig.onboarding.plan.
OP_TYPES = frozenset({
    "planner.categories",
    "plugin.enable",
    "notify.quiet_hours",
    "check.connection",
    "check.hosts",
})

#: Requirement kinds and the names this build can judge.
REQUIREMENT_KINDS = {
    "core": frozenset({"planner", "notify", "hosts"}),
    "connection": frozenset({"telegram"}),
    "plugin": None,  # any plugin id; judged against the plugin host
}

FIRST_SUCCESS_KINDS = frozenset({"private_reminder", "shared_task", "draft_intervention", "host_health"})

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class TemplateError(ValueError):
    """A template file does not match the schema."""


@dataclass(frozen=True)
class Requirement:
    kind: str   # core | plugin | connection
    name: str


@dataclass(frozen=True)
class TemplateItem:
    id: str
    title: str
    purpose: str
    benefit: str
    data_access: str
    permissions: tuple[str, ...]
    cost: str
    optional: bool
    requires: tuple[Requirement, ...]
    op_type: str
    op_args: dict[str, Any]


@dataclass(frozen=True)
class Template:
    id: str
    version: int
    title: str
    summary: str
    industries: tuple[str, ...]
    items: tuple[TemplateItem, ...]
    first_success: dict[str, Any] = field(default_factory=dict)

    def item(self, item_id: str) -> TemplateItem | None:
        return next((i for i in self.items if i.id == item_id), None)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "title": self.title,
            "summary": self.summary,
            "first_success": dict(self.first_success),
            "items": [
                {
                    "id": i.id, "title": i.title, "purpose": i.purpose, "benefit": i.benefit,
                    "data_access": i.data_access, "permissions": list(i.permissions),
                    "cost": i.cost, "optional": i.optional,
                    "requires": [{"kind": r.kind, "name": r.name} for r in i.requires],
                    "op": i.op_type,
                }
                for i in self.items
            ],
        }


def _str(d: dict, key: str, where: str, *, required: bool = True, limit: int = 400) -> str:
    v = d.get(key, "")
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise TemplateError(f"{where}: '{key}' must be text")
    v = v.strip()
    if required and not v:
        raise TemplateError(f"{where}: '{key}' is required")
    if len(v) > limit:
        raise TemplateError(f"{where}: '{key}' is longer than {limit} characters")
    return v


def _requirement(raw: Any, where: str) -> Requirement:
    if not isinstance(raw, dict) or len(raw) != 1:
        raise TemplateError(f"{where}: a requirement is one {{kind: name}} pair")
    (kind, name), = raw.items()
    if kind not in REQUIREMENT_KINDS:
        raise TemplateError(f"{where}: unknown requirement kind '{kind}'")
    if not isinstance(name, str) or not name.strip():
        raise TemplateError(f"{where}: requirement '{kind}' needs a name")
    allowed = REQUIREMENT_KINDS[kind]
    if allowed is not None and name not in allowed:
        raise TemplateError(f"{where}: this build cannot judge {kind} '{name}'")
    return Requirement(kind=kind, name=name.strip())


def parse_template(data: Any, *, source: str = "<template>") -> Template:
    """Validate one template document. Raises :class:`TemplateError`."""
    if not isinstance(data, dict):
        raise TemplateError(f"{source}: a template is a mapping")
    tid = _str(data, "id", source, limit=64)
    if not _ID_RE.match(tid):
        raise TemplateError(f"{source}: id '{tid}' must be lowercase letters, digits and dashes")
    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise TemplateError(f"{source}: version must be a positive integer")
    items_raw = data.get("items")
    if not isinstance(items_raw, list) or not items_raw:
        raise TemplateError(f"{source}: items must be a non-empty list")
    items: list[TemplateItem] = []
    seen: set[str] = set()
    for n, raw in enumerate(items_raw):
        where = f"{source} item {n + 1}"
        if not isinstance(raw, dict):
            raise TemplateError(f"{where}: an item is a mapping")
        iid = _str(raw, "id", where, limit=64)
        if not _ID_RE.match(iid) or iid in seen:
            raise TemplateError(f"{where}: id '{iid}' is invalid or repeated")
        seen.add(iid)
        op = raw.get("op")
        if not isinstance(op, dict) or op.get("type") not in OP_TYPES:
            raise TemplateError(f"{where}: op.type must be one of {sorted(OP_TYPES)}")
        args = op.get("args") or {}
        if not isinstance(args, dict):
            raise TemplateError(f"{where}: op.args must be a mapping")
        reqs = raw.get("requires") or []
        if not isinstance(reqs, list) or not reqs:
            raise TemplateError(f"{where}: requires must list what proves availability")
        perms = raw.get("permissions") or []
        if not isinstance(perms, list) or not all(isinstance(p, str) for p in perms):
            raise TemplateError(f"{where}: permissions must be a list of names")
        items.append(TemplateItem(
            id=iid,
            title=_str(raw, "title", where, limit=80),
            purpose=_str(raw, "purpose", where),
            benefit=_str(raw, "benefit", where, required=False),
            data_access=_str(raw, "data_access", where, required=False),
            permissions=tuple(perms),
            cost=_str(raw, "cost", where, required=False, limit=80) or "none",
            optional=bool(raw.get("optional", True)),
            requires=tuple(_requirement(r, where) for r in reqs),
            op_type=op["type"],
            op_args=dict(args),
        ))
    fs = data.get("first_success") or {}
    if not isinstance(fs, dict) or fs.get("kind") not in FIRST_SUCCESS_KINDS:
        raise TemplateError(f"{source}: first_success.kind must be one of {sorted(FIRST_SUCCESS_KINDS)}")
    industries = data.get("industries") or []
    if not isinstance(industries, list):
        raise TemplateError(f"{source}: industries must be a list")
    return Template(
        id=tid,
        version=version,
        title=_str(data, "title", source, limit=80),
        summary=_str(data, "summary", source, required=False),
        industries=tuple(str(i).strip().lower() for i in industries if str(i).strip()),
        items=tuple(items),
        first_success=dict(fs),
    )


def load_all(directory: Path | None = None) -> tuple[dict[str, Template], list[str]]:
    """Every valid template by id, and one message per file that failed validation."""
    import yaml  # noqa: PLC0415 — deferred: keep the CLI fast path light

    root = directory or TEMPLATE_DIR
    out: dict[str, Template] = {}
    errors: list[str] = []
    for path in sorted(root.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            tpl = parse_template(data, source=path.name)
        except (OSError, TemplateError, yaml.YAMLError) as exc:
            errors.append(f"{path.name}: {exc}")
            _log.warning("onboarding template skipped: %s: %s", path.name, exc)
            continue
        if tpl.id in out:
            errors.append(f"{path.name}: duplicate template id '{tpl.id}'")
            continue
        out[tpl.id] = tpl
    return out, errors


def get(template_id: str) -> Template | None:
    return load_all()[0].get(template_id)


def suggest(industry: str, goals: list[str] | None = None) -> str | None:
    """The template whose industry words best match *industry* and *goals*, or None.

    Deterministic — works with no AI. Whole-word matches only, so "it" never matches
    "fitness"; the best score wins and a tie goes to no suggestion, not a guess.
    """
    text = " ".join([industry or "", *(goals or [])]).lower()
    if not text.strip():
        return None
    words = set(re.findall(r"[\w-]+", text))
    scores: dict[str, int] = {}
    for tid, tpl in load_all()[0].items():
        score = 0
        for phrase in tpl.industries:
            parts = phrase.split()
            if len(parts) == 1:
                score += parts[0] in words
            else:
                score += phrase in text
        if score:
            scores[tid] = score
    if not scores:
        return None
    best = max(scores.values())
    leaders = [tid for tid, s in scores.items() if s == best]
    return leaders[0] if len(leaders) == 1 else None
