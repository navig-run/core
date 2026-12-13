- **`/deleted` in the bot sends the formatted deletion list.** It used to relay the CLI table,
  which a phone wraps into noise and which showed UTC; it now sends the same grouped card as the
  alert's "Full list" button (one shared `send_list`), answers only in a private chat, and
  `/deleted N` caps the rows. The CLI table shows local time too (navig-telegram 0.1.4).
