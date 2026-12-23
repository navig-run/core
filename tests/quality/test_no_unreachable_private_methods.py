"""A handler nothing calls is a feature nobody has.

`_handle_audio_file_message` drew a complete Telegram action card — Transcribe ·
Identify · Info · Dismiss — with the `audmsg:` callbacks implemented on the other side,
and **nothing ever invoked it**. Every .mp3 and .wav a user sent landed on the generic
"can't read files through Telegram yet" ack instead, for as long as the code existed.
Its own test rebuilt the button rows inline rather than calling it, so it stayed green
while dead (#993 wired it, #1002 finished it).

Nothing in the build could see that. `check_module_attrs.py` catches the opposite shape —
a call to a function that does not exist — and an unreferenced *definition* raises no
warning in any linter the gate runs, because it is perfectly valid Python.

So: every private method — and every module-level private function, which is how the
route modules define their handlers — must be referenced somewhere,
or be listed below with a reason. The listing is the point — "unwired" is then a decision
someone made, not a thing nobody noticed.

What counts as a reference is the whole guard, and it took three tries to get right:

1. `.name(` plus `"name"` — reported 25, of which **7 were `@property` forwarders** read
   as `self._NL_X`. A bare attribute read matches neither pattern, so acting on that list
   would have deleted live code.
2. Any word anywhere in the file text — no false positives, but it counts **comments**,
   and `_handle_audio_file_message` was named in exactly one ("Populated in
   _handle_audio_file_message …"). Deleting its call left the guard GREEN: it would not
   have caught the bug it exists for.
3. The AST, counting **attribute reads and string literals only**. Comments do not appear
   in an AST at all, docstrings are skipped, and both real ways to reach a METHOD survive:
   `self._foo` / `Cls._foo` (which includes a bare `@property` read), and
   `handler="_handle_start"` in the slash registry.

   ⚠ Counting `ast.Name` and `ast.FunctionDef` too — as this did at first — lets an
   unrelated module-level `def` of the SAME NAME anywhere in `core/navig` mask a dead
   method. Measured across the gateway package: exactly one was hidden that way,
   `TelegramChannel._handle_settings_menu`, a superseded copy of the live `/settings`
   handler. A bare name is never a reference to a method, so dropping those two node
   types is strictly sharper — it removed no legitimate reference (measured: zero other
   entries changed state).

Teeth: remove the call `#993` added and this fails, naming
`telegram_voice.py TelegramVoiceMixin._handle_audio_file_message`. Version 2 passed that
same mutation, which is why the text scan is not good enough.

Names reached only through a constructed `getattr` are exempt by pattern (see
CONSTRUCTED); anything else unreferenced must be listed in KNOWN_UNWIRED with a reason.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

import pytest

# Pinned to one of TWO xdist lanes (needs `--dist loadgroup`, which the gate passes):
# this guard parses the whole tree, and eight workers each holding a whole-tree AST
# at the same moment is what crashes workers on a shared box and fakes a red gate.
# Lane assignment is declared in tests/quality/test_heavy_tree_guards_are_pinned.py.
pytestmark = [pytest.mark.xdist_group("whole_tree_ast_1"), pytest.mark.timeout(300)]

CORE = Path(__file__).resolve().parents[2] / "navig"
REPO = Path(__file__).resolve().parents[3]


def _plugin_roots() -> list[Path]:
    """Every first-party plugin package, discovered rather than listed.

    `plugins/navig-*` plus `private/harbor` — the paid one, which lives outside
    `plugins/` and has been missed by address-based scans before. A checkout without
    `private/` simply contributes nothing.
    """
    roots = sorted(p for p in (REPO / "plugins").glob("navig-*") if p.is_dir())
    harbor = REPO / "private" / "harbor"
    if harbor.is_dir():
        roots.append(harbor)
    return roots


# core/navig plus every plugin. A plugin is scanned because the class this guard exists
# for — a complete handler nothing calls — is no less likely there; core is in the
# REFERENCE corpus because a plugin subclasses a core base and CORE calls the override
# (`store/base.py` → `self._migrate(...)`). Measured with the plugin alone as the corpus,
# six framework hooks looked dead; with core included, zero do.
SCANNED_ROOTS = [CORE, *_plugin_roots()]
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Names reached ONLY through a constructed lookup, which no scan of any kind can see.
# Two such idioms exist in core/navig, and both are load-bearing:
#   telegram.py   getattr(self, f"_handle_{_sys_cmd}_cmd", None)
#   store/base.py getattr(self, f"_migrate_v{v}_to_v{v + 1}")  ← the schema migrations.
# The second matters: a v1 database really is upgraded by a method nothing names, and
# "cleaning up" one would silently strand old data on an old schema.
CONSTRUCTED = re.compile(r"^(_handle_\w+_cmd|_migrate_v\d+_to_v\d+)$")

# Private methods that are genuinely unreferenced today, each with the reason it is
# acceptable. An entry here is a decision; delete it the moment the method is wired or
# removed. A stale entry is caught by test_no_stale_exemptions below.
KNOWN_UNWIRED: dict[str, str] = {
    # Deliberately dormant and documented as such in the source: the live dispatcher is
    # in TelegramChannel, and `test_slash_dispatch_parity` pins the two in step so the
    # day someone wires this one it cannot already have diverged.
    "_build_slash_handlers": "deliberately unwired; parity pinned by test_slash_dispatch_parity",
    # Telegram Bot API verbs implemented ahead of a caller. Harmless and cheap to keep:
    # each is a thin wrapper over _api_call whose absence would be re-added verbatim.
    "_pin_message": "Bot API wrapper kept ahead of a caller",
    "_unpin_message": "Bot API wrapper kept ahead of a caller",
    "_answer_inline_query": "Bot API wrapper kept ahead of a caller",
    # Module-level helpers nothing calls today, found once the scan covered module-level
    # private functions. Each is a small, self-contained formatter; wiring or deleting one
    # is a product call for its owning module, not for this guard.
    "_format_bridge_status": "Bridge Grid status line, localized; no /bridge caller yet",
    "_floor_title": "localized habit floor title; the card still reads FLOOR_TITLE directly",
    "_media_line": "approval-card media summary line; the card builds its own today",
    # Reaction Intelligence, retired on purpose: `_process_update` now does
    # `if update.get("message_reaction"): return` with "replaced by reply keywords
    # (see navig.telegram.reply_actions)". The module's own header asserted both
    # integration points as fact long after they were removed — corrected there.
    "_on_message_reaction": "reactions retired as an action trigger; see reply_actions",
    "_record_bot_reply": "reactions retired as an action trigger; see reply_actions",
    # Reachable-looking helpers with no caller. Left in place rather than deleted
    # because each is small, correct, and the surrounding feature is still evolving.
    "_send_smart_reply": "checklist smart-reply path not surfaced",
    "_edit_checklist_task": "checklist edit path not yet surfaced",
    "_handle_tier_override": "tier override not surfaced as a command",
    "_handle_persona": "persona command not surfaced",
    "_send_md_with_fallback": "exercised by tests only",
    "_handle_models_reset": "exercised by tests only",
    "_invalidate_forum_cache": "exercised by tests only",
    # ── outside the gateway ────────────────────────────────────────────────────
    # Each of these is unreferenced AND undecorated across all of core/navig. None is a
    # bug on its own; every one was read before being listed.
    "_redact_sensitive_data": (
        "documented public alias for _redact, which IS called on both write paths — "
        "secrets are redacted; only the alias is spare"
    ),
    "_embed_chunks": "superseded by _process_embedding_batch, which the live indexer uses",
    "_load_sync": "sync variant of the soul loader; the async path is the one in use",
    "_attach_labels": "self-heal PR labelling never surfaced",
    "_run_navig": "tray helper for launching a CLI command; no menu item calls it",
    "_deep_merge": "template merge helper with no caller",
    "_write_script": "BaseStore multi-statement helper; every store uses _write/_execute",
    # ── masked by a same-named method on another class (per-family references) ──
    # Keyed `Class._name` so the exemption covers this one definition, not the live
    # same-named methods that hid it.
    "PlanExtractor._extract_plan": (
        "wrapper around extract() with no caller; the legacy agent has its own _extract_plan"
    ),
    # Surfaced by the family-scoping above: the value-only cache reader lost its last
    # caller when resolve_detail switched to _cached_entry (it needs the entry's version
    # metadata too), and what kept it alive until now was navig_voice's same-named FIELD
    # (`self._cached` in resolve.py) counted under the bare-name tally — a field, not a
    # reference to this method. Kept as the value-only counterpart of _store_cache;
    # listed rather than deleted because no caller is planned and none is dynamic.
    "FederationClient._cached": (
        "value-only wrapper over _cached_entry; resolve_detail switched to the entry for "
        "its version metadata and no other caller exists"
    ),
    # ── static/class helpers ───────────────────────────────────────────────────
    # Hidden until `@staticmethod` / `@classmethod` stopped counting as a registration
    # (see NON_REGISTERING). Each was read and has no caller anywhere in the tree.
    "_has_cjk": "CJK filter helper on the legacy conversational agent; no caller",
    "_strip_cjk": "CJK filter helper on the legacy conversational agent; no caller",
    "_call_worker_model": "sync worker-model call meant for asyncio.to_thread; no caller",
    "_fmt_provider": "provider display-name normaliser with no caller left",
    "_normalize_md": "Telegram Markdown V1 converter with no caller left",
    "_workspace_file_cache": "accessor for the module-level workspace file cache; no caller",
    "_matches_cron": "five-field cron matcher on CronParser with no caller",
    "_build_pr_body": "self-heal PR body builder, the finished half of an unsurfaced flow",
}

# ── module-level private functions ──────────────────────────────────────────────
# Hidden until module-level `_name` functions joined the scan (2026-10-25). Each has no
# bare-name load, import, attribute read or string literal in core/navig or the plugins;
# the split is `git grep -w` over the test trees. Wire, delete, or keep them listed.
_TESTS_ONLY = "module-level helper exercised or patched only by tests"
_NO_CALLER = "module-level helper with no caller anywhere in the tree"
KNOWN_UNWIRED.update(
    dict.fromkeys((
        "_get_tunnel_manager", "_get_remote_operations", "_get_ai_assistant",  # cli shims
        "_redact_dict", "_daemon_pid_file", "_daemon_state_file", "_tunnels_file",
        "_check_port", "_check_pid_alive", "_count_yaml_files", "_mask_token",
        "_has_llm_modes_config", "_call_legacy", "_resolve_audio_file_params",
        "_get_interceptor", "_pathspec_covers", "_update_sidecar",  # landed after this list
    ), _TESTS_ONLY)
    | dict.fromkeys((
        "_expand_reg_sz", "_schema_fingerprint", "_run_gh", "_run_ai_chat", "_valid_modes",
        "_print_success", "_source_link", "_escape_markdown_v2", "_read_text", "_normcase",
        "_create_watchdog_watcher", "_extract_access_token", "_is_space", "_catalog_stats",
        "_auto_approve", "_minute", "_rows_by_title", "_telegram_text", "_telegram_file",
        "_ribbon", "_days_since", "_folder_meta",
    ), _NO_CALLER)
)


def _is_test_file(path: Path) -> bool:
    """Tests are excluded from BOTH the scan and the reference corpus.

    "It has tests" is not evidence anything runs it — #1014 found eleven dead endpoint
    handlers kept alive-looking by 17 test call sites. Counting a test as a reference
    would hide exactly the class this guard exists to catch.
    """
    posix = path.as_posix()
    return "/tests/" in posix or "/test/" in posix or path.name.startswith("test_")


def _scanned_files() -> list[Path]:
    out: list[Path] = []
    for root in SCANNED_ROOTS:
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts or _is_test_file(path):
                continue
            out.append(path)
    return out


def _display_path(path: Path) -> str:
    """Repo-relative where possible, so a failure names something greppable."""
    try:
        return path.relative_to(REPO).as_posix()
    except ValueError:
        return path.name


def _base_name(node: ast.AST) -> str | None:
    """``Base`` / ``mod.Base`` / ``Base[T]`` -> ``"Base"``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _base_name(node.value)
    return None


def _is_self_receiver(node: ast.AST) -> bool:
    """``self._x`` / ``cls._x`` / ``super()._x`` -- a reference whose class we know."""
    if isinstance(node, ast.Name) and node.id in ("self", "cls"):
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "super"
    )


def _grafted_classes(tree: ast.Module) -> set[str]:
    """Module classes that a module-level ``setattr(Cls, ...)`` grafts methods onto.

    ``TelegramChannel`` gets its mixins' methods this way (``_MIXIN_BINDINGS`` in
    telegram.py), not through its bases, so a ``self._x`` in a mixin really does reach
    a method the channel defines.
    """
    local = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
    return {
        node.args[0].id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "setattr"
        and node.args
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id in local
    }


@lru_cache(maxsize=1)
def _references() -> tuple[Counter, dict[str, set[str]], dict[str, str], Counter]:
    """(global counts, name -> classes that self-reference it, class -> family id,
    bare-name loads and imports -- how a module-level FUNCTION is reached).

    ⚠ A bare-name tally let ANY class's ``self._handle_message`` keep EVERY
    ``_handle_message`` alive: ``NavigGateway._handle_message`` had no caller, masked by
    ``ChannelRouter``'s and ``ears.py``'s own same-named methods. A reference through
    ``self`` / ``cls`` / ``super()`` now counts only inside the referencing class's
    FAMILY -- the classes joined to it by an in-tree base, or by a module-level
    ``setattr`` graft. Joining is by bare class name, so two same-named classes share a
    family: that can only hide a finding, never invent one. Any other receiver
    (``obj._x``) and every string literal stay global, as before.
    """
    counts: Counter = Counter()
    scoped: dict[str, set[str]] = {}
    edges: dict[str, set[str]] = {}
    # Kept APART from ``counts``: a bare name never reaches a method (counting
    # ``ast.Name`` let an unrelated module-level ``def`` of the same name mask one),
    # but it is the only way a module-level function is called or imported.
    names: Counter = Counter()

    def join(a: str, b: str) -> None:
        edges.setdefault(a, set()).add(b)
        edges.setdefault(b, set()).add(a)

    for path in _scanned_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:  # pragma: no cover
            continue
        grafted = _grafted_classes(tree)
        if grafted:
            imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                        for a in n.names}
            for target in grafted:
                for name in imported:
                    join(target, name)
        owner: dict[int, str] = {}
        for cls in ast.walk(tree):
            if not isinstance(cls, ast.ClassDef):
                continue
            for base in cls.bases:
                name = _base_name(base)
                if name:
                    join(cls.name, name)
            for node in ast.walk(cls):
                owner[id(node)] = cls.name  # a nested class walks later and wins
        docstrings = set()
        for node in ast.walk(tree):
            body = getattr(node, "body", None)
            if isinstance(body, list) and body and isinstance(body[0], ast.Expr):
                value = body[0].value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    docstrings.add(id(value))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                cls_name = owner.get(id(node))
                if cls_name is not None and _is_self_receiver(node.value):
                    scoped.setdefault(node.attr, set()).add(cls_name)  # self._foo
                else:
                    counts[node.attr] += 1               # Cls._foo / obj._foo
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
                and WORD.fullmatch(node.value)
            ):
                counts[node.value] += 1                  # handler="_handle_start"
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                names[node.id] += 1                      # _shutdown(gw)
            elif isinstance(node, ast.alias):
                names[node.name.rsplit(".", 1)[-1]] += 1  # from .core import _shutdown

    family: dict[str, str] = {}
    for start in edges:
        if start in family:
            continue
        family[start] = start
        stack = [start]
        while stack:
            for nxt in edges[stack.pop()]:
                if nxt not in family:
                    family[nxt] = start
                    stack.append(nxt)
    return counts, scoped, family, names


def _identifier_counts() -> Counter:
    """Every identifier the live package REFERENCES other than through ``self``/``cls``/
    ``super()`` (those are scoped to a class family -- see ``_references``, which
    computes both in one parse of the tree).

    ⚠ This walks the AST rather than the text, and the difference is the whole guard.
    A first version tallied words with a regex, so a name mentioned in a COMMENT counted
    as a reference — and `_handle_audio_file_message`, the dead handler this exists for,
    was named in exactly one comment ("Populated in _handle_audio_file_message …").
    Deleting its call left the guard green. Comments do not appear in an AST at all.

    Docstrings are excluded for the same reason. String *literals* are kept, because a
    registry entry (`handler="_handle_start"`) is a real reference — the one form a
    call-only scan would miss.
    """
    return _references()[0]


# The `class` of a module-level function row.
MODULE = "<module>"


# Decorators that only change how a method BINDS or caches -- none of them hands the
# method to anything, so a method carrying only these still needs a caller.
# `@staticmethod` / `@classmethod` exempted every dead static helper outright.
NON_REGISTERING = {
    "staticmethod", "classmethod", "abstractmethod", "override",
    "wraps", "cache", "lru_cache",
}


def _decorator_name(dec: ast.expr) -> str:
    target = dec.func if isinstance(dec, ast.Call) else dec
    return target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")


def _registers(decorators: list[ast.expr]) -> bool:
    """True when any decorator may register the method somewhere this scan cannot follow."""
    return any(_decorator_name(d) not in NON_REGISTERING for d in decorators)


@lru_cache(maxsize=1)
def _definitions() -> tuple[tuple[tuple[str, int, str, str, bool], ...], ...]:
    """``(methods, functions)`` rows, from ONE parse of every scanned module."""
    methods: list[tuple[str, int, str, str, bool]] = []
    functions: list[tuple[str, int, str, str, bool]] = []
    for path in _scanned_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:  # pragma: no cover - a parse failure is another test's job
            continue
        rel = _display_path(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = item.name
                    if name.startswith("_") and not name.startswith("__"):
                        methods.append((rel, item.lineno, node.name, name,
                                        _registers(item.decorator_list)))
        for item in tree.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = item.name
                if name.startswith("_") and not name.startswith("__"):
                    functions.append((rel, item.lineno, MODULE, name,
                                      _registers(item.decorator_list)))
    return tuple(methods), tuple(functions)


def _private_methods() -> tuple[tuple[str, int, str, str, bool], ...]:
    """(file, line, class, name, registers) for every private method in the scan.

    Cached via ``_definitions``: several tests need it and the scan parses every module.
    """
    return _definitions()[0]


def _private_functions() -> tuple[tuple[str, int, str, str, bool], ...]:
    """Module-level private functions, as rows whose class is ``MODULE``.

    Route handlers such as ``gateway/routes/core.py::_shutdown`` are module-level
    factories, not methods: a scan of ``ClassDef`` bodies alone never saw them, so a
    dropped registration left the guard green.
    """
    return _definitions()[1]


def _unreferenced() -> list[tuple[str, int, str, str, bool]]:
    """Unreferenced AND undecorated.

    ⚠ A DECORATOR is a registration this scan cannot follow. `@on(Button.Pressed, "#id")`
    hands the method to Textual, `@property` turns it into an attribute read on an object
    whose type we do not know, `@app.route` gives it to a router. Measured across
    core/navig: **69** private methods are unreferenced-but-decorated, 40 of them Textual
    button handlers in `tui/screens/`. Every one is live, and calling them dead would have
    made this guard useless outside the gateway — the packages it most needed to cover.
    Binding-only decorators (NON_REGISTERING: `@staticmethod`, `@classmethod`, ...) do not
    exempt: they register nothing, and exempting them hid eight dead helpers.
    """
    counts, scoped, family, names = _references()

    def reached_by_its_family(cls: str, name: str) -> bool:
        mine = family.get(cls, cls)
        return any(family.get(c, c) == mine for c in scoped.get(name, ()))

    def referenced(cls: str, name: str) -> bool:
        if cls == MODULE:  # a bare name or import reaches a module-level FUNCTION
            return counts[name] > 0 or names[name] > 0
        return counts[name] > 0 or reached_by_its_family(cls, name)

    return [
        row for row in (*_private_methods(), *_private_functions())
        if not CONSTRUCTED.match(row[3])
        and not row[4]
        and not referenced(row[2], row[3])
    ]


def _exempt(cls: str, name: str) -> bool:
    """A KNOWN_UNWIRED key is a bare name, or ``Class._name`` for one definition only."""
    return name in KNOWN_UNWIRED or f"{cls}.{name}" in KNOWN_UNWIRED


def test_the_scanner_actually_reads_the_package():
    """Anti-vacuity. A scanner that finds nothing makes every assertion below pass."""
    methods = _private_methods()
    assert len(methods) > 1900, f"only {len(methods)} private methods parsed — the scan is broken"
    names = {m[3] for m in methods}
    assert "_handle_audio_file_message" in names, "the method this guard exists for is missing"


def test_the_plugins_are_actually_scanned():
    """A global method count can stay healthy while the plugin roots contribute nothing.

    "Zero findings in plugins" is only meaningful if plugin files were read at all — so
    assert per-root coverage, not just a total. `private/harbor` is included when present
    because a paid plugin outside `plugins/` has been missed by address-based scans before.
    """
    scanned = {f for f, _line, _cls, _name, _dec in _private_methods()}
    plugin_files = [f for f in scanned if f.startswith("plugins/") or f.startswith("private/")]
    assert len(plugin_files) >= 20, (
        f"only {len(plugin_files)} plugin files contributed methods — the plugin roots are "
        "not being read, so a clean result there means nothing"
    )
    roots = {f.split("/")[1] for f in plugin_files if f.startswith("plugins/")}
    assert len(roots) >= 8, f"only {len(roots)} plugin packages scanned: {sorted(roots)}"


def test_tests_are_not_treated_as_production_references():
    """A method called only by its own test must still count as unreferenced.

    #1014: eleven dead endpoint handlers looked maintained because 17 test call sites
    drove them. If a test counted as a reference, this guard would have been blind to
    precisely the thing it exists for.
    """
    scanned = {f for f, _line, _cls, _name, _dec in _private_methods()}
    assert not [f for f in scanned if "/tests/" in f or f.split("/")[-1].startswith("test_")], (
        "test files leaked into the scan"
    )


def test_a_wired_handler_is_not_flagged():
    """The other half of anti-vacuity: the scanner must be able to tell wired from not.

    `_handle_audio_file_message` is the exact method that WAS dead and is now called, so
    a guard that still flagged it would be measuring nothing.
    """
    flagged = {row[3] for row in _unreferenced()}
    assert "_handle_audio_file_message" not in flagged
    assert "_transcribe_voice_message" not in flagged


def test_every_private_channel_method_is_reachable_or_listed():
    surprises = [row for row in _unreferenced() if not _exempt(row[2], row[3])]
    # Unpacks FIVE — rows carry the is-decorated flag since the decorator rule landed.
    # This line only runs when there IS a finding, so it never executed and crashed with
    # "too many values to unpack" the first time the guard actually caught something: it
    # reported a ValueError instead of naming the dead method. An error path that only
    # runs on failure is an error path nobody has run.
    detail = "\n".join(f"    {f}:{line}  {cls}.{name}" for f, line, cls, name, _dec in surprises)
    assert not surprises, (
        "these private methods are referenced by nothing in core/navig or the plugins — "
        "a handler nothing calls is a feature nobody has. Wire it, delete it, or add it to "
        f"KNOWN_UNWIRED with the reason:\n{detail}"
    )


def test_no_stale_exemptions():
    """An entry that is now wired (or gone) is a note describing a world that moved on."""
    unreferenced = {row[3] for row in _unreferenced()}
    unreferenced |= {f"{row[2]}.{row[3]}" for row in _unreferenced()}
    rows = (*_private_methods(), *_private_functions())
    defined = {row[3] for row in rows} | {f"{row[2]}.{row[3]}" for row in rows}
    for name, reason in KNOWN_UNWIRED.items():
        assert name in defined, f"KNOWN_UNWIRED lists '{name}', which no longer exists — drop it"
        assert name in unreferenced, (
            f"KNOWN_UNWIRED lists '{name}', but something references it now — drop the entry"
        )
        assert len(reason) > 15, f"KNOWN_UNWIRED['{name}'] needs a real reason"


def test_a_same_named_method_on_another_class_does_not_keep_one_alive(tmp_path, monkeypatch):
    """Teeth for per-family references, on a fixture corpus.

    ``Router`` calls its own ``_handle``; ``Gateway._handle`` has no caller. A bare-name
    tally counted Router's call for both. The graft case pins the other direction: a
    mixin's ``self._ping`` reaches the method the channel it is grafted onto defines.
    """
    import sys

    module = sys.modules[__name__]
    (tmp_path / "router.py").write_text(
        "class Router:\n"
        "    def run(self):\n"
        "        return self._handle()\n"
        "    def _handle(self):\n"
        "        return 1\n"
        "class Gateway:\n"
        "    def _handle(self):\n"
        "        return 2\n",
        encoding="utf-8",
    )
    (tmp_path / "mixin.py").write_text(
        "class PingMixin:\n"
        "    def go(self):\n"
        "        return self._ping()\n",
        encoding="utf-8",
    )
    (tmp_path / "channel.py").write_text(
        "from mixin import PingMixin\n"
        "class Channel:\n"
        "    def _ping(self):\n"
        "        return 3\n"
        "setattr(Channel, 'go', PingMixin.go)\n",
        encoding="utf-8",
    )
    files = sorted(tmp_path.glob("*.py"))
    caches = (_references, _definitions)
    monkeypatch.setattr(module, "_scanned_files", lambda: files)
    for cached in caches:
        cached.cache_clear()
    try:
        flagged = {(row[2], row[3]) for row in _unreferenced()}
    finally:
        for cached in caches:
            cached.cache_clear()
    assert ("Gateway", "_handle") in flagged, "a same-named call on another class hid it"
    assert ("Router", "_handle") not in flagged
    assert ("Channel", "_ping") not in flagged, "a grafted mixin's self-call was not followed"


def _decorators(src: str) -> list[ast.expr]:
    return ast.parse(src).body[0].body[0].decorator_list


def test_binding_decorators_do_not_exempt_a_method():
    """`@staticmethod` hands the method to nothing: a dead static helper must be flagged."""
    for dec in ("@staticmethod", "@classmethod", "@functools.lru_cache(maxsize=8)"):
        src = f"class C:\n    {dec}\n    def _helper(x):\n        return x\n"
        assert not _registers(_decorators(src)), dec


def test_registering_decorators_still_exempt_a_method():
    for dec in ('@on(Button.Pressed, "#ok")', "@property", '@app.route("/x")'):
        src = f"class C:\n    {dec}\n    def _handler(self):\n        pass\n"
        assert _registers(_decorators(src)), dec


def test_a_module_level_route_handler_needs_its_registration(tmp_path, monkeypatch):
    """Teeth for module-level functions: drop `_shutdown`'s route and it is unreferenced."""
    import sys as _sys

    # Real tree first, while `_scanned_files` still points at it: the route factories
    # this scan exists for must be in the corpus at all.
    assert "core/navig/gateway/routes/core.py" in {
        row[0] for row in _private_functions() if row[3] == "_shutdown"
    }, "module-level route handlers are not being scanned"

    module = _sys.modules[__name__]
    routes = tmp_path / "routes.py"
    routes.write_text(
        "def _shutdown(gw):\n"
        "    async def h(request): pass\n"
        "    return h\n",
        encoding="utf-8",
    )
    files = sorted(tmp_path.glob("*.py"))
    caches = (_references, _definitions)
    monkeypatch.setattr(module, "_scanned_files", lambda: files)
    for cached in caches:
        cached.cache_clear()
    try:
        dead = {(row[2], row[3]) for row in _unreferenced()}
        assert (MODULE, "_shutdown") in dead, "a never-loaded route factory is not flagged"

        routes.write_text(
            routes.read_text(encoding="utf-8")
            + "def register(app, gw):\n"
            "    app.router.add_post('/shutdown', _shutdown(gw))\n",
            encoding="utf-8",
        )
        for cached in caches:
            cached.cache_clear()
        live = {(row[2], row[3]) for row in _unreferenced()}
        assert (MODULE, "_shutdown") not in live, "the bare-name load was not counted"
    finally:
        for cached in caches:
            cached.cache_clear()
