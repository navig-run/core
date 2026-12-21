# log

View a service's or a container's logs on the active host.

Common commands:
- `navig log show <service>` — the last 50 lines (nginx, php-fpm, mysql, app, …)
- `navig log show <service> --tail` — follow the log in real time
- `navig log run --rotate` — rotate and compress logs

Examples:
- `navig log show nginx --lines 100`
- `navig log show app --container myapp --since 10m`

For a file by path, use `navig file show /var/log/syslog --tail --lines 100`.

Tip:
- For app-specific logs, use `navig docker logs <container>` for containerized apps.
