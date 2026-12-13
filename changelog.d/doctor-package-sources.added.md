- **`navig doctor` says when installed code cannot be traced to a checkout or an index** — a
  regular (non-editable) `pip install <dir>` copies the code and only remembers the folder. On
  a shared workstation, 37 of 46 navig packages turned out to come from temporary folders and 9
  from folders that no longer existed, so nobody could tell what code `navig` was running; one
  scratch build of navig-browser changed rendering for every session. A new Runtime row reports
  each kind once (temporary / gone / unreadable record) with counts, names and the reinstall
  command, plus folders pip left behind (`~name`) when an uninstall died half-way. Warnings, not
  failures — the code still runs.
