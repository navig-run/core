- **The own-account deletion alert has buttons.** "🗑 Deleted: N · chats: M" used to be plain text
  ending in a CLI pointer. Sent by the bot it now carries **📋 Full list** (posts the recent
  deletions with what they said), **🗑 Delete** (removes this card; the record stays) and, on its own
  row, **🔕 Stop these alerts** (switches to record-only, so `/deleted` keeps working, and says how
  to switch back). An alert the account itself sends (Saved Messages, a target chat) cannot carry
  bot buttons and keeps the plain-text pointer.
