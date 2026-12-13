- **A failed standing-goal cycle no longer erases what the goal had learned.** The error used
  to replace the goal's last report, which is the only thing the next cycle is given; it now
  goes to its own field (`last_error`, shown by `navig goal show`) and the last good report stays.
- **Goal cycles get 16 agent turns instead of 8** (`missions.goal.max_iterations`). A wide goal
  ran out of turns mid-survey, the cycle counted as failed, and three in a row stop a goal.
- **A goal's `STATUS: DONE` line is read even with a note after it.** The cycle prompt showed
  the line with a note in brackets, and a line copied that way was read as CONTINUE, so the
  goal could never finish. The prompt now asks for a bare line and both forms parse.
- **A goal cycle that times out is recorded and reported.** It used to leave no record and no
  message, and held the goal's claim for 45 minutes while the retry logged success.
- **Goal reports are cut on a line, with a note saying so**, never mid-word.
