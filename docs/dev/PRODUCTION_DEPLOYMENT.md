# Production Deployment

How to run the NAVIG daemon as a supervised service on a machine you keep on, check that it
is healthy, update it, and remove it. Every `navig` command on this page is checked against
the CLI by the test suite.

## 1. Before you install

```bash
navig --version          # the version you are about to run as a service
navig doctor             # a ✓ means verified healthy; fix anything else first
navig config validate    # the configuration parses and is complete
```

Secrets belong in the vault, not in configuration files. `navig vault list` shows what is
stored.

## 2. Back up first

```bash
navig backup export --encrypt            # configuration, encrypted
navig backup export --brain --encrypt    # also this install's state: databases, memory, sessions, license
```

Keep the archive off the machine. See [CONFIG_BACKUP.md](../user/CONFIG_BACKUP.md) for
restore.

## 3. Install the service

```bash
navig service install
```

The method is chosen for the platform:

| Platform | Method |
|---|---|
| Linux | a systemd user service named `navig-agent` (system-wide when run as root) |
| Windows | NSSM when it is installed and the shell is elevated, otherwise Task Scheduler |
| macOS | a LaunchAgent labelled `run.navig.daemon` |

Options:

```bash
navig service install --method systemd    # or: nssm, task
navig service install --no-start          # install, start later
navig service install --gateway           # include the gateway server
navig service install --no-bot            # leave the Telegram bot out
```

An option you do not pass keeps its current setting, so re-running the installer to repair a
service does not switch the gateway off. On a first install the Telegram bot is on and the
gateway is off.

## 4. Check that it is running

```bash
navig service status
navig service status --json     # for scripts
navig service logs -n 100
navig doctor
```

With the gateway enabled, it answers a health check on port 8789 by default:

```bash
curl -s http://127.0.0.1:8789/health
```

On Linux the service manager's own view is the second opinion:

```bash
systemctl --user is-active navig-agent
```

A daemon started by hand, outside the service manager, still answers the health check, so
check both.

## 5. Day-to-day

```bash
navig service restart
navig service stop
navig service start
navig service logs -f           # follow
navig service config            # show ~/.navig/daemon/config.json
navig service config --edit
```

If the machine runs a cleanup job that kills orphaned processes, give it the daemon's
process ids to spare:

```bash
navig service pids --plain
```

## 6. Update and roll back

```bash
navig update check
navig update run --dry-run      # show the plan
navig update run                # install, then restart the daemon on the new code
navig update rollback 2.4.15    # a specific earlier version
```

`navig update run` rolls back on its own when the update fails; `--no-rollback` turns that
off, and `--no-restart` leaves the running daemon on the old code.

## 7. Remove

```bash
navig service uninstall
navig service uninstall --admin    # when the daemon runs elevated
```

Uninstalling removes the service registration. It does not delete configuration or data.

## 8. When it does not start

```bash
navig service start --foreground   # run in this terminal and read the error
navig service logs -n 200
navig doctor
navig paths                        # where the log and configuration directories are
```

See [troubleshooting.md](../user/troubleshooting.md) for specific errors.

## See also

- [INSTALL_GUIDE.md](../user/INSTALL_GUIDE.md) — installing NAVIG itself
- [HANDBOOK.md](../user/HANDBOOK.md) — every command
