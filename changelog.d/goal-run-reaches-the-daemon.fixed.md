- **`navig goal run` reaches the running daemon again.** Its liveness probe expected an envelope
  the status route never sends, so a manual cycle always ran inside the CLI process: unaudited,
  with no Telegram screenshot, writing the daemon's mission store from outside. A manual run of a
  build goal now also waits the build goal's own time limit, and a cycle that does run outside
  the gateway still writes its audit lines.
