- **Campaigns own their people, and a claim is not a verification.** `distribution testers` keeps one
  identity per person with per-campaign memberships, onboarding states that carry provenance, and
  suppression with a scope that survives archiving; `testers verify` records a Play group or
  TestFlight roster as a reading and only a matched reading marks an opt-in verified, while
  `testers continuity` reports how long the opted-in floor has actually held.
- **A testing campaign speaks through one gate.** A `testing`-kind campaign may address a
  `telegram_user` only when the person is an adopted, consenting, unsuppressed lead whose approval
  hash matches the exact words about to leave, once per day per person.
- **`/testing` puts the campaign in Telegram.** Overview, tester list and detail, pending approvals,
  the exact words of a reply, Send / Skip / Reject, Mark verified and Suppress — every screen states
  when it was last synchronised and never renders a report as a verification.
- **Vacation mode intakes, classifies, drafts and never sends.** Fifteen intents, an opt-out and a
  wrong person acted on at once (without a reply), everything else drafted for the owner; `intake`
  stores before it classifies, `recover` turns an interrupted send into a question rather than a
  second message, and quiet hours, the daily cap and the digest come from stored rows only.
- **`vacation sync` reads only personal messages, and only drafts for a known person.** A stranger is
  parked with no draft; an opted-out person is stored and never answered; a re-read of the same
  Telegram message stores nothing twice.
- **An approved reply leaves through the campaign gate.** `vacation send` resolves the person's own
  target, records the consent they actually gave, and refuses when any pre-send check fails; a
  refusal leaves the draft waiting and nothing transmitted.
- **The scheduler carries the intake.** `vacation install-jobs` registers the periodic sync and the
  daily digest on the existing scheduler, so a closed laptop changes nothing, and `vacation digest
  --send` writes the digest into the owner's own Saved Messages.
- **A console that publishes only a number is still evidence.** `testers reading --people 12
  --source play_console_summary` records what the Play Console says without inventing
  identities: it can satisfy "at least N opted in" and it can never verify a person, and
  switching between an aggregate and a per-person reading restarts the streak instead of
  assuming the same people stayed in.
- **An edited draft is a new decision.** `vacation edit <id> --text` replaces the words and
  returns the message to `drafted`, so the card shows the edited text and the Send press
  belongs to *that* text; the edited words are what actually leave, which the delivery test
  pins.
- **The runner's send journal becomes history, not consent.** `testers import-journal` turns
  each `sends.jsonl` line into a `legacy_send` event and can move `last_interaction`
  forward; it never creates an identity, never marks anyone opted in, and re-importing the
  same file changes nothing.
- **A scheduler cannot authorise a message.** `vacation send` accepts only a named human
  approver (`telegram card`, `cli`, `operator`, `owner`); a scheduler, retry worker or agent
  that calls it is refused before the transport is touched, and a refused approval leaves the
  draft waiting rather than consuming it.
- **A campaign says what it is for.** `campaign new --kind testing|reply|outreach|general` makes
  the kind a first-class CLI decision, and only a `testing` campaign may address a person.
- **The testing kind is enforced where it matters.** The telegram gate now blocks a
  `telegram_user` destination unless the target records `campaign_kind="testing"`, so a
  general campaign can no longer message a private chat; a lead added before the rule is
  upgraded (keeping its consent and evidence) the next time it is addressed.
- **The digest is quiet unless there is news.** `vacation digest --send` writes into the owner's own
  Saved Messages only when the report differs from the last one it sent, and never during quiet
  hours unless `--force` says otherwise; the card and the CLI report the reason it stayed silent.
- **One approval count, not two.** The `/testing` overview counts campaign posts *and* drafted
  replies in "Approvals waiting", so the first number the owner sees matches the queue behind it.
- **The vacation intake speaks the campaign's own fifteen intents.** wants_to_join, already_joined,
  installed, cannot_access_link, invitation_problem, login_problem, crash_or_bug, wants_ios,
  wants_android, general_question, feedback_submitted, not_interested, opt_out, spam, needs_owner —
  with rows written under the older names still read correctly. A message no rule fits becomes
  `needs_owner` with no canned reply, because "I am away from the keyboard" is not an answer to
  an offer, a complaint or a stranger.
- **Nothing sits in the database unseen.** The `/testing` overview states how many messages need a
  person ("Needs owner: N") and opens a screen listing them with their own words, so a message no
  rule fits is visible instead of quietly occupying a row.
- **A reply is drafted in the language the person wrote in.** The vacation intake detects Cyrillic
  and falls back to the tester's stored language, so a Russian message gets a Russian draft from a
  parallel template set (and a missing translation stays visible in review instead of silently
  falling back mid-thread).
- **The intake reads only the campaign's own contacts.** The Telegram account behind the campaign is a
  real person's account, so `vacation sync` now drops every chat the directory knows nothing about —
  family conversations and "Login code: …" messages are not campaign data — and reports how many it
  left alone. `--everyone` exists for a one-off audit, never for a schedule.
- **A second press answers, and cannot send twice.** The card catches every failure and says
  "Not sent" with the reason instead of raising into the channel, and a retry after a refused or
  edited approval rebuilds the draft and takes a fresh approval rather than dying on a duplicate
  draft id — one message, one draft row.
- **A sender must name the recipient it means.** `vacation send --expect-chat <id>` (and
  `deliver(expect_chat_id=…)`) refuses when the message belongs to a different chat, so a script that
  walks the approval queue cannot post to the wrong person by accident; a mismatch sends nothing and
  leaves the draft waiting.
- **Timestamps in cards read like timestamps.** `2026-10-27T15:17:23+00:00` is now shown as
  `2026-10-27 15:17` instead of being truncated mid-digit (`…T15:1…`), and a missing moment says
  "never" rather than "None".
- **The daily digest states the floors.** Alongside received/pending it now carries one line per
  campaign platform ("GAZE android: 12 opted in · floor met", "GAZE ios: nothing read yet") and how
  many messages no rule fitted — a digest that reports activity without progress is not a report.
- **What the scheduler may run is a value, not a convention.** The `install-jobs` plan is built by
  one function whose verbs are an explicit allow-list (`sync`, `digest`), and a test fails if a
  scheduled command ever contains `send`, `deliver`, `post`, `publish` or `approve` — so a cron job
  cannot message a tester even if somebody edits the templates later.
- **The owner can answer a message with no draft, from the card.** A message no rule fitted shows
  its words and a **✍️ Write the answer** button: typing a reply in the chat turns it into a draft
  that is shown once more with Send/Skip, so a written answer is approved like any other — and an
  empty message changes nothing.
- **A falling floor is reported the moment it is seen.** `testers reading` compares the new count with
  the reading before it; a lower number prints the drop (`12 -> 9, 3 lost`) and says Play's 14-day run
  restarts from the new date, and `--notify` writes the same alert into the owner's own messages. The
  reading is stored either way — losing evidence is worse than losing an alert.
- **The tester card shows where a fact came from.** A membership says `o self-reported — nobody has
  checked this yet` until someone actually checks it, then `✅ verified <when> by <who>`; the change
  trail carries its evidence (`from <roster>`, `owner confirmed`) and its timestamps read as dates.
- **One command answers "is it still alive?".** `navig distribution vacation doctor` checks the
  `/testing` registry entry *and* the channel shim that makes it reachable, the card prefix and the
  module switch, database integrity, the intake queue, the three scheduled jobs with their next run,
  how fresh the last sync is, the newest backup, and each platform floor — then exits non-zero if any
  check failed. It is the check that would have caught the unreachable `/testing` immediately.
- **The Sent card names the message it sent.** `post_approved` reports the id on the post, not at
  the top level, so the card said "message " with nothing after it — the one screen where an empty
  field reads as "nothing went out".
- **The doctor watches `/tmp`.** Outpost's `/tmp` is a 5 GB tmpfs quota; when it fills, the health probe
  cannot write its cookie jar and the box reports a phantom outage instead of "disk full". The doctor
  now names the space that user holds there, so that failure mode is diagnosed before it looks like a
  network fault.
