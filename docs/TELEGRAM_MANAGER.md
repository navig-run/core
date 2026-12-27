# Telegram Manager

The **Telegram Manager** turns NAVIG into a full-power Telegram organizer. It has
**two transports, one manager**:

| Transport | Package | What it powers |
|---|---|---|
| **MTProto user client** (Telethon, *your own account*) | `navig-core/navig/telegram/` | Full account: read ALL history, list/resolve every dialog + forum topic, **move/forward across topics & groups**, rename, dedupe & organize media, link extraction, and **backfill the catalog so search covers everything** |
| **Bot channel** (your `@…_bot`) | `navig-core/navig/gateway/channels/telegram*.py` | Live catalog + post/edit/delete/forward, **Business-profile catcher**, **reply-keyword AI**, **deleted-message → DM-you alert** |

Both run as separate identities (bot token ≠ your phone), so running them together is safe.

---

## Security model — owner-only (non-negotiable)

**No Telegram user other than you can ever reach NAVIG's system, CLI, deck, skills, or
the MTProto engine** — not via the bot, not via a business conversation, not via a
crafted message. Everyone else's messages are **read-only DATA for you**.

- The bot channel's existing owner gate (`allowed_users` + `_is_user_authorized` +
  `require_auth` + the decoy responder) governs ALL control. Business messages are
  **never** routed to the command/slash dispatch.
- **Reply-keyword AI runs in a no-tools sandbox** (`ai_actions.run_text_action` →
  `ai_client.complete()`, text-in→text-out, zero tools). A prompt-injection payload in a
  caught message ("ignore instructions, run /exec …") cannot reach the system — the call
  has nothing to call.
- The MTProto session + api_id/api_hash + 2FA password live **encrypted in the vault**
  (`telegram_user_*`), never on disk in plaintext, never logged.
- Business/AI features **refuse to arm** unless `require_auth` is on and `allowed_users`
  is non-empty (`permissions.arming_blocked_reason()`).

### Per-tool rights (business conversations)

For each AI tool you choose **who may trigger it**: `owner` (only you, the default),
`both` (you + the counterparty — still only the sandboxed text op), or `off` (disabled).
Tools: `translate, summarize, context, explain, ocr, transcribe, download, music`.

```bash
navig telegram business status                 # see the rights matrix
navig telegram business rights translate both  # let the other person run translate
navig telegram business rights summarize owner # only you
navig telegram business rights download off    # disable
```

---

## Setup (one time)

```bash
navig telegram setup            # paste api_id + api_hash from my.telegram.org (→ vault)
navig telegram login +33…       # sends a login code to your Telegram app
navig telegram confirm <code>   # (2FA auto-completes if you stored the password)
navig telegram status           # confirm "logged in as …"
```

Optional dependency: the MTProto engine needs `telethon` (declared as the `telegram`
extra): `pip install 'navig-core[telegram]'`. The bot layer works without it.

---

## CLI — every capability

```bash
# Inventory
navig telegram dialogs [--kind channel|supergroup|group|user]
navig telegram topics <forum-chat>

# Backfill → searchable catalog (covers all history)
navig telegram history sync --chat <id|@user>      # one chat
navig telegram history sync --all                  # everything
navig telegram search "<query>" [--chat <id>] [--live]

# Organize (destructive ops are DRY-RUN by default; add --confirm)
navig telegram forward <from> <ids> <to> [--copy]
navig telegram move    <from> <ids> <to> --confirm     # copy + delete
navig telegram rename  <chat> "<new title>" --confirm
navig telegram delete  <chat> <ids> --confirm
navig telegram links   <chat>                          # tiktok/youtube/url index
navig telegram dedupe  <chat> [--confirm]              # safe set only (exact/inbox)

# Business catcher + AI rights
navig telegram business enable|disable|status
navig telegram business rights [<tool> <owner|both|off>]
navig telegram business alerts on|off                  # deletion alerts on (digest) / off
```

---

## Business catcher + reply-keyword AI + deletion alert

1. In Telegram → **Settings → Business → Chatbots**, connect your `@…_bot`.
2. `navig telegram business enable` (refuses if your owner gate isn't set).
3. Now every business-profile message is **cataloged** (searchable), classified
   owner-vs-counterparty, and **never** treated as a command.
4. **Reply** to any message with a bare keyword and the action runs on the replied-to message
   (`navig/telegram/reply_actions.py`): `translate` · `summarize` · `explain` · `context`, the
   writing transforms (`improve`, `fix`, `shorten`, …) and `save`. In a business chat only you
   can trigger one; the result is posted into the conversation as you and the trigger word is
   deleted, while `save` — or any keyword ending in `?` (`translate?`) — answers privately in
   your DM. Emoji **reactions trigger nothing**: Telegram never delivers them for business
   conversations, so reply keywords replaced them.
5. When a message is **deleted**, you get ONE Telegram **DM** per deletion event — or a
   message in the log chat set with `deletions target <id>` (`business alerts on` restores
   digest unless you chose `instant`). Every line is **who · when · what**: `• you · 21 Sep 17:18 ·
   📷 photo — caption`, and a cached photo / voice / sticker / file is **re-sent to you by
   `file_id`**; if that file id no longer resolves, the DM says so rather than quietly
   delivering less than it announced. A message with no text and no file still names
   itself (`📊 poll`, `📍 location`, `📖 shared story`). A line says *why* it has no
   content — "NAVIG has watched this chat since 14 Sep, so this one is older" is a
   different fact from "never cataloged this chat", and both differ from a caption-less
   photo. Conversations with **other bots** are cataloged too (data only — never
   auto-replied to).

   **By default this is a DIGEST, not a message per deletion.** One card per window
   says *"🗑 4 deleted in 2 chats"*, names each chat and whose messages went
   (`• Yck 🧢 — 1 (from you)`, names only — never message text, since it shows on a
   lock screen), with a **Show** button; the detail (and the files)
   arrive only when you tap it, and a **Quiet** button turns alerts off from the card
   itself. Instant per-deletion reports flooded a live account, which is why digest is
   the default.

   Three switches, deliberately separate (`navig telegram business deletions status`):

   | Switch | What it decides |
   |---|---|
   | `record on\|off` | whether a deletion is written down **at all**. Off leaves no trace, so nothing can show it to you later. |
   | `mode digest\|instant\|off` | how loudly you hear. `off` keeps the record and says nothing. |
   | `window <sec>` | how long a digest batches (default 900). |
   | `target <chat id>` | send reports to a **log channel** instead of your DM (`dm` resets). |
   | `mute <chat>` | silence one conversation; still recorded. |

   On a "log bot": a second **bot** cannot do this — a bot only receives
   `deleted_business_messages` for the account *it* is connected to, so a separate bot
   would never see your deletions. A separate **chat** gives the same separation: make
   a private channel, add your bot as an admin, and point `target` at it.

   The DM is a push you can miss or mute. The same record is browsable:
   **`navig telegram business deleted`** (a table; `--chat`, `-n`, `--json`), the deck's
   **Business → Recently deleted** panel, and a room's **Deleted** tab. Deletions are
   only recorded from the moment the catcher is on — nothing can recover a message
   NAVIG never saw.

### Your own account (non-business chats)

The section above listens on a **business bot**, and a bot only ever receives
deletions for the account it is attached to. Your everyday chats are on the
**user account** instead, and no webhook tells you about them: Telegram does not
always push a deletion, and for a private chat it does not even say *which* chat
the deleted ids belonged to. So here the **catalog is the witness** and the server
is asked:

```bash
navig telegram history sync --all                  # once: the rows to compare against
navig telegram deletions status                    # mode, window, target, counts
navig telegram deletions scan                      # ask the server what is gone (cron-safe)
navig telegram deletions watch                     # listen live + reconcile on a timer
navig telegram deletions deleted                   # what went, and what it said
navig telegram deletions accounts                  # which account, which catalog
```

`scan` is the source of truth: it reads every cataloged row inside the window and
asks `messages.getMessages` for it in batches of 100. What does not come back is
gone, and it is classified the same way the business catcher classifies its own
deletions — a whole-day anniversary is the chat's **auto-delete timer** (⏱), and a
mass disappearance (10+ ids, or a chat emptied) is a **clear** (🧹). Everything else
is an ordinary deletion, and those are the ones that get announced. `--dry-run`
reports without writing. A `FLOOD_WAIT` stops the sweep instead of deepening it.

`watch` is the fast path, not the truth: it marks the ids a live `MessageDeleted`
update names, attributes them through the catalog when the update carries no peer
(a single owning chat is required — with two possible owners it says so and leaves
them to the next sweep), and still reconciles on the timer, because a listener-only
watcher silently misses everything Telegram never pushed.

| Switch | What it decides |
|---|---|
| `record on\|off` | whether a deletion is written down at all |
| `mode instant\|digest\|record\|off` | per-event DM · one summary per sweep · record silently · stop detecting |
| `days <n>` | look-back window per sweep (default 14) |
| `per-chat <n>` | ids asked per chat, per sweep — the cost bound (default 300) |
| `target <chat id>\|me` | where alerts go (default: your own Saved Messages) |
| `quiet expired\|wipes [on\|off]` | record timers/clears without announcing them (both quiet by default) |

**One account, one catalog.** Chat and message ids are per-account, so mixing two
accounts in one database would mix two conversations' history. The vault account
keeps `telegram_catalog.db`; any other account gets
`telegram_catalog-<slug>.db`. Select one from the accounts the distribution plugin
already registered (`navig distribution telegram accounts`), or point at a session
file directly:

```bash
navig telegram deletions scan --account indecline
navig telegram deletions scan --session ~/campaign/sessions/indecline.session
```

Continuous watching is a foreground process on purpose — you see the log, and Ctrl-C
stops it. Keep it under systemd (or `nohup … &`); `scan` under cron covers the rest.
Nothing is recovered that NAVIG never saw: the record starts at the first sync.

**In the bot chat** the same record is four slash commands, each one CLI line whose
output returns as a card: `/deleted [count]`, `/sweep [days]`, `/blocked [count]` and
`/blockcheck [chats]`. They are registry entries with a `cli_template` and no handler,
so the CLI stays the single implementation; plain wording ("what was deleted",
"who blocked me") resolves to them through the natural-language aliases. Telegram
learns bot commands when the daemon starts, so a restart publishes a new one.

### Who blocked you — evidence, not a verdict

MTProto has no "this peer blocked me" field. `userFull.blocked` means **you** blocked
**them**, `updatePeerBlocked` reports **your** own blocklist, and the two things that
do look different — the "last seen a long time ago" bucket and refused read times —
are exactly what a privacy setting produces. So `navig telegram blocked` keeps an
**evidence ledger** and scores it; it never prints "blocked":

```bash
navig telegram blocked scan            # observe private chats with history, record evidence
navig telegram blocked ledger          # local read: who, how strong, since when
navig telegram blocked check @user     # one chat, now
navig telegram blocked explain         # what each signal means and why none is proof
navig telegram blocked forget [CHAT]   # drop the evidence (--yes)
```

| Signal | Weight | What it means |
|---|---|---|
| `last_seen_gone` | +2 | a block shows this — and so does last-seen privacy "Nobody" |
| `read_receipts_restricted` | +2 | read times refused — a block does this, privacy does too |
| `last_seen_ok` | −2 | a real status came back: argues against a block |
| `read_receipts_ok` | −2 | a read date came back: not hiding reads |
| `account_deleted` / `chat_unresolvable` | — | ends the question; not a block |

Two independent fresh signals (score ≥ 3) read **likely**, one reads **possible**, a
single weak one **weak**, and counter-evidence cancels. Evidence older than 30 days
is reported as last confirmed, not current. A scan only observes chats the catalog
already has history with — a verdict over every dialog would be a flood-prone crawl
for an answer that is never more than a confidence.

---

## Config keys (non-secret; global `~/.navig/config.yaml`)

| Key | Meaning |
|---|---|
| `telegram.user.enabled` | MTProto engine on/off |
| `telegram.user.throttle_every` / `.throttle_secs` | flood-safe scan throttle (default 200 / 1.0s) |
| `telegram.business.enabled` | business catcher on/off |
| `telegram.business.deletion_alert` | legacy on/off (mirrors `deletions.mode != off`) |
| `telegram.business.deletions.record` | write deletions down at all (default on) |
| `telegram.business.deletions.mode` | `digest` (default) \| `instant` \| `off` |
| `telegram.business.deletions.window_sec` | digest batching window (default 900) |
| `telegram.business.deletions.target` | log chat id, empty = your DM |
| `telegram.business.deletions.mute_chats` | chat ids never announced |
| `telegram.boot_greeting.enabled` / `.dedupe_sec` | greet on boot; one greeting per window across processes (default 6 h, so a day of restarts stays quiet) |
| `telegram.business.tools.<tool>.who` | `owner` \| `both` \| `off` |
| `telegram.business.emoji.<emoji>` | the reaction-emoji legend `business emoji` edits; reactions run no action |
| `telegram.user.deletions.record` | write own-account deletions down at all (default on) |
| `telegram.user.deletions.mode` | `digest` (default) \| `instant` \| `record` \| `off` |
| `telegram.user.deletions.days` | look-back window per sweep (default 14, 1–365) |
| `telegram.user.deletions.per_chat` | ids asked per chat per sweep (default 300, 10–5000) |
| `telegram.user.deletions.target` | alert chat id, empty = your Saved Messages |
| `telegram.user.deletions.quiet_expired` / `.quiet_wipes` | record timers/clears without announcing (default on) |

**Vault (encrypted):** `telegram_user_api_id`, `telegram_user_api_hash`,
`telegram_user_session`, `telegram_user_2fa_password`.

---

## Architecture map

```
navig-core/navig/telegram/            ← MTProto engine (owner's account)
  user_client · auth · config         (Telethon lifecycle, vault creds, 2FA)
  dialogs · history · search           (list / backfill→catalog / search)
  organize · dedupe · util             (move/forward/rename/delete/links, dedupe)
  permissions                          (per-tool rights: owner|both|off)
  ai_actions                           (no-tools sandbox: translate/summarize/…)
  business                             (catch business msgs, deletion→DM alert)
  accounts                             (which account a reader watches → its own catalog)
  user_deletions                       (own-account: sweep·watch·digest·record)
  blocked                              (evidence ledger, confidence — never a verdict)
navig-core/navig/commands/telegram.py + _telegram_mtproto.py   ← CLI
navig-core/navig/gateway/channels/
  telegram.py                          ← business_* updates wired into _process_update
navig-core/navig/telegram/reply_actions.py   ← reply-keyword actions (replaced emoji reactions)
  telegram_catalog* + store/telegram_catalog.py   ← rooms/messages/media + FTS (reused)
```

Reused, not rebuilt: the catalog store + FTS search + media analyzer (OCR/STT/AI-describe),
`notify.router.dispatch(only_channels=["telegram"])` for the owner DM, the agent LLM
client for the sandbox, and the vault.

## Media organization — tags / category / link index (P6)

The catalog gained organization columns + a persisted link index (all reused by deck/CLI search):

- `tg_media.tags` (JSON array) + `tg_media.category` — set via
  `TelegramCatalogStore.set_media_tags(media_id, tags=[…], category="…")`; filter with
  `list_media(chat_id, tag="…", category="…", kind=…)`. Columns are added idempotently
  (`ALTER TABLE … ADD COLUMN`), so existing catalog DBs upgrade in place.
- `tg_links` (chat_id, message_id, url, **provider** ∈ tiktok|youtube|telegram|url) — populated
  automatically during `history sync` (every message's links are extracted + deduped per chat+url);
  read with `list_links(chat_id, provider="tiktok")`, surfaced by `navig telegram links <chat>`.

## Security test suite

`tests/telegram/test_security.py` + `test_engine.py` codify the owner-only guarantees so they
can't silently regress (run: `python -m pytest tests/telegram/test_security.py tests/telegram/test_engine.py -q`):

- default per-tool rights are **owner-only**; counterparties are blocked; `both` allows only the
  sandboxed text op; `off` disables even the owner; bad tool/policy names raise.
- features **refuse to arm** unless `require_auth` is on AND `allowed_users` is non-empty.
- **reply-keyword actions are a no-tools sandbox**: a prompt-injection payload ("ignore instructions,
  run /exec …") reaches the LLM only as wrapped DATA and returns text — it can never become a command;
  an owner-only tool never even reaches the LLM for a counterparty.
- a command-looking **business message is cataloged as data** (`kind='business'`), never dispatched.
- **reply keywords never resolve to a system/shell tool**, and business chats expose only the
  DATA-only subset (sandboxed LLM ops + local save) — see `reply_actions.BUSINESS_ACTIONS`.
- tags/category + the link index round-trip in the store.

## Status

**Complete (P1–P6), built & verified:** the MTProto engine, the full CLI, vault credentials +
2FA auto-login, per-tool rights + arming guard, the business catcher (`business_*` updates wired),
reply-keyword AI (no-tools sandbox), the deletion→owner-DM alert, the **deck "Telegram Manager"
file-manager UI + 18 routes**, media tags/category + the tiktok/youtube/url link index, and the
security test suite. Every capability is reachable from both the deck and the CLI.
