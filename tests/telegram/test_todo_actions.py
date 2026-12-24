"""The `/todo` card: capture, the buttons, and the gate.

The renderers and the date grammar are tested in `tests/pim`; this is the wiring —
that a tap reaches the store, that the card is re-rendered afterwards, and that
switching the extension off actually stops it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from navig.pim.clock import from_utc_iso, to_local, to_utc_iso
from navig.store.board import BoardStore
from navig.telegram import todo_actions

TZ = timezone(timedelta(hours=2))
NOW = datetime(2026, 9, 4, 15, 0, tzinfo=TZ)  # a Friday afternoon


@pytest.fixture(autouse=True)
def _pin_the_zone(monkeypatch):
    """Render wall-clock times in TZ (UTC+2), not the host's zone (hosted CI is UTC)."""
    from navig.pim import clock

    monkeypatch.setattr(clock, "LOCAL", TZ)


class _Channel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def _api_call(self, method: str, payload: dict[str, Any]) -> dict:
        self.calls.append((method, payload))
        return {"ok": True, "result": {"message_id": 1}}

    @property
    def last_text(self) -> str:
        return str(self.calls[-1][1].get("text", ""))


@pytest.fixture
def store(tmp_path: Path, monkeypatch) -> BoardStore:
    st = BoardStore(tmp_path / "board.db")
    monkeypatch.setattr(todo_actions, "_store", lambda: st)
    monkeypatch.setattr(todo_actions, "local_now", lambda: NOW)
    # No reminder table in these tests — scheduling has its own suite, and reaching a
    # real RuntimeStore here would make every card test depend on it.
    monkeypatch.setattr("navig.pim.reminders._runtime_store", lambda: None)
    # The tapping user (42, see `tap`) is the install's owner; the list is owner-only.
    monkeypatch.setattr("navig.telegram.os_access_actions.owner_chat_id", lambda: 42)
    return st


async def tap(channel: _Channel, payload: str, user_id: int | None = 42) -> str:
    return await todo_actions.handle_callback(channel, payload, 100, 200, user_id)


# ── capture ──────────────────────────────────────────────────────────────────

def test_capture_pulls_the_date_off_the_line(store: BoardStore) -> None:
    todo = todo_actions.capture("Dentist tomorrow 10:30", now=NOW)
    assert todo is not None
    assert todo["title"] == "Dentist"
    due = to_local(from_utc_iso(todo["due_at"]))
    assert due is not None
    assert (due.day, due.hour, due.minute) == (5, 10, 30)


def test_capture_pulls_the_recurrence_off_FIRST(store: BoardStore) -> None:
    """Order matters. "every monday 9:30" has to lose "every monday" before the date
    parser sees it, or the suffix rule matches "monday 9:30" and the recurrence stays
    in the title."""
    todo = todo_actions.capture("Standup every monday 9:30", now=NOW)
    assert todo is not None
    assert todo["title"] == "Standup"
    assert todo["recur"] == "weekly"


def test_capture_with_no_date_lands_in_the_inbox(store: BoardStore) -> None:
    todo = todo_actions.capture("Call the accountant", now=NOW)
    assert todo is not None
    assert todo["due_at"] is None


def test_capture_of_an_empty_line_creates_nothing(store: BoardStore) -> None:
    """`/todo` alone opens the list; it must not create a task called ""."""
    assert todo_actions.capture("   ", now=NOW) is None
    assert store.list_todos() == []


# ── views ────────────────────────────────────────────────────────────────────

def test_the_default_view_shows_everything_open(store: BoardStore) -> None:
    store.create_todo("Loose end")
    store.create_todo("Dentist", due_at=to_utc_iso(NOW + timedelta(hours=3)))
    text, keyboard = todo_actions.build_view("all", now=NOW)

    assert "Dentist" in text and "Loose end" in text
    assert any("td:d:" in b["callback_data"] for row in keyboard["inline_keyboard"] for b in row)


def test_the_inbox_view_shows_only_undated_tasks(store: BoardStore) -> None:
    store.create_todo("Loose end")
    store.create_todo("Dentist", due_at=to_utc_iso(NOW + timedelta(hours=3)))
    text, _ = todo_actions.build_view("inbox", now=NOW)

    assert "Loose end" in text
    assert "Dentist" not in text


def test_the_today_view_includes_OVERDUE(store: BoardStore) -> None:
    """Something late is more "today" than anything else on the list.

    Hiding it because its date has passed is how a task disappears exactly when it
    matters most.
    """
    store.create_todo("Late", due_at=to_utc_iso(NOW - timedelta(days=1)))
    store.create_todo("Next week", due_at=to_utc_iso(NOW + timedelta(days=7)))
    text, _ = todo_actions.build_view("today", now=NOW)

    assert "Late" in text
    assert "Next week" not in text


def test_an_unknown_view_falls_back_to_the_list_rather_than_an_empty_card(store: BoardStore) -> None:
    store.create_todo("Something")
    text, _ = todo_actions.build_view("from-a-future-version", now=NOW)
    assert "Something" in text


# ── the keyboard's size limit ────────────────────────────────────────────────

def test_the_keyboard_is_capped_and_says_what_it_dropped(store: BoardStore) -> None:
    """Telegram rejects an over-large keyboard outright, so an unbounded list would
    fail to render exactly when it has the most in it."""
    for i in range(20):
        store.create_todo(f"Task {i}")
    _, keyboard = todo_actions.build_view("all", now=NOW)

    rows = keyboard["inline_keyboard"]
    # 8 task rows + "… more" + the switcher (two rows of two) + agenda/reminders + add.
    assert len(rows) <= 13
    assert any("more" in b["text"] for row in rows for b in row)


def test_a_long_title_is_truncated_on_its_button_not_in_the_list(store: BoardStore) -> None:
    long_title = "Renew the domain registration before the auto-renew window closes"
    store.create_todo(long_title)
    text, keyboard = todo_actions.build_view("all", now=NOW)

    assert long_title in text, "the row itself must show the whole title"
    button = keyboard["inline_keyboard"][0][0]["text"]
    assert len(button) < len(long_title)


def test_category_buttons_carry_an_ORDINAL_not_the_name(store: BoardStore) -> None:
    """`callback_data` is capped at 64 bytes and a category is free-form text the
    operator invents — any length, any script."""
    store.create_todo("x", category="a-very-long-category-name-someone-could-plausibly-type-out")
    _, keyboard = todo_actions.build_view("cats", now=NOW)

    payloads = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
    for payload in payloads:
        assert len(payload.encode()) <= 64, payload
    assert any(p.startswith("td:c:") for p in payloads)


def test_every_emitted_payload_fits_telegrams_limit(store: BoardStore) -> None:
    todo = store.create_todo("Dentist", due_at=to_utc_iso(NOW + timedelta(days=2)))
    for _, keyboard in (
        todo_actions.build_view("all", now=NOW),
        todo_actions.build_view("cats", now=NOW),
        todo_actions.build_detail(todo["id"], now=NOW),
    ):
        for row in keyboard["inline_keyboard"]:
            for button in row:
                assert len(button["callback_data"].encode()) <= 64, button


# ── the buttons ──────────────────────────────────────────────────────────────

async def test_ticking_a_task_completes_it_and_redraws_the_list(store: BoardStore) -> None:
    todo = store.create_todo("Post the letter")
    channel = _Channel()

    assert await tap(channel, f"td:d:{todo['id']}") == "Done ✓"
    assert store.get_todo(todo["id"])["completed_at"] is not None
    assert channel.calls[-1][0] == "editMessageText"
    assert "Post the letter" not in channel.last_text, "a done task leaves the list"


async def test_ticking_a_RECURRING_task_says_when_it_comes_back(store: BoardStore) -> None:
    """It stays on the list by design, so the toast has to explain why — otherwise
    the operator taps "done" and watches the row refuse to disappear."""
    todo = store.create_todo(
        "Water the plants", due_at=to_utc_iso(NOW + timedelta(hours=4)), recur="daily"
    )
    toast = await tap(_Channel(), f"td:d:{todo['id']}")

    assert toast.startswith("Done · next")
    assert store.get_todo(todo["id"])["completed_at"] is None


async def test_reopening_puts_it_back(store: BoardStore) -> None:
    todo = store.create_todo("Post the letter")
    await tap(_Channel(), f"td:d:{todo['id']}")
    assert await tap(_Channel(), f"td:u:{todo['id']}") == "Reopened"
    assert store.get_todo(todo["id"])["completed_at"] is None


async def test_a_quick_date_schedules_it(store: BoardStore) -> None:
    todo = store.create_todo("Dentist")
    toast = await tap(_Channel(), f"td:s:{todo['id']}:tmrw")

    assert "Sat 5 Sep" in toast
    due = to_local(from_utc_iso(store.get_todo(todo["id"])["due_at"]))
    assert due is not None and due.day == 5


async def test_the_weekend_button_never_means_today(store: BoardStore, monkeypatch) -> None:
    """Tapping "Weekend" ON a Saturday means the coming one, matching "next" everywhere
    else — a button that resolves to five minutes ago is not a scheduling option."""
    saturday = datetime(2026, 9, 5, 15, 0, tzinfo=TZ)
    monkeypatch.setattr(todo_actions, "local_now", lambda: saturday)
    todo = store.create_todo("Dentist")
    await tap(_Channel(), f"td:s:{todo['id']}:wknd")

    due = to_local(from_utc_iso(store.get_todo(todo["id"])["due_at"]))
    assert due is not None and due.day == 12, "a Saturday tap must mean NEXT Saturday"


async def test_clearing_a_date_sends_it_back_to_the_inbox(store: BoardStore) -> None:
    todo = store.create_todo("Dentist", due_at=to_utc_iso(NOW + timedelta(days=2)))
    assert await tap(_Channel(), f"td:s:{todo['id']}:clear") == "Back in the inbox"
    assert store.get_todo(todo["id"])["due_at"] is None


async def test_a_reminder_lead_toggles_both_ways(store: BoardStore) -> None:
    todo = store.create_todo("Dentist", due_at=to_utc_iso(NOW + timedelta(days=3)))

    assert "On:" in await tap(_Channel(), f"td:r:{todo['id']}:1d")
    assert store.get_todo(todo["id"])["remind_before"] == ["1d"]
    assert "Off:" in await tap(_Channel(), f"td:r:{todo['id']}:1d")
    assert store.get_todo(todo["id"])["remind_before"] == []


async def test_recurrence_toggles_off_when_tapped_again(store: BoardStore) -> None:
    todo = store.create_todo("Rent", due_at=to_utc_iso(NOW + timedelta(days=10)))
    assert await tap(_Channel(), f"td:p:{todo['id']}:monthly") == "Repeats monthly"
    assert await tap(_Channel(), f"td:p:{todo['id']}:off") == "Repeat off"
    assert store.get_todo(todo["id"])["recur"] is None


async def test_an_unknown_recurrence_is_refused_rather_than_stored(store: BoardStore) -> None:
    """A payload is remote input; a stored value `advance()` cannot read would make the
    task due forever and re-fire on every poll."""
    todo = store.create_todo("Rent")
    await tap(_Channel(), f"td:p:{todo['id']}:fortnightly")
    assert store.get_todo(todo["id"])["recur"] is None


async def test_deleting_removes_it(store: BoardStore) -> None:
    todo = store.create_todo("Mistake")
    assert await tap(_Channel(), f"td:x:{todo['id']}") == "Deleted"
    assert store.get_todo(todo["id"]) is None


# ── things that have gone away ───────────────────────────────────────────────

@pytest.mark.parametrize("payload", ["td:d:{}", "td:u:{}", "td:o:{}", "td:x:{}", "td:s:{}:tmrw"])
async def test_a_tap_on_a_task_that_no_longer_exists_says_so(store: BoardStore, payload: str) -> None:
    """A stale card is normal — the operator scrolls back to a message from Tuesday.
    Every one of these must answer, not raise into the router's generic failure."""
    assert await tap(_Channel(), payload.format("gone123")) == "That task is gone"


async def test_a_malformed_payload_is_inert(store: BoardStore) -> None:
    assert await tap(_Channel(), "td:from-a-future-version") == ""


async def test_an_exception_inside_the_handler_becomes_a_toast_not_a_raise(
    store: BoardStore, monkeypatch
) -> None:
    """A raise reaches the callback router, which answers generically and leaves the
    card showing state that no longer matches the database."""
    def _boom() -> Any:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(todo_actions, "_store", _boom)
    assert await tap(_Channel(), "td:v:all") == "Something went wrong"


# ── the gate ─────────────────────────────────────────────────────────────────

def test_the_banner_is_empty_while_the_extension_is_on(store: BoardStore, monkeypatch) -> None:
    """It is prepended unconditionally, so it has to be free when the feature is on."""
    monkeypatch.setattr(todo_actions, "extension_is_off", lambda: False)
    assert todo_actions.extension_banner() == ""


def test_the_banner_explains_that_TASKS_are_kept(store: BoardStore, monkeypatch) -> None:
    """Switching it off stops delivery, not scheduling. Left unexplained, "my reminder
    never came" reads as a broken bot rather than a switch the operator flipped."""
    monkeypatch.setattr(todo_actions, "extension_is_off", lambda: True)
    banner = todo_actions.extension_banner()
    assert "/extensions" in banner
    assert "still here" in banner


def test_the_banner_reaches_the_card(store: BoardStore, monkeypatch) -> None:
    monkeypatch.setattr(todo_actions, "extension_is_off", lambda: True)
    store.create_todo("Dentist")
    text, _ = todo_actions.build_view("all", now=NOW)
    assert "Todo extension is off" in text


def test_an_unreadable_gate_does_not_hide_the_list(store: BoardStore, monkeypatch) -> None:
    """Fail-open, like every other extension: a developer's omission must never
    silence the operator's own task list."""
    import navig.gateway.channels.telegram_extensions as tx

    def _raise(_id: str) -> bool:
        raise RuntimeError("config unreadable")

    monkeypatch.setattr(tx, "is_enabled", _raise)
    assert todo_actions.extension_is_off() is False


# ── a suggestion is not a task yet ───────────────────────────────────────────

def test_a_suggestion_row_offers_KEEP_and_NO_not_done(store: BoardStore) -> None:
    """"Done" on something you never agreed to marks it as work you FINISHED.

    That quietly corrupts the record — the list then shows a completed task the
    operator never took on. Keep or no, one tap each, which is what was asked for.
    """
    store.create_todo("Renew the cert", origin="agent", origin_ref="s:CURRENT_PHASE.md:1")
    _, keyboard = todo_actions.build_view("all", now=NOW)

    payloads = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
    assert any(p.startswith("td:ok:") for p in payloads)
    assert any(p.startswith("td:no:") for p in payloads)
    assert not any(p.startswith("td:d:") for p in payloads), "no 'done' on a suggestion"


def test_a_hand_written_row_keeps_the_normal_buttons(store: BoardStore) -> None:
    store.create_todo("Something I typed")
    _, keyboard = todo_actions.build_view("all", now=NOW)
    payloads = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]

    assert any(p.startswith("td:d:") for p in payloads)
    assert not any(p.startswith("td:ok:") for p in payloads)


async def test_keeping_a_suggestion_makes_it_an_ordinary_task(store: BoardStore) -> None:
    ref = "s:CURRENT_PHASE.md:1"
    todo = store.create_todo("Renew the cert", origin="agent", origin_ref=ref)

    assert await tap(_Channel(), f"td:ok:{todo['id']}") == "Kept"
    kept = store.get_todo(todo["id"])
    assert kept["origin"] == "manual", "the sparkle goes; it is now their task"
    assert kept["completed_at"] is None, "keeping is not completing"
    assert kept["origin_ref"] == ref, (
        "the dedup key must SURVIVE acceptance, or the same source is proposed again "
        "alongside the copy they just accepted"
    )


async def test_dismissing_a_suggestion_says_it_will_not_come_back(store: BoardStore) -> None:
    ref = "s:CURRENT_PHASE.md:1"
    todo = store.create_todo("Renew the cert", origin="agent", origin_ref=ref)

    toast = await tap(_Channel(), f"td:no:{todo['id']}")
    assert "won't come back" in toast
    assert store.get_todo(todo["id"]) is None
    assert store.todo_exists_for_source(ref) is True, "the dismissal is remembered"


@pytest.mark.parametrize("payload", ["td:ok:{}", "td:no:{}"])
async def test_a_stale_suggestion_tap_answers_rather_than_raising(
    store: BoardStore, payload: str
) -> None:
    assert await tap(_Channel(), payload.format("gone123")) == "That task is gone"


# ── categories on capture (the Planner) ─────────────────────────────────────


def test_a_hash_files_the_capture_and_an_unknown_one_is_created(store: BoardStore) -> None:
    todo = todo_actions.capture("Invoice ACME #work friday 9am", now=NOW)
    assert (todo["title"], todo["category"]) == ("Invoice ACME", "work")
    assert todo["due_at"] is not None
    invented = todo_actions.capture("Logo draft #Freelance", now=NOW)
    assert invented["category"] == "freelance"
    assert store.get_category("freelance") is not None


def test_a_quick_capture_offers_one_tap_categories(store: BoardStore) -> None:
    todo = todo_actions.capture("Buy paper", now=NOW)
    text, keyboard = todo_actions.build_added(todo, now=NOW)
    assert "Buy paper" in text
    datas = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
    chips = [d for d in datas if d.startswith("td:k:")]
    assert chips == [f"td:k:{todo['id']}:{i}" for i in range(4)]  # work · project · life · business
    assert all(len(d.encode()) <= 64 for d in datas)


async def test_tapping_a_category_files_it(store: BoardStore) -> None:
    todo = todo_actions.capture("Buy paper", now=NOW)
    channel = _Channel()
    toast = await tap(channel, f"td:k:{todo['id']}:2")  # life
    assert store.get_todo(todo["id"])["category"] == "life"
    assert toast
    assert "td:k:" not in str(channel.calls[-1][1].get("reply_markup"))  # filed: no more chips
    assert await tap(_Channel(), f"td:k:{todo['id']}:99")  # an out-of-range chip answers honestly


def test_a_captured_category_shows_instead_of_the_question(store: BoardStore) -> None:
    todo = todo_actions.capture("Report #project", now=NOW)
    _, keyboard = todo_actions.build_added(todo, now=NOW)
    datas = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
    assert not any(d.startswith("td:k:") for d in datas)


def test_the_list_links_to_the_agenda_and_reminders(store: BoardStore) -> None:
    _, keyboard = todo_actions.build_view("all", now=NOW)
    datas = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
    assert "ag:v" in datas and "rv:v" in datas


# ── the pager and the way out ────────────────────────────────────────────────

def test_the_detail_card_pages_through_the_open_tasks(store: BoardStore) -> None:
    first = todo_actions.capture("Renew the domain", now=NOW)
    todo_actions.capture("Call the accountant", now=NOW)
    assert first is not None
    ids = todo_actions.open_ids(store)
    assert ids[0] == first["id"]

    _card, keyboard = todo_actions.detail_view(first["id"], now=NOW)  # type: ignore[misc]
    rows = keyboard["inline_keyboard"]
    assert [cell["text"] for cell in rows[0]] == ["◀", f"1 / {len(ids)}", "▶"]
    # The first task cannot step back, and the greyed cell answers its own press.
    assert rows[0][0]["disabled"] == {}
    assert rows[0][2]["callback_data"] == f"td:n:{first['id']}"


def test_the_pager_carries_the_card_it_was_drawn_for(store: BoardStore) -> None:
    first = todo_actions.capture("First", now=NOW)
    second = todo_actions.capture("Second", now=NOW)
    assert first and second
    _card, keyboard = todo_actions.detail_view(second["id"], now=NOW)  # type: ignore[misc]
    pager = keyboard["inline_keyboard"][0]
    assert pager[0]["callback_data"] == f"td:b:{second['id']}"
    assert pager[2]["disabled"] == {}


def test_one_task_needs_no_pager(store: BoardStore) -> None:
    only = todo_actions.capture("Only one", now=NOW)
    assert only is not None
    _card, keyboard = todo_actions.detail_view(only["id"], now=NOW)  # type: ignore[misc]
    assert keyboard["inline_keyboard"][0][0]["text"] != "◀"


def test_close_is_the_last_row_and_carries_the_prefix(store: BoardStore) -> None:
    only = todo_actions.capture("Only one", now=NOW)
    assert only is not None
    _card, keyboard = todo_actions.detail_view(only["id"], now=NOW)  # type: ignore[misc]
    assert keyboard["inline_keyboard"][-1] == [{"text": "✕ Close", "callback_data": "td:close"}]


async def test_the_next_press_opens_the_next_task(store: BoardStore) -> None:
    first = todo_actions.capture("First", now=NOW)
    second = todo_actions.capture("Second", now=NOW)
    assert first and second
    channel = _Channel()

    await tap(channel, f"td:n:{first['id']}")

    method, payload = channel.calls[-1]
    assert method == "editMessageText"
    assert "Second" in payload["text"]
    assert payload["reply_markup"]["inline_keyboard"][0][1]["text"].endswith("2")


async def test_the_previous_press_opens_the_previous_task(store: BoardStore) -> None:
    first = todo_actions.capture("First", now=NOW)
    second = todo_actions.capture("Second", now=NOW)
    assert first and second
    channel = _Channel()

    await tap(channel, f"td:b:{second['id']}")

    assert "First" in channel.last_text


async def test_stepping_past_the_end_changes_nothing(store: BoardStore) -> None:
    first = todo_actions.capture("First", now=NOW)
    second = todo_actions.capture("Second", now=NOW)
    assert first and second
    channel = _Channel()

    assert await tap(channel, f"td:n:{second['id']}") == ""
    assert channel.calls == []


async def test_close_settles_the_card_instead_of_leaving_buttons_live(store: BoardStore) -> None:
    todo = todo_actions.capture("Call the accountant", now=NOW)
    assert todo is not None
    channel = _Channel()

    assert await tap(channel, f"td:z:{todo['id']}") == ""

    method, payload = channel.calls[-1]
    assert method == "editMessageText"
    assert payload["text"] == "<i>✕ Call the accountant</i>"
    assert payload["reply_markup"] == {"inline_keyboard": []}


# ── owner only ───────────────────────────────────────────────────────────────

async def test_a_group_member_who_is_not_the_owner_cannot_delete_a_todo(store: BoardStore) -> None:
    # An allowed group admits every member; the todo list is the owner's alone.
    todo = todo_actions.capture("Pay rent", now=NOW)
    assert todo is not None
    channel = _Channel()
    toast = await tap(channel, f"td:d:{todo['id']}", user_id=7)
    assert "owner" in toast.lower()
    assert store.get_card(todo["id"]) is not None, "a non-owner tap must change nothing"
    assert channel.calls == [], "nor redraw the card with the owner's list"


def test_with_no_owner_configured_the_list_is_refused(store: BoardStore, monkeypatch) -> None:
    monkeypatch.setattr("navig.telegram.os_access_actions.owner_chat_id", lambda: None)
    assert todo_actions.owner_refusal(42)
    assert todo_actions.owner_refusal(None)


async def test_the_todo_command_refuses_a_non_owner(store: BoardStore) -> None:
    from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

    todo_actions.capture("Pay rent", now=NOW)
    channel = _Channel()
    await TelegramCommandsMixin._handle_todo(channel, chat_id=100, text="/todo", user_id=7)
    assert len(channel.calls) == 1
    assert "owner" in channel.last_text.lower()
    assert "Pay rent" not in channel.last_text
