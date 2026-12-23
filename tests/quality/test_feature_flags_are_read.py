"""A feature flag that nothing reads is a feature that cannot run.

The shape
---------
A module computes an availability flag and never consults it::

    try:
        from navig.gateway.channels.telegram_checklist import TelegramChecklistMixin
        HAS_CHECKLIST = True
    except ImportError:
        HAS_CHECKLIST = False

    # ... and nothing, anywhere, ever reads HAS_CHECKLIST

Nothing fails. The import succeeds, the flag is correct, and the feature it guards is simply
never entered. Ruff cannot see it either: F841 is for unused *locals*, and these are module
scope. The sibling flag two lines up (``HAS_INLINE``) IS read, which is what makes the pattern
look deliberate on a skim.

What it hid
-----------
``HAS_CHECKLIST`` and ``HAS_FORUM`` (both wired since) -- features whose toggles the Deck rendered
(``gateway/deck/routes/social.py``), with ``checklist_enabled`` defaulting to **True**, so the
operator sees them switched on. Their mixins have **zero** methods reachable from
``TelegramChannel`` and their entry points (``_send_smart_reply``, ``_try_send_checklist``,
``_get_thread_for_command``) have **zero call sites anywhere in the tree**. 31 tests pass for
them, because those tests construct the mixin directly.

The ratio
---------
Three flags matched repo-wide when this was written; two were real. The third is in
``_ALLOWED`` with its reason. A flag that is genuinely a compatibility constant reads that way
in the source -- it is assigned a literal, not computed from an import probe.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "navig"

_SUFFIXES = ("_AVAILABLE", "_ENABLED")

#: Assigned-and-never-read on purpose. An entry is a claim that nothing GATES on it.
_ALLOWED = {
    "HAS_PARAMIKO": (
        "a hardcoded `True` kept for backward compatibility, not an availability probe -- "
        "the real check is `_get_paramiko()` at the call site. Nothing in core, plugins, "
        "private or tests reads it; it exists so an old external import does not break."
    ),
}


def _is_flag(name: str) -> bool:
    return name.isupper() and (name.startswith("HAS_") or name.endswith(_SUFFIXES))


def _module_name(f: Path) -> str:
    parts = list(f.relative_to(ROOT.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve_from(node: ast.ImportFrom, mod: str, is_pkg: bool) -> str:
    """The absolute module a ``from ... import`` names, relative levels resolved."""
    if not node.level:
        return node.module or ""
    base = mod.split(".") if is_pkg else mod.split(".")[:-1]
    base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
    return ".".join([*base, node.module] if node.module else base)


def _scan() -> tuple[dict[tuple[str, str], str], set[tuple[str, str]], int]:
    """({(module, flag): 'file:line'}, (module, name) pairs read, files scanned).

    Keyed by DEFINING MODULE, not by bare name: ``HTTPX_AVAILABLE`` is assigned in many
    independent modules, and a read of one must not mark every other one as live. A read is
    a load of the name inside its own module, a ``from <module> import FLAG`` (a re-export
    counts — someone else may consult it), or ``<module>.FLAG`` through an ``import``
    alias. An attribute read whose receiver cannot be resolved still counts for every
    module defining that name: unresolvable is not proof of dead.
    """
    assigned: dict[tuple[str, str], str] = {}
    read: set[tuple[str, str]] = set()
    star: list[tuple[str, str]] = []  # (importer, imported) for `from m import *`
    loose_attrs: set[str] = set()
    files = 0
    for f in sorted(ROOT.rglob("*.py")):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8", errors="replace"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        files += 1
        rel = f.relative_to(ROOT.parent).as_posix()
        mod = _module_name(f)
        aliases: dict[str, str] = {}  # local name -> module, from `import a.b as c`
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    aliases[a.asname or a.name] = a.name
            elif isinstance(node, ast.ImportFrom):
                src = _resolve_from(node, mod, f.name == "__init__.py")
                for a in node.names:
                    if a.name == "*":
                        star.append((mod, src))
                    else:
                        read.add((src, a.name))
                        aliases[a.asname or a.name] = f"{src}.{a.name}"
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                read.add((mod, node.id))
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                if not _is_flag(node.attr):
                    continue
                recv = ast.unparse(node.value)
                head, _, rest = recv.partition(".")
                if head in aliases:
                    read.add((".".join(p for p in (aliases[head], rest) if p), node.attr))
                else:
                    loose_attrs.add(node.attr)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name) and _is_flag(t.id):
                        assigned.setdefault((mod, t.id), f"{rel}:{node.lineno}")
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if _is_flag(node.target.id):
                    assigned.setdefault((mod, node.target.id), f"{rel}:{node.lineno}")
    for m, n in assigned:
        if n in loose_attrs:
            read.add((m, n))
    for importer, src in star:  # `from src import *` then reading the name in importer
        for m, n in assigned:
            if m == src and (importer, n) in read:
                read.add((m, n))
    return assigned, read, files


def test_the_scan_actually_reads_the_tree() -> None:
    """Anti-vacuity, as a presence: a scan that found nothing reports nothing."""
    assigned, _, files = _scan()
    assert files >= 400, f"only {files} files parsed under {ROOT} — the walk is mis-rooted"
    assert len(assigned) >= 10, (
        f"only {len(assigned)} feature flags found — the pattern match is broken"
    )


def test_every_feature_flag_is_read_somewhere() -> None:
    assigned, read, _ = _scan()
    dead = {k: w for k, w in assigned.items() if k not in read and k[1] not in _ALLOWED}
    detail = "\n".join(f"    {n:22} {w}" for (_, n), w in sorted(dead.items()))
    assert not dead, (
        "these flags are computed and never read, so whatever they gate cannot run:\n"
        + detail
        + "\n\nEither consult the flag where the feature should enter, or delete it. "
        "If it is a compatibility constant rather than a gate, add it to _ALLOWED "
        "with the reason."
    )


def test_the_allowlist_does_not_rot() -> None:
    """An entry that starts being read, or stops existing, must leave the list."""
    assigned, read, _ = _scan()
    for name in _ALLOWED:
        keys = [k for k in assigned if k[1] == name]
        assert keys, f"{name} no longer exists — drop it from _ALLOWED"
        assert not any(k in read for k in keys), (
            f"{name} is read now, so it is an ordinary flag — drop it from _ALLOWED"
        )
        assert _ALLOWED[name].strip(), f"{name} has no reason recorded"


def test_a_read_in_one_module_does_not_keep_another_alive(tmp_path, monkeypatch) -> None:
    """Teeth: two modules define the same flag name and only one reads its own."""
    pkg = tmp_path / "navig"
    (pkg / "sub").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "sub" / "__init__.py").write_text("", encoding="utf-8")
    probe = "try:\n    import httpx\n    HTTPX_AVAILABLE = True\nexcept ImportError:\n    HTTPX_AVAILABLE = False\n"
    (pkg / "live.py").write_text(probe + "if HTTPX_AVAILABLE:\n    pass\n", encoding="utf-8")
    (pkg / "dead.py").write_text(probe, encoding="utf-8")
    (pkg / "sub" / "imported.py").write_text(probe, encoding="utf-8")
    (pkg / "sub" / "attr.py").write_text(probe, encoding="utf-8")
    (pkg / "sub" / "user.py").write_text(
        "from .imported import HTTPX_AVAILABLE\n"
        "import navig.sub.attr as a\n"
        "x = a.HTTPX_AVAILABLE\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(globals(), "ROOT", pkg)
    assigned, read, _ = _scan()
    dead = sorted(m for (m, _n) in assigned if (m, _n) not in read)
    assert dead == ["navig.dead"], dead
