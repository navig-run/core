"""A parameterised slash command must never silently lose its argument.

There are two places that turn a `_SLASH_REGISTRY` entry into a handler call:
the live dispatcher in ``TelegramChannel`` and ``_build_slash_handlers``. The
live one forwards ``text`` (the raw ``/lang Russian``); the other one did not,
so every handler that reads its argument from ``text`` would have received ``""``
and behaved as though the user had sent the command bare — ``/lang Russian``
would report the current language instead of setting it, with no error anywhere.

That second dispatcher is currently unwired, which is exactly why it drifted.
These tests pin the contract so it cannot drift again, and so a *new*
parameterised command can't be added against a dispatcher that drops its input.
"""

from __future__ import annotations

import inspect

import pytest

from navig.gateway.channels import telegram_commands as tc

pytestmark = pytest.mark.integration

def _parameterised_commands() -> list[tuple[str, str]]:
    """Every registry command whose handler reads a user-supplied ``text``.

    DERIVED, never hardcoded. A literal list would have said ``{"lang"}`` — the
    command that happened to prompt this — while **41** handlers actually declare
    `text`: /run, /search, /remindme, /weather, /space, /skill, /trace and the
    rest. Scoping a guard to the example that revealed the bug is how the same
    bug survives one directory over.
    """
    found: list[tuple[str, str]] = []
    for entry in tc._SLASH_REGISTRY:
        if not entry.handler:
            continue
        method = getattr(tc.TelegramCommandsMixin, entry.handler, None)
        if method is None:
            continue
        try:
            params = inspect.signature(method).parameters
        except (ValueError, TypeError):
            continue
        if "text" in params:
            found.append((entry.command, entry.handler))
    return found


#: A discovery that silently returns nothing looks exactly like a clean run, so
#: assert a floor well below the measured 41 rather than trusting the scan.
_MIN_PARAMETERISED = 20


def test_registry_dispatcher_forwards_text():
    """`_build_slash_handlers` must accept and forward `text`."""
    sig = inspect.signature(tc.TelegramCommandsMixin._build_slash_handlers)
    assert "text" in sig.parameters, (
        "a dispatcher that cannot receive `text` hands every parameterised "
        "command an empty argument"
    )

    src = inspect.getsource(tc.TelegramCommandsMixin._build_slash_handlers)
    assert '"text": text' in src, (
        "`text` is accepted but not placed in the handler context — the argument "
        "still never reaches the handler"
    )


def test_the_scan_actually_finds_the_parameterised_commands():
    """Guards the guard: a scan that returns nothing would pass every test below
    while checking absolutely nothing."""
    found = _parameterised_commands()
    assert len(found) >= _MIN_PARAMETERISED, (
        f"only {len(found)} parameterised commands discovered — the scan is broken, "
        "not the registry"
    )
    names = {c for c, _ in found}
    # A few by name, spanning different feature areas, so a scan that silently
    # narrows to one module still fails.
    for expected in ("lang", "run", "search", "remindme"):
        assert expected in names, f"/{expected} reads text but was not discovered"


def _usage_takes_an_argument(usage: str) -> bool:
    """`/lang <language>`, `/search [query]` — a placeholder means an argument."""
    return "<" in usage or "[" in usage


def _handlers_that_drop_their_argument(registry, mixin) -> list[str]:
    """Commands whose usage advertises an argument but whose handler has no `text`.

    The candidates come from the registry's usage hints, NOT from the handler
    signatures — deriving them from signatures that already contain `text` and
    then asserting `text` is there could never fail.
    """
    missing = []
    for entry in registry:
        if not entry.handler or not _usage_takes_an_argument(entry.usage or ""):
            continue
        method = getattr(mixin, entry.handler, None)
        if method is None:
            continue
        if "text" not in inspect.signature(method).parameters:
            missing.append(f"{entry.command} -> {entry.handler}")
    return missing


def test_every_parameterised_handler_can_receive_its_argument():
    """Both dispatchers filter kwargs by signature, so a handler that omits the
    parameter is silently called WITHOUT it rather than raising — the argument
    just vanishes and the command behaves as though it were sent bare."""
    advertised = [
        e for e in tc._SLASH_REGISTRY if e.handler and _usage_takes_an_argument(e.usage or "")
    ]
    assert len(advertised) >= _MIN_PARAMETERISED, (
        f"only {len(advertised)} commands advertise an argument in their usage — "
        "the usage scan is broken, not the registry"
    )
    missing = _handlers_that_drop_their_argument(tc._SLASH_REGISTRY, tc.TelegramCommandsMixin)
    assert not missing, f"handlers that cannot receive their argument: {missing}"


def test_the_argument_check_would_catch_a_handler_without_text():
    """Teeth: a usage hint that promises an argument, on a handler that cannot take
    one, must be reported — and the same handler with `text` must pass."""

    class _Mixin:
        async def _handle_dropper(self, chat_id, user_id):  # noqa: ANN001
            return None

        async def _handle_keeper(self, chat_id, user_id, text=""):  # noqa: ANN001
            return None

    registry = [
        tc.SlashCommandEntry(command="dropper", description="", handler="_handle_dropper",
                             usage="/dropper <thing>"),
        tc.SlashCommandEntry(command="keeper", description="", handler="_handle_keeper",
                             usage="/keeper [thing]"),
        tc.SlashCommandEntry(command="bare", description="", handler="_handle_dropper"),
    ]
    assert _handlers_that_drop_their_argument(registry, _Mixin) == [
        "dropper -> _handle_dropper"
    ]


def test_lang_is_registered_and_visible():
    """An unregistered command falls through to the chat model, which will
    happily invent a confirmation for something it never did."""
    entry = next((e for e in tc._SLASH_REGISTRY if e.command == "lang"), None)
    assert entry is not None
    assert entry.visible, "/lang should appear in the Telegram command list"
    assert entry.usage, "a parameterised command needs a usage hint in /help"
