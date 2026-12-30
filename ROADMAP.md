# NAVIG Roadmap

What works today, what we work on now, and what comes later. There are no dates, because they
would only be guesses. [CHANGELOG.md](CHANGELOG.md) is the record of what actually shipped, and
[navig.run/roadmap](https://navig.run/roadmap) is the same list in plainer words.

---

## Shipped

**In the last releases**

- **Goals that work on websites** (3.40): a goal with permission for a site does the steps there and stops before the last click
- **NAVIG Browser** (3.40): menu, settings, downloads, closed tabs, and tabs that come back after a restart
- **Calendar** (3.38): a year of plans in NAVIG OS and Telegram, with an agent that prepares ahead
- **Notification controls** (3.37): pause, digest, only-on-change and rate limits for every kind of message
- **Release slots** (3.37): updates on a systemd runtime are staged, health-checked and rolled back by themselves
- **One Feed** (3.35): every message NAVIG sends, with its files, in NAVIG OS
- **Webflows** (3.31): browser procedures learned from a demonstration and replayed with the same checks
- **Audio tools** (3.29): podcast cleanup, levelling, highlights and beat making under `navig audio`

**The foundation**

- **Spaces**: a folder with `.navig/` holding skills, agents, plans and memory (`navig space init`, `navig space doctor`)
- **Blocks**: installable outcomes; `navig apply <block>` proves the result with a verified receipt
- **Operations ledger**: every action hash-chained (`navig ledger verify`), with `navig undo` for reversible ones
- **Safety rails**: per-host locks between agents, and an approval gate for dangerous commands
- **Lighthouse**: reach your machine from Telegram or the Deck through your own Cloudflare edge, with no open port
- **Self-healing daemon**: supervised gateway and bot, heartbeat, and restarts that never touch another install
- **Plugins**: first-party plugins that extend `navig` ([navig-run/plugins](https://github.com/navig-run/plugins))
- **MCP server**: NAVIG's tools and resources for AI editors

## Now

Parts of these already work. They are not finished.

- **The same on every system**: autostart and updates on macOS and Linux that match Windows
- **One live overview**: `navig dashboard` works in the terminal; the desktop version is next
- **Standalone plugins**: every plugin installable and documented on its own
- **Harbor Bay**: more Spaces and Blocks, each with proof that it does what it says
- **LAN mesh, phase 1**: peers in one network sharing work, always falling back to local (preview)

## Next

- **Team spaces**: shared configuration and approvals for small teams
- **Remote backups**: local encrypted backups work today; next is sending them to S3 or Backblaze B2
- **Container workflows**: Docker Compose operations as Blocks with receipts
- **Mesh, phase 2**: peers in different networks, with mesh-token authentication

## Later

- **Cross-server orchestration**: one outcome coordinated across many hosts
- **Event-driven Blocks**: apply an outcome when a check fails or a schedule fires
- **Metrics retention**: keep and compare measurements over months
- **Incident runbooks**: detected outage, proposed Block, approved fix, all on the ledger

---

## How to influence the roadmap

- Open an issue or a discussion on [GitHub](https://github.com/navig-run/core/discussions)
- Sponsor development through [GitHub Sponsors](https://github.com/sponsors/navig-run)
- Contribute directly: see [CONTRIBUTING.md](CONTRIBUTING.md)

<!-- Last updated: December 2026 · NAVIG 3.40 · keep in step with `roadmap` in web/www/content/copy.ts -->
