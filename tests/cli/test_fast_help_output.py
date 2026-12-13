from __future__ import annotations

import json
import re

import pytest

from navig.core.click_compat import click_module, is_group, is_option
from navig.main import _fast_help_text

# The click Typer runs on: Typer >= 0.26 vendors it (`typer._click`) and installs no
# `click`, and a separately installed copy is a different class hierarchy anyway.
click = click_module()

pytestmark = pytest.mark.unit


def test_fast_help_has_required_sections():
    text = _fast_help_text("9.9.9")
    for section in (
        "  CORE",
        "  WORKSPACE",
        "  CONNECTIONS",
        "  APPS & SERVICES",
        "  INFRASTRUCTURE",
        "  SECURITY",
        "  MONITORING",
        "  DEVELOPER",
        "  EXAMPLES",
    ):
        assert section in text


def test_fast_help_includes_first_run_commands():
    """A new user's first moves must be on the first screen they see."""
    text = _fast_help_text("9.9.9")
    for command in ("init", "doctor", "space", "host", "vault", "logs", "upgrade"):
        assert f"    {command} " in text


# ---------------------------------------------------------------------------
# The menu is hand-written text, so nothing else would see it rot. On 3.27.0 a fresh
# install printed `navig cert renew` (no such verb), `navig logs api --tail 200` (no
# such verb; --tail means follow) and advertised aliases by features their target
# group never had: `cert` ran `web`, `stats` showed install statistics, `proxy` was an
# SSH tunnel. So every listed name must be a real, non-alias command, and every
# example must resolve — verbs AND flags — through the real Click tree.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def root():
    from typer.main import get_command

    from navig.cli import app
    from navig.cli.registration import _register_external_commands

    _register_external_commands(register_all=True, target_app=app)
    return get_command(app)


def _menu_commands() -> list[str]:
    text = _fast_help_text("9.9.9")
    body = text.split("  EXAMPLES")[0]
    return [m.group(1) for m in re.finditer(r"^ {4}([a-z][a-z-]*) {2,}\S", body, re.M)]


def _examples() -> list[str]:
    tail = _fast_help_text("9.9.9").split("  EXAMPLES", 1)[1]
    return [m.group(1) for m in re.finditer(r"^ {4}navig (.+?) {2,}\S", tail, re.M)]


def _resolve(root, words: list[str]):

    cur = root
    for i, word in enumerate(words):
        if not is_group(cur):
            return cur, words[i:]
        nxt = cur.get_command(click.Context(cur), word)
        if nxt is None:
            return None, words[i:]
        cur = nxt
    return cur, []


def test_menu_parsers_find_entries():
    """A parser that silently finds nothing looks exactly like a clean run."""
    assert len(_menu_commands()) >= 25
    assert len(_examples()) >= 5


@pytest.mark.parametrize("name", _menu_commands())
def test_menu_command_is_real_and_canonical(root, name: str) -> None:

    from navig.cli.registration import _ALIAS_COMMANDS

    assert root.get_command(click.Context(root), name) is not None, (
        f"`navig --help` lists `{name}`, which is not a command"
    )
    assert name not in _ALIAS_COMMANDS, (
        f"`navig --help` lists `{name}`, a compatibility alias — list its target instead, "
        "described by what the target actually does"
    )


@pytest.mark.parametrize("example", _examples())
def test_menu_example_resolves(root, example: str) -> None:
    import shlex


    argv = shlex.split(example)
    flags = [t for t in argv if t.startswith("-")]
    command, tail = _resolve(root, [t for t in argv if not t.startswith("-")])
    assert command is not None, f"example `navig {example}`: `{tail[0]}` is not a command"
    if is_group(command):
        pytest.fail(f"example `navig {example}` stops at a group — `{tail or argv}` is no verb")

    # Name what the words resolved to, so a red on a machine that cannot be inspected
    # (the CI runner) says which object answered instead of only "too many arguments".
    seen = (
        f"resolved to {type(command).__name__} {command.name!r} from "
        f"{getattr(getattr(command, 'callback', None), '__module__', '?')}, "
        f"params={[p.name for p in command.params]}"
    )
    opts: dict[str, click.Parameter] = {}
    for param in command.get_params(click.Context(command)):
        for opt in getattr(param, "opts", []) or []:
            opts[opt] = param
    rejected = [f for f in flags if f not in opts]
    assert not rejected, f"example `navig {example}` passes {rejected}, which it rejects ({seen})"
    # Positional arguments must fit what the command declares — too few as much as too
    # many: `navig host add` (no NAME) exited 2 from this very menu.
    positional = [p for p in command.params if not is_option(p)]
    values = len(tail) - sum(1 for f in flags if not opts[f].is_flag)
    assert values <= sum(p.nargs if p.nargs > 0 else 99 for p in positional), (
        f"example `navig {example}` passes more arguments than the command takes ({seen})"
    )
    required = sum(max(p.nargs, 1) for p in positional if p.required)
    assert values >= required, (
        f"example `navig {example}` omits a required argument {[p.name for p in positional]}"
    )


def test_fast_help_alignment_and_width():
    text = _fast_help_text("9.9.9")
    lines = text.splitlines()

    assert all(len(line) <= 80 for line in lines)

    command_lines = [
        line
        for line in lines
        if re.match(r"^\s{4}[a-z][a-z\-\s&]*\s{2,}\S", line)
        and not line.strip().startswith("navig ")
    ]
    assert command_lines

    desc_columns = []
    for line in command_lines:
        command_block = line[4:17]
        assert len(command_block) == 13
        desc_columns.append(17)

    assert len(set(desc_columns)) == 1


def test_every_fast_help_verb_is_listed_in_the_shipped_manifest():
    """Every verb `navig --help` advertises must appear in `core/generated/commands.json`.

    The banner (`_fast_help_text`) is a hand-written promise; the manifest is the artifact
    `navig help --schema` and the website's /commands page serve. They drift independently:
    the manifest silently rotted before (PR #322 — registered commands absent from it), and a
    verb added to the banner without a regen is advertised by the CLI but invisible in every
    generated listing. The live-registry vs shipped-manifest guard in
    `tests/commands/test_command_registry_export.py` covers the second half of the chain;
    this closes the first: banner -> manifest.

    Exemption: `_HIDDEN_COMMANDS` only (aliases / retired / unlisted). The manifest carries
    ONE canonical path per capability, so `navig cert` rides along as `navig web` rather than
    as a second entry — 11 of the 34 advertised verbs are aliases today. Anything else absent
    from the manifest is the defect.

    Both count floors exist so this cannot pass vacuously: a layout change that stops the
    extraction, or an exemption wide enough to swallow real verbs, fails here.
    """
    from pathlib import Path

    from navig.cli.registration import _HIDDEN_COMMANDS

    advertised = {
        line[4:17].strip()
        for line in _fast_help_text("9.9.9").splitlines()
        if re.match(r"^\s{4}[a-z][a-z\-\s&]*\s{2,}\S", line)
        and not line.strip().startswith("navig ")
    }
    # The banner was trimmed to 27 verbs (proxy/port/cert/firewall/... folded into their
    # canonical groups). The floor only proves the column extraction still works — a
    # layout change makes it parse a handful, not 25.
    assert len(advertised) >= 25, (
        f"expected ~27 verbs from the banner, parsed {len(advertised)}: "
        f"{sorted(advertised)} — the extraction no longer matches _format_cmd's layout"
    )

    manifest = json.loads(
        (Path(__file__).resolve().parents[2] / "generated" / "commands.json").read_text(
            encoding="utf-8"
        )
    )
    listed = {
        row["path"].split()[1]
        for row in manifest["commands"]
        if row["path"].startswith("navig ") and len(row["path"].split()) > 1
    }

    missing = sorted(advertised - _HIDDEN_COMMANDS - listed)
    assert not missing, (
        f"navig --help advertises {missing} but core/generated/commands.json does not list "
        "them — run `npm run regen` and stage core/generated with the change that added them"
    )

    direct = advertised & listed
    assert len(direct) >= 20, (
        f"only {len(direct)} of {len(advertised)} advertised verbs are listed directly; the "
        "alias exemption should cover ~11, not the banner — check _HIDDEN_COMMANDS has not "
        "grown to hide real verbs"
    )


def test_fast_help_status_bar_uses_env(monkeypatch):
    monkeypatch.setenv("NAVIG_ACTIVE_HOST", "staging-01")
    monkeypatch.setenv("NAVIG_PROFILE", "operator")

    text = _fast_help_text("2.4.21")
    assert "NAVIG v2.4.21" in text
    assert "host: staging-01" in text
    assert "profile: operator" in text


def test_external_command_map_includes_server_aliases():
    import navig.cli as cli_mod

    for command_name in (
        "logs",
        "stats",
        "health",
        "cert",
        "key",
        "firewall",
        "dns",
        "port",
        "proxy",
        "env",
        "secret",
        "cron",
        "job",
        "upgrade",
        "plugin",
        "alias",
        "script",
        "config",
        "version",
        "status",
    ):
        assert command_name in cli_mod._EXTERNAL_CMD_MAP or command_name in {
            "upgrade",
            "plugin",
            "config",
            "version",
            "status",
        }


def test_builtin_commands_do_not_include_removed_legacy_names():
    import navig.main as main_mod

    assert "explain" not in main_mod._BUILTIN_COMMANDS
    assert "monitor" not in main_mod._BUILTIN_COMMANDS
    assert "security" not in main_mod._BUILTIN_COMMANDS
    assert "workflow" not in main_mod._BUILTIN_COMMANDS
    assert "template" not in main_mod._BUILTIN_COMMANDS
    assert "hestia" not in main_mod._BUILTIN_COMMANDS


def test_should_skip_plugin_loading_does_not_skip_unknown_when_cache_missing_entry(
    tmp_path,
    monkeypatch,
):
    import navig.main as main_mod

    cache_data = {
        "plugins": {
            "sample-plugin": {
                "name": "sample-plugin",
                "path": str(tmp_path / "plugins" / "sample-plugin"),
            }
        }
    }
    cache_file = tmp_path / "plugins_cache.json"
    cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

    monkeypatch.setattr(main_mod.paths, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(main_mod.paths, "config_dir", lambda: tmp_path)

    should_skip = main_mod._should_skip_plugin_loading(["navig", "brand-new-command"])
    assert should_skip is False


def test_should_skip_plugin_loading_respects_builtin_after_global_flags():
    import navig.main as main_mod

    should_skip = main_mod._should_skip_plugin_loading([
        "navig",
        "--host",
        "prod",
        "host",
        "list",
    ])
    assert should_skip is True


def test_should_skip_plugin_loading_for_plugin_command_after_global_flags():
    """`plugin` management is a builtin external command now (commands/plugin.py
    via _EXTERNAL_CMD_MAP + PluginHost) — it does NOT need legacy discovery, so
    the fast path skips plugin loading for it."""
    import navig.main as main_mod

    should_skip = main_mod._should_skip_plugin_loading([
        "navig",
        "--host",
        "prod",
        "plugin",
        "list",
    ])
    assert should_skip is True


def test_should_skip_plugin_loading_for_help_with_topic():
    import navig.main as main_mod

    should_skip = main_mod._should_skip_plugin_loading(["navig", "help", "host"])
    assert should_skip is True


def test_main_does_not_duplicate_profile_registration(monkeypatch):
    # The code under test sets NAVIG_INVOCATION_CWD directly, so hand the key to monkeypatch or
    # it survives teardown into every later test in this xdist worker.
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", "")
    import navig.cli as cli_mod
    import navig.main as main_mod

    class _DummyApp:
        def __init__(self):
            self.added_names: list[str | None] = []

        def add_typer(self, _sub_app, name=None, hidden=False):
            self.added_names.append(name)

        def __call__(self, *args, **kwargs):  # Typer.__call__ forwards to click main()
            return None

    dummy_app = _DummyApp()

    def _fake_register_external_commands():
        dummy_app.add_typer(object(), name="profile")

    monkeypatch.setattr(main_mod.sys, "argv", ["navig", "profile", "show"])
    monkeypatch.setattr(main_mod, "_normalize_help_compat_args", lambda argv: argv)
    monkeypatch.setattr(main_mod, "_maybe_handle_fast_path", lambda argv: False)
    monkeypatch.setattr(main_mod, "_check_first_run", lambda: None)
    monkeypatch.setattr(main_mod, "_should_skip_plugin_loading", lambda argv: True)

    monkeypatch.setattr("navig.config.set_config_cache_bypass", lambda _value: None)
    monkeypatch.setattr("navig.config.reset_config_manager", lambda: None)

    monkeypatch.setattr(
        "navig.config.get_config_manager",
        lambda: type("_Cfg", (), {"global_config_dir": "."})(),
    )
    monkeypatch.setattr(
        "navig.migrations.workspace_to_spaces.migrate_workspace_to_spaces",
        lambda _path: None,
    )
    monkeypatch.setattr(
        "navig.migrations.workspace_to_spaces.ensure_no_stale_spaces_registration",
        lambda: None,
    )

    monkeypatch.setattr(cli_mod, "app", dummy_app)
    monkeypatch.setattr(cli_mod, "_register_external_commands", _fake_register_external_commands)

    main_mod.main()

    assert dummy_app.added_names.count("profile") == 1
