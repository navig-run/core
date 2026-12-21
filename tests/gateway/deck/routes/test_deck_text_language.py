"""The deck hands its clients readable, language-neutral text.

The brain renders habit templates and todo pings in its global language (Russian on
the owner's brain), and a habit reminder's command is opaque base64. NAVIG OS ships
no Russian, so these showed up as a Russian sentence in an English screen, and a
wall of base64 in the Automations list.
"""

from __future__ import annotations

import base64

from navig.core.i18n import t_in
from navig.gateway.deck.routes import apps as apps_mod
from navig.gateway.deck.routes import schedule as schedule_mod


def _cmd(text: str) -> str:
    return "NAVIG_HABIT_REMINDER:42:" + base64.b64encode(text.encode()).decode()


def test_a_template_sentence_stored_in_russian_reads_in_english():
    ru = t_in("ru", "habit.review")
    en = t_in("en", "habit.review")
    assert ru != en, "fixture: the template must exist in both languages"
    assert apps_mod.habit_reminder_text("review", _cmd(ru)) == en


def test_a_sentence_the_operator_wrote_is_left_alone():
    own = "Моё собственное напоминание"
    assert apps_mod.habit_reminder_text("review", _cmd(own)) == own


def test_a_non_habit_or_broken_command_has_no_sentence():
    assert apps_mod.habit_reminder_text("x", "navig backup run") is None
    assert schedule_mod._job_summary({"name": "nightly", "command": _cmd("not a habit")}) is None
    assert apps_mod.habit_reminder_text("x", "NAVIG_HABIT_REMINDER:42:%%%not-base64") is None


def test_the_job_list_summarises_a_habit_reminder():
    ru = t_in("ru", "habit.review")
    job = {"name": "habit:review", "command": _cmd(ru)}
    assert schedule_mod._job_summary(job) == t_in("en", "habit.review")
    assert schedule_mod._job_summary({"name": "backup", "command": "navig backup run"}) is None


def test_a_todo_ping_in_any_language_yields_its_title():
    assert apps_mod.reminder_title("Dentist — due now (Fri 11 Dec · 10:00)") == "Dentist"
    assert apps_mod.reminder_title("Ask about the letters — сейчас (Ср 16 дек · 10:00)") == "Ask about the letters"
    assert apps_mod.reminder_title("Call mum") is None
