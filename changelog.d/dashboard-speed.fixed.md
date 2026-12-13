- **The dashboards' data endpoints no longer stall the daemon, and stop reporting a fake 0.**
  `GET /api/deck/apps/goals` walked every space and parsed every `ROADMAP.md` on the event
  loop (now a worker thread, re-parsing a roadmap only when its mtime/size changes, and a
  JSON 500 instead of aiohttp's bare error page); `/apps/health` re-read the body CSV on the
  loop four times per request (now one worker-thread pass) and let a habit-schedule read
  failure escape as a bare 500; `/apps/tasks` reported a server failure as 400 and every
  habit's `streak` as a literal `0` — it is now counted from the space's `habits.csv` (today
  included when the deck tick marked it done), and `null` when there is no history.
  `/monitor?scope=vitals` returns CPU/RAM/disk/uptime only, so the dashboards' 5 s poll no
  longer enumerates services and listening ports; `/bizops/invoices` gained `?limit=`,
  orders paid invoices newest-payment-first, and runs its sqlite read off the loop.
- **The daily briefing never makes a request wait for the LLM.** A first-run `GET
  /api/deck/briefing` returned only after the model polish (measured past 4 minutes; the
  desktop proxy cuts at 15 s, so the card said "couldn't load"). It now serves the
  facts-only briefing at once and polishes in the background. `POST /briefing/regenerate`
  returns `202` immediately instead of holding the request through the model call, and a
  press during a background refresh joins it instead of queuing a second LLM call. Every
  response carries `refreshing: true|false` so clients poll until the new one lands.
- **The daemon no longer runs at below-normal priority.** Its Task Scheduler task had no
  `<Priority>`, so Windows ran it at 7 — BELOW_NORMAL CPU and LOW I/O — and every child
  inherited it. On a busy machine that starved the brain: the deck's CPU/RAM/Disk snapshot
  took 18–42 s inside the daemon against 0.3 s in a normal process, while trivial routes
  still answered in milliseconds. Both task definitions now set priority 5, and the daemon
  raises itself to normal at startup, so an existing install heals without a reinstall.
- **A habit ticked on the deck is now written to the space's `habits.csv`.** The tick only
  stamped the job's `last_run`, which holds a single day, so a streak kept by tapping the
  deck reset daily and `navig habit streak` never saw it. A value already logged from the
  CLI for today is kept. `habits.csv` is now replaced atomically; it was truncated and
  rewritten in place, so an interrupted write could lose the whole history.
