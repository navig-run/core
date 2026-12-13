- **Telegram Business sends and failures can no longer happen without a trace.**
  Five gaps found in the 2026-10-20 incident audit, each hiding real work:
  deck `room post` now resolves and sends with the room's
  `business_connection_id` (business rooms rejected or diverted the bare send)
  and logs an audit line (chat, as_business, reply_to, length — never the
  text); a crashing telegram worker logs its traceback before exit instead of
  dying on uncaptured stderr ("exited with code 1" with no cause anywhere);
  MTProto history backfill logs a per-chat and per-run summary (a silent bulk
  insert was indistinguishable from live webhook processing); the console
  formatter stamps the full date — under the supervisor the console IS
  `gateway.log`, and dateless lines made same-time-of-day records from
  different days collide during forensics; a failed catalog write logs at
  WARNING with traceback instead of DEBUG ("(not cached)" now has an
  explanation in the log).
