- **`navig telegram deletions` detects deleted messages on your own MTProto account.**
  A sweep asks Telegram which catalogued ids still exist, classifies each disappearance as
  an ordinary deletion, an auto-delete timer or a cleared chat, records it in the catalog,
  and can alert to Saved Messages; `navig telegram deletions watch` adds a live fast path
  on top of the sweep. `navig telegram blocked` keeps a separate evidence ledger (last-seen
  state, read-receipt refusals) with a confidence label and never claims to know that
  someone blocked you, because MTProto does not report it.
