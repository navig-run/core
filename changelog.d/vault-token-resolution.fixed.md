- **A Telegram bot token or user id stored in the vault is found again.** The vault lookup in
  `navig/messaging/secrets.py` called `.strip()` on the `SecretStr` the vault returns; that
  raised, the error was swallowed, and resolution always fell through to the environment, `.env`
  and `config.yaml`. It now unwraps with `reveal_secret`, so the documented vault-first order
  holds. If the vault holds an older token than `.env`, the vault token now wins.
- **`navig init` no longer says "Telegram token saved" when nothing stored it.** The marker file
  counted as a store on its own, and the result was never checked. The marker is now written only
  after the vault, `.env` or config took the token, and a failed save prints a warning with the
  command that stores it.
