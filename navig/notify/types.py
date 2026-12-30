"""Notification taxonomy — the rows (types) and columns (channels) of the
per-type×channel routing matrix, plus priority levels.

Kept dependency-free so it can be imported by the store, router, and routes
without cycles.
"""

from __future__ import annotations

# ── Channels (matrix columns) ────────────────────────────────────────────────
# `deck` is the always-available in-app channel (bell feed + Inbox + toast).
# The rest map to existing senders (NotificationManager / messaging adapters /
# Gmail connector).
CHANNELS: list[dict[str, str]] = [
    # Every message is recorded in the Feed whatever this cell says; the cell is
    # whether it ALERTS there (bell unread + toast). See navig.notify.feed.
    {"key": "deck",     "label": "NAVIG OS", "desc": "Alerts in the Feed (bell & toast) — every message is kept there anyway"},
    {"key": "telegram", "label": "Telegram", "desc": "Your bound Telegram chat"},
    {"key": "email",    "label": "Email",    "desc": "Sent via the Gmail connector"},
    {"key": "sms",      "label": "SMS",      "desc": "Twilio / Vonage — costs apply"},
    {"key": "discord",  "label": "Discord",  "desc": "Discord bot channel/DM"},
    {"key": "whatsapp", "label": "WhatsApp", "desc": "WhatsApp Cloud number"},
    {"key": "matrix",   "label": "Matrix",   "desc": "Matrix room (+ personal bridges)"},
    # Rings through silent mode and repeats until acknowledged (emergency priority).
    # No type defaults to it: `navig notify pushover setup` turns it on for the few
    # must-not-miss types once the keys validate.
    {"key": "pushover", "label": "Pushover", "desc": "Rings on silent, repeats until you acknowledge"},
    # Local desktop toast (Windows). No type defaults to it — opt in per type from the matrix.
    {"key": "toast",    "label": "Desktop",  "desc": "Windows desktop notification on this PC"},
]
CHANNEL_KEYS: list[str] = [c["key"] for c in CHANNELS]

# ── Notification types (matrix rows) ─────────────────────────────────────────
NOTIFICATION_TYPES: list[dict] = [
    {"key": "sms_inbound",      "label": "Incoming SMS",       "category": "Messages", "default_channels": ["deck", "telegram"]},
    {"key": "email_important",  "label": "Important email",    "category": "Messages", "default_channels": ["deck", "telegram"]},
    # Every new unread email the proactive engine sees, once each. Deck only by default:
    # "new mail" is not news worth a phone buzz for most inboxes — opt Telegram in per type.
    {"key": "email_new",        "label": "New email",          "category": "Messages", "default_channels": ["deck"]},
    # Mailroom outbox (navig-email): a reply queued / changed / cancelled, one confirmed sent,
    # and the ones that need you (not sent, outcome unknown, mailbox needs re-authorising).
    # "Sent" is only ever raised from a verified SENT state, never when a job is created.
    {"key": "mail_outbox",      "label": "Mail queued",        "category": "Messages", "default_channels": ["deck", "telegram"]},
    {"key": "mail_sent",        "label": "Mail sent",          "category": "Messages", "default_channels": ["deck", "telegram"]},
    {"key": "mail_send_problem", "label": "Mail send problems", "category": "Messages", "default_channels": ["deck", "telegram"]},
    # The mailroom's digest briefing (products, events, jobs extracted from newsletters).
    {"key": "mail_digest",      "label": "Mail digest",        "category": "Messages", "default_channels": ["deck", "telegram"]},
    {"key": "reminder",         "label": "Reminders",          "category": "Personal", "default_channels": ["deck", "telegram"]},
    # Appointments are the one Personal type that earns SMS by default. A routine
    # nudge you can read later belongs on Telegram; a doctor's appointment you are
    # about to miss has to reach you even when Telegram does not. Keeping them a
    # SEPARATE type from `reminder` is the whole point — the operator wanted SMS for
    # "really important things like appointments, not simple ones", and a per-type
    # channel matrix cannot express that while both share one type.
    {"key": "appointment",      "label": "Appointments",       "category": "Personal", "default_channels": ["deck", "telegram", "sms"]},
    {"key": "briefing",         "label": "Briefings",          "category": "Personal", "default_channels": ["deck", "telegram", "email"]},
    # The Calendar (navig-calendar). Two types so the phone can be tuned apart: the daily
    # briefing and the coach's check-ins, and reminders for timed entries. The plugin sends
    # the Telegram half itself, to the owner's private chat only — a calendar entry is
    # private, and a per-type route may point at a group.
    {"key": "calendar_briefing", "label": "Calendar briefings", "category": "Personal", "default_channels": ["deck", "telegram"]},
    {"key": "calendar_reminder", "label": "Calendar reminders", "category": "Personal", "default_channels": ["deck", "telegram"]},
    {"key": "mission_complete", "label": "Mission complete",   "category": "Agent",    "default_channels": ["deck"]},
    # One per cycle of a standing goal (`navig goal`). Telegram by default: the operator
    # asked for the goal, so its progress is news, not noise — unlike mission_complete.
    {"key": "goal_digest",      "label": "Goal progress",      "category": "Agent",    "default_channels": ["deck", "telegram"]},
    {"key": "approval",         "label": "Approvals needed",   "category": "Agent",    "default_channels": ["deck", "telegram"]},
    # The result of an approval answered after its turn ended (navig.approval.resume).
    # Delivered back through the channel that asked; these are the defaults otherwise.
    {"key": "approval_resume",  "label": "Late approval results", "category": "Agent", "default_channels": ["deck", "telegram"]},
    # Agent Monitor (navig-agentctl): a tracked run finished / failed / needs you / went quiet.
    # Deck only by default — Telegram and the Windows toast are opt-in per type.
    {"key": "agent_done",        "label": "Agent run finished", "category": "Agent",    "default_channels": ["deck"]},
    {"key": "agent_failed",      "label": "Agent run failed",   "category": "Agent",    "default_channels": ["deck"]},
    {"key": "agent_needs_input", "label": "Agent needs you",    "category": "Agent",    "default_channels": ["deck"]},
    # Creative Mode's grounded improvement proposal (navig creative / Dashboard card).
    # Deck only by default — suggestions are not phone buzz; Telegram is opt-in per type.
    {"key": "creative_proposal", "label": "NAVIG suggestions",  "category": "Agent",    "default_channels": ["deck"]},
    {"key": "agent_stalled",     "label": "Agent run stalled",  "category": "Agent",    "default_channels": ["deck"]},
    {"key": "agent_message",    "label": "Agent messages",     "category": "Agent",    "default_channels": ["deck"]},
    {"key": "system_alert",     "label": "System alerts",      "category": "System",   "default_channels": ["deck", "telegram"]},
    {"key": "node_status",      "label": "Node status",        "category": "System",   "default_channels": ["deck"]},
    {"key": "security_alert",   "label": "Security alerts",    "category": "System",   "default_channels": ["deck", "telegram", "sms"]},
    {"key": "invoice_due",      "label": "Invoices due",       "category": "Finance",  "default_channels": ["deck", "telegram", "email"]},
    {"key": "finance_alert",    "label": "Finance alerts",     "category": "Finance",  "default_channels": ["deck", "telegram"]},
    # A paid sale came in (navig-msstore today; any store plugin can raise it). NAVIG OS
    # plays a cash-register ring for it.
    {"key": "sale",             "label": "Sales",              "category": "Finance",  "default_channels": ["deck", "telegram"]},
    # Once a day: yesterday's sales and the last 7 days (navig-msstore). Never rings —
    # in NAVIG OS or on Telegram (`silent_default`: sent with disable_notification), so
    # the cash-register sound keeps meaning "a sale just happened".
    {"key": "sales_digest",     "label": "Daily sales summary", "category": "Finance", "default_channels": ["deck", "telegram"], "silent_default": True},
    # The hourly Store sales check failed several times in a row (expired credentials…),
    # and its "working again" follow-up. Without it the ring just goes quiet.
    {"key": "sales_check_failed", "label": "Sales check failing", "category": "Finance", "default_channels": ["deck", "telegram"]},
    # Privacy — local device-sensor monitors (webcam/mic/screen), Telegram-manager
    # events, and breach finds from the opt-in `monitors.breach` vault scan.
    {"key": "webcam_on",        "label": "Webcam in use",      "category": "Privacy",  "default_channels": ["deck", "telegram"]},
    {"key": "webcam_off",       "label": "Webcam released",    "category": "Privacy",  "default_channels": ["deck"]},
    {"key": "message_deleted",  "label": "Message deleted",    "category": "Privacy",  "default_channels": ["telegram"]},
    # A vault email turned up in leak dumps (opt-in `monitors.breach` scan). The body
    # carries masked passwords and counts only — the full record list is
    # `navig vault breach list` — so it is safe on every channel by default.
    {"key": "breach_alert",     "label": "Breach found",       "category": "Privacy",  "default_channels": ["deck", "telegram"]},
    # Signals — inbound public ingest (your websites → deck + Telegram). One generic
    # row for now; per-source rows (signal:<source>) are a fast-follow.
    {"key": "signal_event",     "label": "Signal / webhook",   "category": "Signals",  "default_channels": ["deck", "telegram"]},
    # NAVIG — first-party events about your own system (daemon errors, deploys).
    {"key": "self_error",       "label": "NAVIG errors",       "category": "NAVIG",    "default_channels": ["deck", "telegram"]},
    # Deck only: a deploy is something YOU just did, so a phone buzz for it is noise
    # (9 a month on the operator's install). Opt Telegram in from the matrix if wanted.
    {"key": "deploy",           "label": "Deployments",        "category": "NAVIG",    "default_channels": ["deck"]},
    {"key": "connectivity",     "label": "Brain reachability", "category": "NAVIG",    "default_channels": ["deck", "telegram"]},
    {"key": "recall_digest",    "label": "Recall resurrection", "category": "NAVIG",    "default_channels": ["deck", "telegram"]},
    {"key": "config_incident",  "label": "Config rescues",     "category": "NAVIG",    "default_channels": ["deck", "telegram"]},
    # A primary model stopped answering and replies switched to a fallback model (and
    # the "it's back" follow-up). Deduped by navig.llm.model_fallback (first switch,
    # then at most every 6 h). An alert, not day-bound routine — never chat-tidied.
    {"key": "model_fallback",   "label": "Model fallbacks",    "category": "NAVIG",    "default_channels": ["deck", "telegram"]},
    # A newer NAVIG release (or wheelhouse build) exists for THIS install, or a watched
    # host's OS updates need attention (security fixes, an old pending reboot, unpinned
    # images) — the daily `release_updates` monitor. Nothing is applied.
    {"key": "update_available", "label": "Updates",            "category": "NAVIG",    "default_channels": ["deck", "telegram"]},
    # A Lens is waiting on a person: an agent proposed one, or an update was fetched from
    # its install link (navig.lenses.review). Nothing runs until it is approved.
    {"key": "lens_review",      "label": "Lens reviews",       "category": "NAVIG",    "default_channels": ["deck", "telegram"]},
    # A headless Webflow run paused for the person (a secret nobody may fill, a vault login
    # to add, a step only they can finish). The run keeps its checkpoint and says so; the
    # message names how to resume (`navig webflow run --resume`).
    {"key": "webflow_needs_user", "label": "Webflow needs you", "category": "NAVIG",    "default_channels": ["deck", "telegram"]},
    # Home (navig-home): a new device was found on the home network, once per device.
    {"key": "home_device",      "label": "New home devices",   "category": "Home",     "default_channels": ["deck"]},
    # Games — free-game claims (navig-games plugin).
    {"key": "free_game",        "label": "Free games",         "category": "Games",    "default_channels": ["deck", "telegram"]},
    # ── What used to reach the operator ONLY as a Telegram message ──────────────
    # Each producer below sent straight to the Bot API, so without a bot nothing
    # existed. They are matrix rows now: the Feed (NAVIG OS) records every one, and
    # the defaults reproduce today's phone exactly (deck + telegram) so the update
    # changes nothing the operator sees until they choose otherwise.
    {"key": "report",           "label": "Scheduled reports",  "category": "Reports",  "default_channels": ["deck", "telegram"]},
    # A scheduled job's own output. Deck only: "(no output)" is not news for a phone.
    {"key": "job_output",       "label": "Job output",         "category": "Reports",  "default_channels": ["deck"]},
    {"key": "tasks_due",        "label": "Tasks due",          "category": "Reports",  "default_channels": ["deck", "telegram"]},
    {"key": "deadlines",        "label": "Deadlines",          "category": "Reports",  "default_channels": ["deck", "telegram"]},
    {"key": "paperwork_filed",  "label": "Paperwork filed",    "category": "Reports",  "default_channels": ["deck", "telegram"]},
    {"key": "vacation_digest",  "label": "Vacation digest",    "category": "Reports",  "default_channels": ["deck", "telegram"]},
    {"key": "autofix",          "label": "Autofix pushes",     "category": "Reports",  "default_channels": ["deck", "telegram"]},
    {"key": "campaign_daily",   "label": "Campaign day",       "category": "Campaigns", "default_channels": ["deck", "telegram"]},
    {"key": "mail_priority",    "label": "Mail by category",   "category": "Messages", "default_channels": ["deck", "telegram"]},
    # Alias mail (support@…) arrives from the navig-email edge worker's Signals source.
    # The worker sends its own Telegram card, so this row is NAVIG OS only by default —
    # Telegram on here would deliver every forward twice.
    {"key": "mail_forward",     "label": "Alias mail",         "category": "Messages", "default_channels": ["deck"]},
    {"key": "mail_otp",         "label": "One-time codes",     "category": "Messages", "default_channels": ["deck", "telegram"]},
    {"key": "journal_saved",    "label": "Journal saved",      "category": "Journal",  "default_channels": ["deck", "telegram"]},
    {"key": "journal_reflection", "label": "Journal reflections", "category": "Journal", "default_channels": ["deck", "telegram"]},
    {"key": "weigh_in",         "label": "Weigh-in",           "category": "Health",   "default_channels": ["deck", "telegram"]},
    {"key": "weekly_checkin",   "label": "Weekly check-in",    "category": "Health",   "default_channels": ["deck", "telegram"]},
    {"key": "habits_checkin",   "label": "Habits check-in",    "category": "Health",   "default_channels": ["deck", "telegram"]},
    # Medication / pill check-ins (navig.checkins): the ask, the missed-dose nudge,
    # a snoozed re-ask. Answerable in NAVIG OS too (POST /api/deck/health/dose).
    {"key": "medication",       "label": "Medication check-ins", "category": "Health", "default_channels": ["deck", "telegram"]},
    {"key": "water",            "label": "Water reminders",    "category": "Health",   "default_channels": ["deck", "telegram"]},
    {"key": "companion",        "label": "Greetings & nudges", "category": "Companion", "default_channels": ["deck", "telegram"]},
    {"key": "day_wrapup",       "label": "Day wrap-up",        "category": "Companion", "default_channels": ["deck", "telegram"]},
    {"key": "tiktok",           "label": "TikTok downloads",   "category": "Media",    "default_channels": ["deck", "telegram"]},
    {"key": "transcript",       "label": "Transcripts",        "category": "Media",    "default_channels": ["deck", "telegram"]},
    {"key": "deletions_digest", "label": "Deleted messages",   "category": "Privacy",  "default_channels": ["deck", "telegram"]},
    {"key": "custom",           "label": "Custom / other",     "category": "Other",    "default_channels": ["deck"]},
]
TYPE_KEYS: list[str] = [t["key"] for t in NOTIFICATION_TYPES]

#: Types whose text is private: mail, codes, other people's messages, health, journal.
#: When their own chat refuses a message it is not re-sent to any other chat
#: (navig.notify.telegram_routes.deliver).
SENSITIVE_TYPES: frozenset[str] = frozenset(
    {
        "sms_inbound", "email_important", "email_new", "mail_priority", "mail_forward", "mail_otp",
        "mail_digest", "mail_outbox", "mail_sent", "mail_send_problem", "security_alert", "breach_alert",
        "message_deleted", "deletions_digest", "transcript", "journal_saved", "journal_reflection",
        "medication", "weigh_in", "habits_checkin", "weekly_checkin",
    }
)

# ── Priorities ───────────────────────────────────────────────────────────────
PRIORITIES = ("low", "normal", "high", "critical")


def emoji_for_type(type_key: str) -> str:
    # Dynamic per-source Signals rows (signal:<source>) share the Signals glyph.
    if type_key.startswith("signal:"):
        return "📡"
    return {
        "sms_inbound": "📩", "email_important": "📧", "email_new": "✉️",
        "mail_outbox": "📤", "mail_sent": "📨", "mail_send_problem": "📛", "mail_digest": "📰",
        "reminder": "⏰", "appointment": "📅", "briefing": "☀️", "mission_complete": "✅", "goal_digest": "🎯",
        "calendar_briefing": "🗓", "calendar_reminder": "🗓",
        "approval": "🔔", "approval_resume": "☑️", "agent_message": "🤖",
        "agent_done": "✅", "agent_failed": "❌", "agent_needs_input": "🙋", "agent_stalled": "⏳", "system_alert": "🚨",
        "creative_proposal": "💡",
        "node_status": "🛰️", "security_alert": "🛡️", "invoice_due": "🧾",
        "finance_alert": "💸", "webcam_on": "📷", "webcam_off": "📷",
        "message_deleted": "🗑", "breach_alert": "🔓",
        "signal_event": "📡", "self_error": "💥", "deploy": "🚀",
        "connectivity": "📶", "config_incident": "🩺", "model_fallback": "🔀", "lens_review": "👓", "update_available": "📦", "free_game": "🎮",
        "webflow_needs_user": "⏸️", "home_device": "🏠",
        "sale": "💰", "sales_digest": "📊", "sales_check_failed": "⚠️",
        "custom": "📢", "recall_digest": "🌱",
        "report": "📋", "job_output": "⚙️", "tasks_due": "📋", "deadlines": "🗓", "paperwork_filed": "🗂",
        "vacation_digest": "🏖", "autofix": "🛠", "campaign_daily": "📣",
        "mail_priority": "📧", "mail_forward": "📨", "mail_otp": "🔐",
        "journal_saved": "📓", "journal_reflection": "🫧",
        "weigh_in": "⚖️", "weekly_checkin": "🗒", "habits_checkin": "☀️", "medication": "💊", "water": "💧",
        "companion": "💬", "day_wrapup": "🌙",
        "tiktok": "🎵", "transcript": "📝", "deletions_digest": "🗑",
    }.get(type_key, "📢")


def category_for_type(type_key: str) -> str:
    """The group a type is filed under in the Feed (its matrix category).

    Dynamic Signals rows share "Signals"; anything unregistered is "Other" so a
    stray producer still lands somewhere the operator can see it."""
    if type_key.startswith("signal:"):
        return "Signals"
    for t in NOTIFICATION_TYPES:
        if t["key"] == type_key:
            return str(t.get("category") or "Other")
    return "Other"
