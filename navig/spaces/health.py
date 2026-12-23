"""
Health space — built-in habit templates and their scheduling metadata.

Pure data module: no side effects, no network, no filesystem access.
All habit delivery is handled by the CronService + RuntimeStore + TelegramNotifier stack.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class HabitTemplate:
    """A built-in habit that maps to a recurring CronJob."""

    key: str
    display_name: str
    description: str
    default_schedule: str   # cron expression or CronParser natural-language string
    reminder_message: str
    emoji: str


BUILTIN_HABITS: dict[str, HabitTemplate] = {
    "workout": HabitTemplate(
        key="workout",
        display_name="Morning Workout",
        description="Daily workout reminder",
        default_schedule="0 7 * * 1-5",
        reminder_message="Time to work out! 💪 Consistency beats intensity.",
        emoji="💪",
    ),
    "standup": HabitTemplate(
        key="standup",
        display_name="Stand Break",
        description="Stand and stretch every 90 minutes",
        default_schedule="every 90 minutes",
        reminder_message="Stand up and stretch! You've been sitting too long. 🧘",
        emoji="🧘",
    ),
    "water": HabitTemplate(
        key="water",
        display_name="Hydration",
        description="Drink water reminder every 2 hours",
        default_schedule="every 2 hours",
        reminder_message="Drink water! Stay hydrated. 💧",
        emoji="💧",
    ),
    "sleep": HabitTemplate(
        key="sleep",
        display_name="Wind Down",
        description="Evening wind-down reminder at 10 PM",
        default_schedule="0 22 * * *",
        reminder_message="Start winding down. Sleep is recovery. 🌙",
        emoji="🌙",
    ),
    # ── Life-rails set ────────────────────────────────────────────────────────
    # A day only holds together when the anchor, the way out of the house and the
    # one shipping block are all non-negotiable. `wake`, `out` and `ship` are that
    # floor; the rest scaffold it.
    "wake": HabitTemplate(
        key="wake",
        display_name="Wake Anchor",
        description="Fixed wake time — the anchor the whole day hangs on",
        default_schedule="0 8 * * *",
        reminder_message="Up. Feet on the floor, 10 minutes of daylight, water. Do not touch the phone. ⚓",
        emoji="⚓",
    ),
    "ship": HabitTemplate(
        key="ship",
        display_name="Ship Block",
        description="One deep block on the one thing being released",
        default_schedule="0 9 * * *",
        reminder_message="90-minute block. Phone in another room. Write one line: what will be DONE. 🚀",
        emoji="🚀",
    ),
    "out": HabitTemplate(
        key="out",
        display_name="Leave The House",
        description="Daily walk outside — not an errand",
        default_schedule="0 15 * * *",
        reminder_message="Leave the house for 30 minutes. Not an errand. Just get out. 🚶",
        emoji="🚶",
    ),
    # ── Weekend shape ─────────────────────────────────────────────────────────
    # The floor is the same seven days a week, but its TIMES are hung on a workday:
    # the walk lands after the 17:00 shutdown, the ship block after the 10:00 start.
    # On a Saturday there is no workday to hang them on, so nothing fires the day into
    # motion and it quietly evaporates — which is exactly what the tracker showed
    # (every complete day Mon–Fri, three of four weekend days blank). These two run the
    # same labels earlier, before an unstructured day has a chance to dissolve.
    "out_weekend": HabitTemplate(
        key="out_weekend",
        display_name="Weekend Walk",
        description="The walk, moved early — a weekend has no 17:00 to trigger it",
        default_schedule="0 10 * * 0,6",
        reminder_message=(
            "Out of the house, 30 minutes — now, while the day is still yours. "
            "It is the same Walk; only the hour changed. 🥾"
        ),
        emoji="🥾",
    ),
    "ship_weekend": HabitTemplate(
        key="ship_weekend",
        display_name="Weekend Ship Block",
        description="A short, honest shipping block — 45 minutes, not 90",
        default_schedule="0 11 * * 0,6",
        reminder_message=(
            "45 minutes on schema. Short on purpose — a weekend block you actually "
            "do beats a 90-minute one you skip. 🛠"
        ),
        emoji="🛠",
    ),
    "nightclose": HabitTemplate(
        key="nightclose",
        display_name="Night Is Closed",
        description="Hard stop on work; phone leaves the bedroom",
        default_schedule="0 22 * * *",
        reminder_message="NIGHT IS CLOSED. Work does not start — especially if it is flowing. Phone out of the bedroom. 🔒",
        emoji="🔒",
    ),
    "checkin": HabitTemplate(
        key="checkin",
        display_name="Evening Check-in",
        description="60-second tracker row + three journal lines",
        default_schedule="15 22 * * *",
        reminder_message="Check-in, 60 seconds: one tracker row + three journal lines. The only real failure is to stop recording. ✍️",
        emoji="✍️",
    ),
    "people": HabitTemplate(
        key="people",
        display_name="People",
        description="Weekly contact — visit someone, write to someone",
        default_schedule="0 12 * * 6",
        reminder_message="People: visit your mother + send one friend a SPECIFIC invitation. Sent counts — a reply is not your job. 👥",
        emoji="👥",
    ),
    "review": HabitTemplate(
        key="review",
        display_name="Weekly Review",
        description="Sunday review of streaks, body, money and what broke",
        default_schedule="0 19 * * 0",
        reminder_message="Weekly review, 10 minutes. Streaks, body, money, what broke, one decision. 📊",
        emoji="📊",
    ),
}


def get_habit_template(key: str) -> HabitTemplate | None:
    """Return the HabitTemplate for *key*, or None if not found."""
    return BUILTIN_HABITS.get(key)


def list_habit_templates() -> list[HabitTemplate]:
    """Return all built-in habit templates."""
    return list(BUILTIN_HABITS.values())


# ── Localising a reminder that was frozen at creation time ────────────────────
#
# `navig habit add <key>` copies `reminder_message` into the cron command as
# base64, ONCE. The text is then frozen: changing `user.language` afterwards is
# structurally incapable of reaching it, which is why an operator whose language
# is Russian kept receiving "Out of the house, 30 minutes" every weekend.
#
# Rather than rewrite every stored job on a language change — which would fight
# `navig habit pause` for ownership of those rows, and lose a customised message
# — the message is resolved at SEND time from the job's own name.

# SHA-256 (UTF-8) of the built-in defaults that #1033 replaced (they were Russian
# before it). A job added before that change still carries one of these baked in;
# it is the shipped default, not the operator's words, so it resolves like the
# current default. Hashes, not the text: this is a match key, not copy to show.
_LEGACY_DEFAULT_SHA256: dict[str, frozenset[str]] = {
    "wake": frozenset({"db121fe84238db70ae8dfa39b3002a83d18076fdb1f749e4550b261b77303b47"}),
    "ship": frozenset({"34aff32a2513c40e7a1dc0c531600eddf058c0f8219440322b0826c9f88d43b8"}),
    "out": frozenset({"991bce01f35fdd2540e03b3c230fb8ad051a36565919f2fda1539ddab07b4d45"}),
    "nightclose": frozenset({"9e79e978fb885a572bd7f3243b2cd804df98aed2b5ede492cf2f7267b47f8d74"}),
    "checkin": frozenset({"2c01b0420eb99a2cd3175642eff819e162219815da10662dbf52dab1b7ec1b53"}),
    "people": frozenset({"ca5369def087960623823f0c47f3956e80858f9d236b19614b17d94abc684213"}),
    "review": frozenset({"1f7f47ef130169725b9ca7612be4bc2ebc1ccb0b8cf621146c84f8ecf78f467a"}),
}


def _is_legacy_default(key: str, message: str) -> bool:
    import hashlib  # noqa: PLC0415

    digest = hashlib.sha256(message.encode("utf-8")).hexdigest()
    return digest in _LEGACY_DEFAULT_SHA256.get(key, frozenset())


def localized_reminder(job_name: str, baked_message: str) -> str:
    """The reminder to actually send for ``habit:<key>``.

    Returns the localized built-in text when *baked_message* is still a
    built-in default — the current English one, or one an earlier release
    shipped and baked into the job — i.e. the operator never customised it. A
    message they wrote themselves (``habit add --message``) is returned
    untouched, because translating somebody's own words is worse than leaving
    them.

    Never raises: an unresolvable language or a missing locale entry yields the
    current default (or the baked text). A reminder in the wrong language is a
    blemish; a reminder that does not arrive is a broken feature.
    """
    key = job_name.split(":", 1)[1] if ":" in job_name else job_name
    template = BUILTIN_HABITS.get(key)
    if template is None:
        return baked_message
    if baked_message != template.reminder_message:
        try:
            legacy = _is_legacy_default(key, baked_message)
        except Exception:  # noqa: BLE001
            legacy = False
        if not legacy:
            return baked_message
        baked_message = template.reminder_message
    try:
        from navig.core import i18n  # noqa: PLC0415

        translated = i18n.t(f"habit.{key}")
        # `t` returns the KEY itself when nothing resolves — that is the signal
        # that this habit has no locale entry, not a string to send.
        return baked_message if translated == f"habit.{key}" else translated
    except Exception:  # noqa: BLE001
        return baked_message
