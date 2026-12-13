- **`navig doctor` → Daemon freshness is honest about a pip-installed daemon.** A
  daemon running the installed build records `install: pip` + version and **never a
  commit**, so "no commit" reached the branch that told the operator to *"restart once to
  enable tracking"* — advice a restart can never satisfy (it writes the same
  `install: pip`, no commit), which made the row permanently unfixable and so easy to
  skim past. It now compares what is actually verifiable: the two versions, then the
  build's own files against the newest commit touching `core/navig` — green when the
  build is newer, `STALE … predates core changes` when it is not, and the old message
  only for a daemon that recorded nothing at all.
