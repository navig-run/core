- **Telegram deletion watch no longer marks live messages deleted.** The own-account sweep read
  "this peer cannot be resolved" as "the chat is gone" and recorded every live row of it deleted —
  so each new message in a business chat was marked deleted at the next sweep (1,779 rows across 38
  chats on one catalog) and alerted as "1 gone (cleared)". An unresolvable chat is now skipped and
  counted as `unresolved`, and business rows are left to the business catcher, which hears those
  deletions from Telegram directly. The alert header and footer are also reworded ("Deleted: 3 ·
  chats: 2", "Full list: navig telegram deletions deleted").
