"""The operator handbook must not acquire NEW commands that do not exist.

`core/docs/user/HANDBOOK.md` calls itself the "Primary Knowledge Base for AI Assistants",
and the global operating doc points agents at it before they touch live infrastructure.
A command named there that does not exist becomes a failed action against a real server.

Measured on 2026-08-07: **232 distinct command paths in the handbook do not resolve** —
whole families (`navig pack`, `template`, `sql`, `workflow`, `ls`, `cat`, `chmod`,
`chown`, `mkdir`, `write-file`, `monitor`, `security`) plus missing verbs under groups
that do exist (`history`, `finance`, `host`, `space`, `portable`, `origin`, `deck`,
`bridge`, `node`, `system`). The handbook documents an older generation of the CLI: not
only different verbs but different FLAGS (`chmod --recursive`, `cat --head 20`), so a
faithful rewrite is a documentation project with a per-command intent decision, not a
mechanical rename. Guessing 232 times would be worse than the debt.

What WAS fixed, because it was verifiable and actively harmful: the handbook stated
"Legacy compatibility: `navig upload …` **still works**" — it does not, and no dispatch
alias layer exists (`_RESOURCE_ALIASES` in cli/middleware.py is the operation-recorder's
classifier, not a dispatcher). Its decision tree also recommended `navig upload` as the
RECOMMENDED path for config files. Both corrected to `navig file add`, which the handbook
itself calls canonical.

This guard is a RATCHET, not a pass: the recorded set may only shrink. A new dead command
fails the build, and an entry that starts resolving must be deleted — so fixing the
handbook is rewarded and the debt cannot quietly be re-added under a different name.

⚠ FLAG CHECKING USES ``cmd.get_params(ctx)``, NEVER ``cmd.params``. Click appends the help
option at PARSE time, so ``.params`` omits it and every documented ``<cmd> --help`` gets
recorded as rejecting a flag it plainly accepts. Seven entries here were false that way
(``app --help``, ``db --help``, ``db list --help``, ``file --help``, ``flow --help``,
``host --help``, ``host monitor show --help``) — all verified runnable — and the same
mistake was in four sibling guards. A debt list that records working commands teaches
people to distrust the whole list.

⚠ WRITING A NEGATIVE NOTE: do not spell a dead command as ``navig <verb>`` in backticks,
even to say it does not exist. This scan cannot tell "run this" from "this is not a thing",
so ``There is no `navig cat`.`` keeps `cat` in the debt forever and reads, to anyone
skimming for a command, exactly like advice. Quote the VERB alone — ``There is no `cat`
verb.`` — which is also what the reader needs. Nine entries were held open this way by the
first draft of the very notes that documented their removal.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
from typer.main import get_command

from navig.core.click_compat import click_module, is_group

# The click TYPER runs on, never a bare `import click` — Typer 0.27 vendors click, and a
# separately installed copy is a different class hierarchy, so `_resolve` would stop at the
# root of every app and every documented flag would read as rejected.
click = click_module()

# Whitespace-separated tokens, with a quoted span kept whole (quotes included).
_TOKEN = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')

# Where a navig command ends on a shell line: a pipe, a redirect, a chain, a comment.
_SHELL = re.compile(r"^(?:\|\|?|&&?|;|\d?>>?(?:&\d)?|<|#.*|\\)$")
_NEGATIVE_NUMBER = re.compile(r"^-\d+(?:\.\d+)?$")

_NOT_A_VERB = re.compile(r'^(?:<|"|\[|\{|\$)')
_BACKTICKED = re.compile(r"`navig ([^`\n]+)`")
_FENCED = re.compile(r"^\s*(?:\$\s*)?navig ([^\n]+)$", re.M)

_DEBT_FILE = Path(__file__).with_name("handbook_known_missing.txt")

# Verb groups that exist on ONE platform only — the same fact the content-refs guard records
# in `test_content_command_refs_resolve.py`: `navig-ahk` registers only on Windows
# (`navig/cli/registration.py:599`), so `navig ahk …` in the docs cannot resolve on a Linux
# runner while the page stays correct on the machine that can run it.
PLATFORM_ONLY_VERBS = {"ahk": "win32"}


def _platform_scoped_out(words: list[str]) -> bool:
    """True when the verb group cannot exist on this platform, by design."""
    platform = PLATFORM_ONLY_VERBS.get(words[0])
    return platform is not None and sys.platform != platform


@pytest.fixture(scope="module")
def root():
    from navig.cli import app
    from navig.cli.registration import _register_external_commands

    _register_external_commands(register_all=True, target_app=app)
    return get_command(app)


def _handbook() -> Path:
    # core/tests/quality/<this file> → core/
    return Path(__file__).resolve().parents[2] / "docs" / "user" / "HANDBOOK.md"


def _parse(raw: str) -> tuple[list[str], list[str]]:
    words, flags, _late = _parse_all(raw)
    return words, flags


def _parse_all(raw: str) -> tuple[list[str], list[str], list[str]]:
    """Command words, the flags before the first argument, and the flags after it.

    The scan used to stop at the first argument — a path, a quoted string, a
    `<placeholder>` — so `navig db restore backup.sql -d myapp_db` was never checked past
    `restore`. Measured 2026-12-19: 328 references carry a flag after an argument, and six
    of them named a flag the command does not have.
    """
    words: list[str] = []
    flags: list[str] = []
    late: list[str] = []
    seen_flag = False
    argument = False
    for token in _TOKEN.findall(raw):
        if token == "--" or _SHELL.match(token):
            # `--` ends navig's options: what follows belongs to the CHILD command of a
            # passthrough verb (`navig vault run -e X=… -- psql -U app`). A shell operator
            # or a trailing comment ends the navig command itself.
            break
        if token[0] in "\"'":
            # A quoted argument is one token, whatever it contains: the `-X` and `-d`
            # inside `navig run --b64 "curl -X POST -d …"` are curl's, not navig's.
            argument = argument or not seen_flag
            continue
        if token.startswith("-") and not _NEGATIVE_NUMBER.match(token):
            seen_flag = True
            if "[" in token or "]" in token or "|" in token:
                continue  # synopsis notation (`[--json]`, `--a|--b`), not a typed flag
            (late if argument else flags).append(token.split("=", 1)[0])
        elif argument:
            continue
        elif seen_flag:
            continue  # a flag's VALUE, not a subcommand
        elif _NOT_A_VERB.match(token) or not re.fullmatch(r"[a-z][a-z0-9-]*", token):
            argument = True
        else:
            words.append(token)
        if token.endswith(";"):
            break  # `navig docker restart app; navig docker logs app -n 20`
    return words, flags, late


def _is_passthrough(command) -> bool:
    """A command that hands the rest of its line to a child (`navig script run x --input f`)."""
    settings = getattr(command, "context_settings", None) or {}
    return bool(
        settings.get("ignore_unknown_options")
        or settings.get("allow_extra_args")
        or settings.get("allow_interspersed_args") is False
    )


def _resolve(root, words: list[str]):
    cur = root
    for i, word in enumerate(words):
        if not is_group(cur):
            return cur, []
        nxt = cur.get_command(click.Context(cur), word)
        if nxt is None:
            # A group that reads an unknown word as an argument says so (`navig quick
            # <name>` runs the action): resolve to the command that receives it, so its
            # flags are still checked.
            free = getattr(cur, "free_name_command", None)
            if free:
                return cur.get_command(click.Context(cur), free), []
            return None, words[i:]
        cur = nxt
    return cur, []


def _help_pages() -> list[Path]:
    """The guides `navig help <topic>` prints — shipped inside the package."""
    return sorted((Path(__file__).resolve().parents[2] / "navig" / "help").glob("*.md"))


def _references_in(text: str) -> list[str]:
    raws = [m.group(1) for m in _BACKTICKED.finditer(text)]
    raws += [m.group(1) for m in _FENCED.finditer(text)]
    return raws


def _references() -> list[str]:
    """Every `navig …` reference the handbook makes, inline or in a code block."""
    return _references_in(_handbook().read_text(encoding="utf-8", errors="replace"))


def _unresolvable(root) -> set[str]:
    """Command paths in the handbook that the real CLI cannot run."""
    return _unresolvable_among(root, _references())


def _unresolvable_among(root, raws: list[str]) -> set[str]:
    out: set[str] = set()
    for raw in raws:
        words, flags, late = _parse_all(raw)
        if not words:
            continue
        if _platform_scoped_out(words):
            continue
        command, _tail = _resolve(root, words)
        if command is None:
            out.add(" ".join(words))
            continue
        if not _is_passthrough(command):
            flags = [*flags, *late]
        accepted: set[str] = set()
        for param in command.get_params(click.Context(command)):
            accepted.update(getattr(param, "opts", []) or [])
            # The "off" half of an `--on/--off` switch lives in secondary_opts; reading
            # only `opts` reported every documented `--off`/`--no-x` as nonexistent.
            accepted.update(getattr(param, "secondary_opts", []) or [])
        rejected = sorted(set(flags) - accepted)
        if rejected:
            out.add(" ".join(words) + " " + " ".join(rejected))
    return out


def _recorded() -> set[str]:
    return {
        line.strip()
        for line in _DEBT_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }


def test_the_handbook_and_debt_file_are_both_present():
    """A guard over a missing file, or an empty debt list, would pass vacuously."""
    assert _handbook().exists(), "HANDBOOK.md moved — update this guard"
    assert _DEBT_FILE.exists(), "the debt file moved — update this guard"
    # The floor is on what the guard SCANS, not on the debt: a floor on the debt list has to
    # be lowered every time the debt is paid down (105 → 90 → 40 → 0, SE-106), and would forbid
    # reaching zero. A regex that stopped matching is what makes this guard vacuous.
    assert len(_references()) > 2000, (
        "the handbook scan found implausibly few `navig …` references — the patterns no "
        "longer match the document"
    )


def test_no_new_unresolvable_command_in_the_handbook(root) -> None:
    new = sorted(_unresolvable(root) - _recorded())
    assert not new, (
        "the handbook gained command(s) the CLI cannot run:\n  "
        + "\n  ".join(new)
        + f"\n\nEither use a real command, or (if it is genuinely planned) add it to "
        f"{_DEBT_FILE.name} with a reason in the commit message."
    )


def test_recorded_entries_that_now_resolve_must_be_removed(root) -> None:
    """The ratchet. Without this the list would drift into an amnesty that never shrinks,
    and a command deleted from the handbook would keep its exemption forever — free cover
    for re-adding it later."""
    still_bad = _unresolvable(root)
    stale = sorted(entry for entry in _recorded() if entry not in still_bad)
    assert not stale, (
        f"{len(stale)} recorded entr(ies) no longer appear as broken — delete them from "
        f"{_DEBT_FILE.name} so the ratchet keeps its teeth:\n  " + "\n  ".join(stale[:20])
    )


def test_the_in_app_help_pages_name_only_real_commands(root) -> None:
    """`navig help <topic>` prints these pages; nothing compared them with the CLI.

    Measured 2026-12-19 over 50 pages and 517 references: 22 dead ones in 13 pages —
    `--json` on eight commands that do not take it, `mcp config`, `scaffold list`,
    `cron add --name/--schedule/--command` (the arguments are positional), and a whole
    page built on `navig quick <name>`, which answered "No such command".
    """
    pages = _help_pages()
    assert len(pages) >= 40, "the help pages moved — update this guard"
    dead: list[str] = []
    seen = 0
    for page in pages:
        raws = _references_in(page.read_text(encoding="utf-8", errors="replace"))
        seen += len(raws)
        dead += [f"{page.name}: navig {ref}" for ref in sorted(_unresolvable_among(root, raws))]
    assert seen > 300, f"only {seen} references found in the help pages"
    assert not dead, (
        "the in-app help names command(s) the CLI cannot run:\n  " + "\n  ".join(dead)
    )


def _user_guides() -> list[Path]:
    """The other guides shipped beside the handbook in `core/docs/user/`."""
    return sorted(p for p in _handbook().parent.glob("*.md") if p.name != _handbook().name)


def test_the_user_guides_name_only_real_commands(root) -> None:
    """The handbook's ten neighbours had no check at all.

    Measured 2026-12-19: 374 references, 16 dead in six guides — `backup export
    --hosts-only`, `backup import --dry-run`, `daemon start`, `tunnel stop`, the flat
    `monitor` and `hestia` names, and `host edit`, which two guides relied on and which
    existed as a function no command reached.
    """
    guides = _user_guides()
    assert len(guides) >= 8, "the user guides moved — update this guard"
    dead: list[str] = []
    seen = 0
    for guide in guides:
        raws = _references_in(guide.read_text(encoding="utf-8", errors="replace"))
        seen += len(raws)
        dead += [f"{guide.name}: navig {ref}" for ref in sorted(_unresolvable_among(root, raws))]
    assert seen > 250, f"only {seen} references found in the user guides"
    assert not dead, (
        "a user guide names command(s) the CLI cannot run:\n  " + "\n  ".join(dead)
    )


# Documents under `core/docs/` that name commands of an earlier CLI on purpose, or that are
# recorded as out of date. Each carries a banner saying so. An entry must keep failing: a
# document that becomes clean has to leave this list, so the list cannot turn into cover.
_LEGACY_DOCS = {
    "upgrade-roadmap.md": "a roadmap of renames: the old names are its subject",
    "dev/MIGRATION_GUIDE.md": "the v1 → v2 config migration, written with that era's commands",
}


def _core_docs() -> list[Path]:
    """Every markdown file under `core/docs/` outside `user/`, which has its own tests."""
    docs = _handbook().parents[1]
    return sorted(p for p in docs.rglob("*.md") if "user" not in p.relative_to(docs).parts)


def test_the_rest_of_core_docs_names_only_real_commands(root) -> None:
    """`core/docs/` is mirrored to the public repository; only `user/` was ever checked.

    Measured 2026-12-19: 3,512 references in the tree, 52 dead in seven files — a feature
    guide built on the retired `workflow` group (it is `flow`), `service upgrade`, and a
    782-line production deployment guide written for commands that never shipped (since
    rewritten against `navig service install`, and checked here like any other page).
    """
    docs = _handbook().parents[1]
    files = _core_docs()
    assert len(files) >= 20, "core/docs moved — update this guard"
    dead: list[str] = []
    legacy_dead: dict[str, int] = {}
    seen = 0
    for doc in files:
        rel = doc.relative_to(docs).as_posix()
        raws = _references_in(doc.read_text(encoding="utf-8", errors="replace"))
        seen += len(raws)
        bad = sorted(_unresolvable_among(root, raws))
        if rel in _LEGACY_DOCS:
            legacy_dead[rel] = len(bad)
        else:
            dead += [f"{rel}: navig {ref}" for ref in bad]
    assert seen > 500, f"only {seen} references found under core/docs"
    assert not dead, "core/docs names command(s) the CLI cannot run:\n  " + "\n  ".join(dead)
    missing = sorted(set(_LEGACY_DOCS) - set(legacy_dead))
    assert not missing, f"listed as legacy but gone — remove from _LEGACY_DOCS: {missing}"
    clean = sorted(rel for rel, count in legacy_dead.items() if count == 0)
    assert not clean, f"no longer names a dead command — remove from _LEGACY_DOCS: {clean}"


def test_every_legacy_doc_says_it_is_out_of_date() -> None:
    """An exemption from the check above is only honest if the reader is told."""
    docs = _handbook().parents[1]
    for rel in _LEGACY_DOCS:
        head = (docs / rel).read_text(encoding="utf-8", errors="replace")[:1500].lower()
        assert any(word in head for word in ("out of date", "historical", "roadmap")), (
            f"{rel} is exempt from the command check but does not say so near its top"
        )


def _repo_guides() -> Path:
    """`docs/guides/` at the repository root: instructions an operator follows."""
    return _handbook().parents[3] / "docs" / "guides"


def test_the_repository_guides_name_only_real_commands(root) -> None:
    """`docs/guides/` holds step-by-step guides; nothing compared them with the CLI.

    Measured 2026-12-20: 51 dead references in five guides. The quick-reference handbook
    carried whole sections for command families that do not exist (a Matrix setup wizard,
    `bridge matrix …`, a Telegram seen tracker, mesh config sync, a cloud sync to an
    account service), and the Matrix guide was written around the same wizard.

    The rest of `docs/` is deliberately NOT checked. Design notes, idea documents and
    audits name commands that are planned or retired, and that is their job; a guard
    there would fail every plan. This directory is the one whose pages say "run this".
    """
    guides = _repo_guides()
    if not guides.is_dir():
        pytest.skip("docs/guides is not in this tree (the public core mirror ships core/ only)")
    files = sorted(guides.glob("*.md"))
    assert len(files) >= 5, "docs/guides moved — update this guard"
    dead: list[str] = []
    seen = 0
    for guide in files:
        raws = _references_in(guide.read_text(encoding="utf-8", errors="replace"))
        seen += len(raws)
        dead += [f"{guide.name}: navig {ref}" for ref in sorted(_unresolvable_among(root, raws))]
    assert seen > 150, f"only {seen} references found in docs/guides"
    assert not dead, "a guide names command(s) the CLI cannot run:\n  " + "\n  ".join(dead)
