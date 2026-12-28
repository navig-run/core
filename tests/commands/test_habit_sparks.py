"""Tests for navig.spaces.sparks — the lines sent between reminders.

Two properties carry the feature: the line is chosen from the day rather than at
random (a generic quote at 15:30 is wallpaper), and it never repeats inside a
fortnight (a repeated line proves nobody is home).
"""

from __future__ import annotations

import random
from datetime import date

import pytest

from navig.spaces import habit_tracker, sparks


@pytest.fixture(autouse=True)
def _english_copy(monkeypatch):
    """These assertions are written against the English copy ("Wake", "Paused").
    The cards are localized off the single global language, so a test elsewhere in
    the gate's selection (or the operator's own `user.language: Russian`) changes
    every string here. Pin it: the subject is the wording, not the language."""
    monkeypatch.setattr("navig.core.language.resolve_language", lambda *a, **k: "en")

MONDAY = date(2026, 8, 17)
SATURDAY = date(2026, 8, 22)

POOL = {
    "recover": ("R1", "R2"),
    "walk": ("W1", "W2"),
    "ship": ("S1", "S2"),
    "weekend": ("E1", "E2"),
    "body": ("B1",),
    "focus": ("F1",),
    "affirm": ("A1",),
}

ALL_DONE = {"wake", "out", "ship"}


class TestCategoryChoice:
    """`category_for` is pure — no clock, no files, no chat."""

    def test_an_empty_yesterday_outranks_everything(self):
        assert sparks.category_for(SATURDAY, ALL_DONE, set(), 11) == "recover"

    def test_a_second_empty_day_is_not_reproached_again(self):
        assert sparks.category_for(MONDAY, set(), set(), 11, idle_days=1) == "recover"
        assert sparks.category_for(MONDAY, set(), set(), 11, idle_days=6) == ""
        assert sparks.category_for(SATURDAY, set(), set(), 11, idle_days=6) == "weekend"
        category, _ = sparks.pick(
            POOL, day=MONDAY, today_done=set(), yesterday_done=set(), hour=11, idle_days=6
        )
        assert category in sparks.AMBIENT

    def test_a_weekend_gets_its_own_bucket(self):
        assert sparks.category_for(SATURDAY, set(), {"wake"}, 11) == "weekend"

    def test_an_unmarked_walk_in_the_afternoon_asks_you_out(self):
        assert sparks.category_for(MONDAY, {"wake", "ship"}, {"wake"}, 16) == "walk"

    def test_the_walk_is_not_nagged_about_in_the_morning(self):
        """Nagging at 11:00 about a walk due at 19:00 trains you to ignore the nag."""
        assert sparks.category_for(MONDAY, {"wake", "ship"}, {"wake"}, 11) != "walk"

    def test_an_unstarted_ship_block_is_named_while_there_is_still_time(self):
        assert sparks.category_for(MONDAY, {"wake"}, {"wake"}, 11) == "ship"

    def test_after_the_workday_the_ship_block_is_not_raised(self):
        """A block that can no longer happen is not a nudge, it is an accusation."""
        assert sparks.category_for(MONDAY, {"wake", "out"}, {"wake"}, 19) != "ship"

    def test_a_day_going_fine_gets_no_forced_category(self):
        assert sparks.category_for(MONDAY, ALL_DONE, ALL_DONE, 12) == ""


class TestPick:
    def test_a_day_going_fine_draws_from_the_ambient_pool(self):
        category, line = sparks.pick(
            POOL, day=MONDAY, today_done=ALL_DONE, yesterday_done=ALL_DONE, hour=12
        )
        assert category in sparks.AMBIENT
        assert line

    def test_the_situation_wins_when_there_is_one(self):
        category, line = sparks.pick(
            POOL, day=MONDAY, today_done={"wake"}, yesterday_done=set(), hour=11
        )
        assert category == "recover"
        assert line in POOL["recover"]

    def test_a_recently_sent_line_is_not_chosen_again(self):
        used = [sparks.key_of("R1")]
        _, line = sparks.pick(
            POOL, day=MONDAY, today_done=set(), yesterday_done=set(), hour=11, recent=used
        )
        assert line == "R2"

    def test_an_exhausted_category_falls_through_rather_than_going_silent(self):
        """Sending nothing looks exactly like the daemon being down."""
        used = [sparks.key_of(x) for x in ("R1", "R2")]
        category, line = sparks.pick(
            POOL, day=MONDAY, today_done=set(), yesterday_done=set(), hour=11, recent=used
        )
        assert line
        assert line not in POOL["recover"]

    def test_a_fully_exhausted_pool_repeats_rather_than_saying_nothing(self):
        used = [sparks.key_of(ln) for lines in POOL.values() for ln in lines]
        _, line = sparks.pick(
            POOL, day=MONDAY, today_done=ALL_DONE, yesterday_done=ALL_DONE, hour=12, recent=used
        )
        assert line

    def test_an_empty_pool_is_not_an_error(self):
        assert sparks.pick({}, day=MONDAY, today_done=set(), yesterday_done=set(), hour=9) == ("", "")

    def test_selection_is_deterministic_for_a_seeded_rng(self):
        args = dict(day=MONDAY, today_done=ALL_DONE, yesterday_done=ALL_DONE, hour=12)
        a = sparks.pick(POOL, rng=random.Random(7), **args)
        b = sparks.pick(POOL, rng=random.Random(7), **args)
        assert a == b


class TestParsing:
    def test_headings_group_the_lines_under_them(self):
        parsed = sparks.parse("# body\nOne.\nTwo.\n\n# focus\nThree.\n")
        assert parsed == {"body": ("One.", "Two."), "focus": ("Three.",)}

    def test_comments_and_blank_lines_are_ignored(self):
        assert sparks.parse("\n\n# body\n\nOnly this.\n\n") == {"body": ("Only this.",)}

    def test_an_unknown_heading_is_kept_not_discarded(self):
        """An unrecognised category is a line the owner wrote, not an error."""
        assert "mine" in sparks.parse("# mine\nA line of my own.\n")

    def test_lines_before_any_heading_are_not_lost(self):
        assert sparks.parse("A stray line.\n")["affirm"] == ("A stray line.",)

    def test_a_file_with_no_lines_falls_back_to_the_builtins(self, tmp_path, monkeypatch):
        empty = tmp_path / "sparks.txt"
        empty.write_text("# body\n", encoding="utf-8")
        monkeypatch.setattr(sparks, "sparks_path", lambda space=None: empty)
        assert sparks.load() == sparks.BUILTIN

    def test_a_missing_file_falls_back_to_the_builtins(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sparks, "sparks_path", lambda space=None: tmp_path / "nope.txt")
        assert sparks.load() == sparks.BUILTIN


class TestBuiltinPool:
    def test_every_context_category_has_lines(self):
        for category in sparks.CONTEXT_ORDER + sparks.AMBIENT:
            assert sparks.BUILTIN.get(category), category

    def test_no_line_is_duplicated_across_the_pool(self):
        every = [ln for lines in sparks.BUILTIN.values() for ln in lines]
        assert len(every) == len(set(every))


class TestSparkMemory:
    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path, monkeypatch):
        monkeypatch.setattr(habit_tracker, "_targets_file", lambda: tmp_path / "t.json")

    def test_a_sent_line_is_remembered(self):
        habit_tracker.remember_spark(-1, "abc")
        assert habit_tracker.recent_sparks(-1) == ["abc"]

    def test_memory_is_capped_so_a_small_pool_never_dries_up(self):
        for i in range(habit_tracker.SPARK_MEMORY + 10):
            habit_tracker.remember_spark(-1, f"k{i}")
        assert len(habit_tracker.recent_sparks(-1)) == habit_tracker.SPARK_MEMORY

    def test_the_oldest_line_is_the_one_forgotten(self):
        for i in range(habit_tracker.SPARK_MEMORY + 1):
            habit_tracker.remember_spark(-1, f"k{i}")
        assert "k0" not in habit_tracker.recent_sparks(-1)
        assert f"k{habit_tracker.SPARK_MEMORY}" in habit_tracker.recent_sparks(-1)

    def test_re_sending_a_line_moves_it_to_newest_without_duplicating(self):
        habit_tracker.remember_spark(-1, "a")
        habit_tracker.remember_spark(-1, "b")
        habit_tracker.remember_spark(-1, "a")
        assert habit_tracker.recent_sparks(-1) == ["b", "a"]

    def test_an_unknown_chat_has_no_memory(self):
        assert habit_tracker.recent_sparks(-999) == []

    def test_spark_memory_does_not_disturb_the_tracker_pin(self, tmp_path):
        target = tmp_path / "habits.csv"
        habit_tracker.remember_target(-5, target, message_id=3, day="2026-08-17")
        habit_tracker.remember_spark(-5, "x")

        assert habit_tracker.resolve_target(-5) == target
        assert habit_tracker.last_card(-5) == (3, "2026-08-17")


class TestSparkCommandShowsTheLineVerbatim:
    """The owner writes the lines; a `[` in one is text, never Rich markup."""

    LINE = "[bold]x[/bold] and [red]y"

    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path, monkeypatch):
        from navig.commands import habit as habit_cmd

        monkeypatch.setattr(habit_tracker, "_targets_file", lambda: tmp_path / "t.json")
        monkeypatch.setattr(sparks, "load", lambda space=None: {"mine": (self.LINE,)})
        monkeypatch.setattr(habit_cmd, "_tracker_path", lambda space=None: tmp_path / "h.csv")
        monkeypatch.setattr(habit_cmd, "_read_tracker", lambda path: [])
        monkeypatch.setattr(habit_cmd, "_resolve_default_chat_id", lambda: -42)

    def _run(self, *args):
        from typer.testing import CliRunner

        from navig.commands.habit import habit_app

        return CliRunner().invoke(habit_app, ["spark", "-c", "mine", *args])

    def test_the_preview_prints_markup_like_text_literally(self):
        result = self._run()
        assert result.exit_code == 0, result.output
        assert self.LINE in result.output

    def test_the_sent_echo_prints_markup_like_text_literally(self, monkeypatch):
        import navig.telegram.api as tg_api

        sent = []
        monkeypatch.setattr(tg_api, "_load_telegram_token", lambda: "t")
        monkeypatch.setattr(tg_api, "_api_call", lambda tok, method, payload: sent.append(payload))
        result = self._run("--send")
        assert result.exit_code == 0, result.output
        assert sent and sent[0]["text"] == f"💬 {self.LINE}"
        assert self.LINE in result.output


    def test_the_button_writes_to_the_space_that_sent_the_line(self, monkeypatch, tmp_path):
        import navig.telegram.api as tg_api

        habit_tracker.remember_target(-42, tmp_path / "other.csv", message_id=7, day="2026-08-17")
        monkeypatch.setattr(tg_api, "_load_telegram_token", lambda: "t")
        monkeypatch.setattr(tg_api, "_api_call", lambda *a: {"ok": True, "result": {"message_id": 9}})
        assert self._run("--send").exit_code == 0
        assert habit_tracker.resolve_target(-42, 9) == (tmp_path / "h.csv").resolve()
        assert habit_tracker.last_card(-42) == (7, "2026-08-17"), "a line is not the day's card"


class TestButtons:
    """A line in the chat can be acted on or put away; it used to offer neither."""

    def test_idle_days_counts_back_to_the_last_marked_day(self):
        from navig.commands.habit import _idle_days

        row = {"date": "2026-08-14", "habit": "wake", "completed": "yes"}
        assert _idle_days([row], date(2026, 8, 15)) == 0
        assert _idle_days([row], MONDAY) == 2
        assert _idle_days([], MONDAY) == 30

    async def test_mark_opens_todays_card_in_place_and_close_deletes_the_line(self, monkeypatch, tmp_path):
        from navig.telegram import habit_actions as ha

        calls: list[tuple] = []

        class Channel:
            async def _api_call(self, method, payload):
                calls.append((method, payload))
                return True

        async def edit(channel, chat_id, message_id, card, keyboard):
            calls.append(("edit", keyboard))
            return True

        monkeypatch.setattr(ha, "_edit_card", edit)
        monkeypatch.setattr(habit_tracker, "resolve_target", lambda *a: tmp_path / "habits.csv")
        monkeypatch.setattr(habit_tracker, "is_day_closed", lambda *a: False)
        mark, close = ha.spark_keyboard("2026-08-17")["inline_keyboard"][0]

        await ha.handle_callback(Channel(), mark["callback_data"], 5, 9)
        assert calls[0][0] == "edit"
        assert calls[0][1]["inline_keyboard"][0][0]["callback_data"].startswith("hb:t:")
        await ha.handle_callback(Channel(), close["callback_data"], 5, 9)
        assert calls[1] == ("deleteMessage", {"chat_id": 5, "message_id": 9})
