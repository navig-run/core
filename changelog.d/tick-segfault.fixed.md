- **CLI**: cron-launched commands no longer segfault at exit. Every navig command started a
  daemon thread from an `atexit` handler to write "User ran: …" into the memory profile; it never
  recorded anything (it asked the wrong object), and on roughly one run in a thousand the process
  exited while that thread was still importing numpy — garbage collection then closed an sqlite
  connection on a torn-down interpreter (`segfault at 60`, seen on outpost as "Cron job failed:
  NAVIG tasks tick" about twice a day). The dormant hook is removed.
