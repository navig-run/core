"""The deleted-message and block evidence surfaces answer inside Telegram.

The feature shipped as ``navig telegram deletions …`` / ``navig telegram blocked …``
first, which put the answer behind a shell the operator does not use while reading
Telegram.  These four registry entries are the in-conversation door: they carry no
handler, only a CLI template, so ``_match_cli_command`` builds the command and
``_handle_cli_command`` returns its card.

Nothing here re-tests the CLI (it has its own suite): these tests pin the wiring —
command names Telegram accepts, a template that survives the no-argument path, and
the help/alias coverage the dispatchers rely on.
"""

from __future__ import annotations

import re

import pytest

from navig.gateway.channels import telegram_commands as tc

COMMANDS = ("deleted", "sweep", "blocked", "blockcheck")


def _registry() -> dict[str, tc.SlashCommandEntry]:
    return {entry.command: entry for entry in tc._iter_unique_registry()}


def test_entries_are_cli_backed_and_visible() -> None:
    registry = _registry()
    for name in COMMANDS:
        entry = registry[name]
        assert entry.visible, f"/{name} would never be advertised"
        assert entry.category == "messaging", f"/{name} belongs with the conversation tools"
        assert entry.cli_template, f"/{name} must run the CLI, not reimplement it"
        assert "{args}" in entry.cli_template
        assert entry.default_args, f"/{name} bare must still do something"


def test_names_are_strings_telegram_accepts() -> None:
    for name in COMMANDS:
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name), name


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/deleted", "telegram deletions deleted --limit 6"),
        ("/deleted 20", "telegram deletions deleted --limit 20"),
        ("/sweep", "telegram deletions scan --days 7 --limit-chats 120"),
        ("/sweep 30", "telegram deletions scan --days 30 --limit-chats 120"),
        ("/blocked", "telegram blocked ledger --limit 6"),
        ("/blockcheck", "telegram blocked scan --limit 50"),
        ("/blocked@navig_bot", "telegram blocked ledger --limit 6"),
    ],
)
def test_a_slash_command_became_a_pinned_cli_line(text: str, expected: str) -> None:
    assert tc.TelegramCommandsMixin._match_cli_command(object(), text) == expected  # type: ignore[arg-type]


def test_plain_wording_reaches_the_same_commands() -> None:
    aliases = tc.TelegramCommandsMixin._nl_phrase_aliases()
    for name, phrase in (
        ("deleted", "what was deleted"),
        ("sweep", "check for deletions"),
        ("blocked", "who blocked me"),
        ("blockcheck", "check who blocked me"),
    ):
        assert phrase in aliases.get(name, ()), f"{phrase!r} must resolve to /{name}"


def test_each_command_sits_in_exactly_one_help_category() -> None:
    placements: list[str] = []
    for cat in tc._HELP_CATEGORIES:
        placements.extend(cat.commands or [])
        for sub in cat.subcategories or []:
            placements.extend(sub.commands)
    for name in COMMANDS:
        assert placements.count(name) == 1, f"/{name} appears {placements.count(name)} times"


class _Recorder:
    """A channel stand-in that records setMyCommands payloads."""

    allowed_users = {900000001}

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def _api_call(self, method: str, payload: dict) -> dict:
        self.calls.append({"method": method, "payload": payload})
        return {"ok": True}


@pytest.mark.asyncio
async def test_the_owner_dm_gets_the_priority_commands_when_the_list_is_full() -> None:
    channel = _Recorder()
    full = [{"command": f"c{i}", "description": "x"} for i in range(100)]
    full += [{"command": name, "description": "own account"} for name in COMMANDS]

    await tc.TelegramCommandsMixin._register_owner_commands(channel, full)  # type: ignore[arg-type]

    assert len(channel.calls) == 1
    payload = channel.calls[0]["payload"]
    assert channel.calls[0]["method"] == "setMyCommands"
    assert payload["scope"] == {"type": "chat", "chat_id": 900000001}
    assert len(payload["commands"]) == tc.MAX_BOT_COMMANDS
    names = [c["command"] for c in payload["commands"]]
    assert names[:4] == list(COMMANDS), "the own-account commands lead the owner's list"


@pytest.mark.asyncio
async def test_a_short_list_needs_no_second_registration() -> None:
    channel = _Recorder()
    await tc.TelegramCommandsMixin._register_owner_commands(  # type: ignore[arg-type]
        channel, [{"command": "deleted", "description": "x"}]
    )
    assert channel.calls == []
