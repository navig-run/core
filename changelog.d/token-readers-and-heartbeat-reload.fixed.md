- **`navig brain telegram` and the Telegram capability check see a token kept in the vault or in
  `.env`.** Both read only `telegram.bot_token` from the config and `TELEGRAM_BOT_TOKEN` from the
  environment, so a bot running on a token stored with `navig vault set telegram/token` was
  reported as "no bot token configured". They now fall back to the same resolver the channel uses.
- **A changed heartbeat interval applies on config reload.** The reload path rebuilt the gateway's
  own config but left the running heartbeat on the values it started with until the daemon was
  restarted. The handler written for this was never registered and called a method the heartbeat
  runner does not have; it is removed, and the live reload path now hands the new `heartbeat`
  section to the runner, which uses it from the next cycle.
