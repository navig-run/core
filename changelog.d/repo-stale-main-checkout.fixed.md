- **`navig repo stale` now reports the checkout you are reading.** It deliberately skipped
  the primary worktree — the tree every file in the repo is read from — so a `fix/…` branch
  sitting 219 commits behind `origin/main` reported nothing while a session listed that
  checkout's modules as current. It now shows the branch, how far behind `origin/main` it
  sits and whether another session has it dirty, counts that as a finding, and the summary
  names where to read current code from instead (a fresh worktree or `origin/main`). When
  the lag cannot be measured (no shared history with `origin/main`), it says so rather than
  calling the checkout current.
