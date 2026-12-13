# Windows context menus

`navig system context-menu` inspects and manages the commands Windows Explorer adds
to the right-click menu — for files, folders, folder backgrounds, drives and the
navigation pane — and records every change so it can be undone.

It is a manager, not a cleanup script: the inventory is discovered from the registry
on every run, a profile is *resolved* against that inventory, and applying a profile
goes through a transaction that snapshots the values it replaces.

## Where things are

| Piece | Path |
|---|---|
| Engine (discovery, policy, transactions) | `navig/contextmenu/` |
| Generated tool catalogue | `navig/contextmenu/tool_catalog.py` (regenerate with `core/tools/gen_tool_catalog.py`) |
| CLI | `navig/commands/context_menu_cmd.py` (mounted as `navig system context-menu`) |
| MCP tools | `navig/mcp/tools/contextmenu.py` (`desktop_context_menu_*`) |
| NAVIG OS API | `navig/gateway/deck/routes/contextmenu.py` (`/api/deck/contextmenu/*`) |
| UI | `apps/os/apps/webui/src/renderer/components/context-menus/ContextMenusPanel.tsx`, mounted in Settings › Developer (that page is shown when developer mode is on; the CLI and MCP surfaces are always available) |
| Anchor | palette: `apps/anchor/src/command/Command.tsx` · settings: `apps/anchor/src/settings/ContextMenuPane.tsx` |
| Evidence (snapshots, recovery scripts) | `~/.navig/contextmenu/` |

These are thin adapters over one engine. A change to *what may be modified* belongs
in `navig/contextmenu/`, never in a surface.

## How a change is applied

1. **Inventory** — read-only. Verbs under `Software\Classes\*`, `AllFilesystemObjects`,
   `Directory`, `Folder`, `Directory\Background`, `Drive`, the known-folder CLSIDs, the
   legacy `shellex\ContextMenuHandlers` lists, packaged (MSIX) registrations and the
   `UserChoice` ProgIDs. MUI labels (`@shell32.dll,-8506`) are resolved through
   `SHLoadIndirectString`; nothing is loaded as code and nothing is executed.
2. **Plan** — a profile's intents are matched against *this* machine. Every intent that
   matches nothing, and every item whose program is not installed, is reported as
   skipped with a reason.
3. **Capture** — the pre-state of every value (and whether its key existed) is written
   to `~/.navig/contextmenu/snapshots/` **before** the first write, together with a
   standalone PowerShell recovery script.
4. **Apply** — one registry value per edit. Idempotent: applying twice converges.
5. **Verify** — every value is read back and compared. A transaction is only reported
   as `verified` when the read-back matches.
6. **Rollback** — the inverse of the captured state, refused when the live registry has
   drifted since (something else changed it), and refused twice for the same
   transaction.

## What the mechanisms are

Hiding and renaming never touch a vendor's key. Both write a **per-user override** in
`HKCU\Software\Classes\<same path>`:

- **hide a static verb** → `LegacyDisable` (presence disables the verb)
- **rename a static verb** → the `MUIVerb`/default value only; the vendor's `command`
  subtree stays in HKLM and keeps being merged into HKCR
- **hide a COM handler** → the CLSID goes on the per-user
  `Shell Extensions\Blocked` list, in both registry views
- **unhide** → delete the override value again, and delete the override *key* when it
  is now empty and the transaction ledger proves NAVIG created it. Provenance comes
  from the recorded `before` snapshot, not from the key's shape, so a per-user key that
  existed before NAVIG ran is never removed.
- **no uninstall, no COM unregistration, no permission change**

Deleting the override restores the vendor's registration exactly, which is what makes
rollback a value write rather than a repair job.

A registered command that asks Windows for elevation *when it runs* is flagged
`elevates` in the plan (today: `Change Icon`, which uses Easy Context Menu's own
elevating command). Registering it needs no administrator — `plan` and the OS panel say
so explicitly, so the first UAC prompt is not a surprise.

### No administrator, ever

Every write targets `HKCU`. Hides, renames and the `NAVIG Tools` submenu are all
per-user overrides of machine-wide registrations, so a standard Windows account can
install and change the menu with no elevation prompt — and `test_every_edit_stays_in_
the_current_user_hive` fails the build if a future edit reaches for `HKLM`.

`NAVIG Tools` is one cascade level deep (`…\shell\NavigTools\shell\<item>\command`) —
the shape Explorer is proven to render, and the same shape the devtools `Compress`
submenu uses. Every item is labelled by its **action** (`Open with Visual Studio`,
`Copy Full Tree`, `Warp`) with no group prefix: the group orders the keys so related
commands stay adjacent, and a menu reads as actions rather than as a taxonomy. A *nested*
`SubCommands` submenu is deliberately avoided because nothing guarantees the shell
recurses, and if it does not the submenu opens empty.

Packaged (MSIX) extensions are inventoried per package and are **not** modifiable here:
visibility is owned by the package.

## Profiles

`windows-default`, `developer-optimized`, `minimal`, and any custom profile saved under
`~/.navig/contextmenu/profiles/custom.json`.

A profile is data — a list of intents such as `hide label:Open Git GUI here` or
`rename id:HKLM|AllFilesystemObjects/shell/shred.bleachbit → Destruct (BleachBit)`. It
names *what* it means, not *where* it lives, so a profile written on one machine cannot
describe a registry path that does not exist on another. Importing one never applies it.

## Install it (no administrator)

```powershell
navig system context-menu install --yes        # the whole policy, one command
```

`install` is `apply --profile developer-optimized` under the name people use; it
snapshots, writes, verifies and prints the rollback command. It is the same engine and
the same confirmation gate as `apply`, so it never writes anything you have not been
shown. To undo: `navig system context-menu rollback --yes`.

The same capability is in NAVIG OS, with no developer mode required: **System → Windows
context menus** shows the counts, the current findings with one-click *Hide*, a *Preview*
→ *Apply* for the profile, and *Undo last change*. The full per-entry view (labels,
registries, complete diff) lives in **Settings → Developer**.

## Reading and changing

```powershell
navig system context-menu audit --json            # full inventory + diagnostics
navig system context-menu list --broken           # what no longer resolves
navig system context-menu show "Open with Code"
navig system context-menu plan --profile developer-optimized
navig system context-menu diff --json
navig system context-menu install --yes           # or: apply --yes
navig system context-menu verify
navig system context-menu rollback --yes
navig system context-menu status --json
```

Mutating commands require `--yes`; the MCP tools of the same capability require
`confirm: true` and are classified `dangerous`, so the approval gate holds them; the
HTTP routes additionally refuse callers that are not on this machine.

## The tools behind the menu — one inventory, one switch

Five NAVIG menus can exist on one machine: the managed `NAVIG Tools` submenu, plus the
four the devtools installer deploys from `%LOCALAPPDATA%\Navig\devtools`
(`Compress`, `Copy Structure`, `DevTools`, `Unlock File`). `tools` is the single view of
all of them, including the engine those commands call:

```powershell
navig system context-menu tools            # engine, manifest, legacy menus, managed items
navig system context-menu tools --json
```

It reports the deployed engine and manifest, each legacy menu with the shell classes it
is registered in, the count of managed items, and any legacy command whose label the
managed submenu already provides (a duplicate worth hiding, never hidden automatically).

## The catalogue: every tool, sorted, generated

`NAVIG Tools` is not a hand-written list. `navig/contextmenu/tool_catalog.py` is generated
from the deployed devtools manifest
(`registry/spaces/devtools-space/bin/menu.manifest.json`), the committed command manifest
(`core/generated/commands.json`) and the vendor registrations the profile folds in:

```powershell
cd core
py -3.13 tools/gen_tool_catalog.py          # rewrite the catalogue
py -3.13 tools/gen_tool_catalog.py --check  # fail if the committed file is stale
```

Every row carries `id, label, command, contexts, requires, risk, elevates, category` plus
search keywords. The menu stays **one level**: the category orders the registry keys
(`01_Open_…`, `02_Edit_…` … `09_Tweaks`) so related actions are adjacent, and the label is
the action. Order: open → edit → convert → clipboard → git → network → dev →
diagnostics → tweaks.

**Two sibling roots, because Windows caps one cascade at 16 items.** A measured fact, not
a preference: a test cascade of 25 registry items produced a submenu of exactly 16 in the
`IContextMenu` probe below. NAVIG's toolbox is bigger, and a *nested* cascade is the shape
that deadlocked the probe, so the categories split across two one-level menus:

| Root | Categories |
|---|---|
| `NAVIG Tools` (`NavigTools`) | open · edit · convert |
| `NAVIG Actions` (`NavigActions`) | clipboard · git · network · dev · diagnostics · tweaks |

`navig/contextmenu/inventory.py` owns the mapping and `MENU_ITEM_CAP = 16`; the planner
fills each `(root, context)` pair in catalogue order and reports every item past the cap as
a skipped operation with the reason, instead of letting Windows silently drop it.

`tools --json` lists every row with its contexts, required program, live state
(`shown`, `partial`, `not-registered`, `off`, `opt-in`, `missing-program`,
`missing-launcher`, `over-limit`, `palette-only`), the submenu it belongs to, and the
contexts it is registered in. `tools` prints the per-category roll-up and the launcher it
would use.

Rows the profile ships by default are registered by `apply`. Three network-mutating rows
— `Upload folder`, `Deploy to server`, `Scan with VirusTotal` — are `default=False` and
opt-in; Anchor's Settings pane has an **Add** button for each. Per-tool on/off needs no
profile edit:

```powershell
navig system context-menu hide "PowerShell 7" --yes     # catalogue tool or vendor entry
navig system context-menu unhide "PowerShell 7" --yes
```

A catalogue tool's off state is its absence plus a remembered override in
`~/.navig/contextmenu/tools.json`; `unhide` re-registers it through the same resolver
`apply` uses, so the program probe and placeholders are identical. `exec` runs one
catalogue tool exactly as its menu entry would — the path Anchor's palette takes, so the
palette and the right-click menu cannot drift:

```powershell
navig system context-menu exec "vendor.vscode" --target C:\path\to\file --dry-run --json
```

**One switch** hides or shows both NAVIG submenus without unregistering anything:

```powershell
navig system context-menu disable --yes    # LegacyDisable on the submenu root
navig system context-menu enable --yes     # removes the flag again
```

Both directions are transactions like every other change — captured, verified, listed in
`history`, undoable with `rollback`, and covered by the same recovery script. Items stay
registered while hidden, so `enable` restores exactly what was there. The same switch is
on the NAVIG OS card (System → Windows context menus: *Hide submenu* / *Show submenu*).

**Migration**: the engine and its manifest live in `%LOCALAPPDATA%`, outside every NAVIG
backup, so `migrate` keeps a copy under `~/.navig/contextmenu/legacy/<timestamp>/`
together with a SHA-256 per file:

```powershell
navig system context-menu migrate          # dry run: what would be archived
navig system context-menu migrate --copy   # write the archive
```

It is a copy, never a move: the live deployment keeps working for anyone whose legacy
menus are still registered, and nothing outside NAVIG's own data directory is written.
Comparing a later `migrate` against the archived hashes is how drift shows up.

The engine is its own surface too, and the two cross-reference: `devtools.ps1 doctor`
checks every tool its commands call (`7z`, `git`, `yt-dlp`, `npm`, `docker`, `ssh`, `scp`),
and `devtools.ps1 menu install|uninstall|migrate` remains the way to (re)deploy the four
legacy menus — it registers them, where `navig system context-menu` deliberately only
*hides* and *archives*.

**One menu (two roots).** The devtools space also installs `Copy Structure` and `DevTools`
as their own top-level menus. The `developer-optimized` profile folds both into NAVIG's
menus (`Copy Full Tree`, `Clone repos (clipboard)`, …) and hides the legacy roots, so the
machine shows NAVIG's Tools/Actions pair instead of four vendor menus. `Compress` is
deliberately **not** folded: 7-Zip's own shell extension already provides a richer archive
menu, so NAVIG's thin wrapper is hidden and the official one stays — one archiving menu,
not two.

Two more duplicates are folded rather than tolerated:

- **Easy Context Menu's own `Tools` submenu** (`HKLM\…\Directory\Background\shell\Z002AAC`,
  holding *Reduce Memory* and *Copy IP*) was a third menu next to NAVIG's two on the
  desktop/folder background. Both commands are registered verbatim under `NAVIG Actions`
  and the vendor root is hidden per user (`LegacyDisable`).
- **PowerToys File Locksmith** (`FileLocksmithExt`, CLSID `{84D68575-…}`) duplicates
  NAVIG's `Unlock File (Restart Manager)`. Hiding a COM handler means blocking its CLSID
  for the current user (`Shell Extensions\Blocked`), which the profile does; the feature is
  still one entry away under `NAVIG Actions`.
- TeraCopy's duplicate (`TeraCopy.Folder`) is already resolved by a per-user
  `LegacyDisable`; the probe reads back exactly one `TeraCopy` entry in the file, folder
  and background menus.

Re-applying a profile never removed items it stopped declaring, which template switching
needs, so there is a prune:

```powershell
navig system context-menu prune            # what would be removed
navig system context-menu prune --yes      # delete, journaled and undoable
```

It only touches NAVIG's own shape under the submenu (an item key holding a `command`
subkey and nothing else); anything a user added by hand is left alone.

## Per file type

Categories register a distinct `Navig<Category>` submenu under
`SystemFileAssociations\<extension>\shell`. The key is deliberately not `NavigTools`:
the same verb name in two shell classes shadows the less specific one, so a category root
must have its own name. Present: `Image`, `Audio`, `PDF`, `Video`, `Archive`, `Code`,
`Docs` — each with 3–6 tools. A tool whose program is missing is not registered, and a
category with no runnable tool is not registered at all, so the menu never offers a
command that cannot run.

```powershell
navig system context-menu categories                 # what this machine can offer
navig system context-menu categories --json
navig system context-menu categories --install --yes
```

The registered command is `… "<script>" "<action>" "%1"`. Explorer substitutes `%1`; it
does **not** substitute a literal `{TARGET}` — the first version of this module wrote
`{TARGET}` into the registry and every category tool failed on click.
`tests/contextmenu/test_categories.py` pins the placeholder. Helper scripts
(`audio.ps1`, `image.ps1`, `video.ps1`, `file.ps1`) are written to
`~/.navig/contextmenu/bin/` on install; nothing is written next to the user's files.

## Why the new Windows 11 menu opens tall (“Loading…” rows)

The Windows 11 menu renders **asynchronously**. It is sized for every shell extension it
may show, and each handler that has not answered yet is drawn as a `Loading...` row; as
handlers return, those rows are replaced or removed and the menu visibly collapses item by
item. It is a shell behaviour, not a NAVIG item: packaged-app “edit” handlers (Photos,
Notepad, …) and slow COM handlers are the usual suspects, and the first open after boot is
the worst because their DLLs are cold.

NAVIG can switch the shell to the classic (synchronous) menu with one reversible per-user
value. The classic menu draws nothing until every item is known, so there are no
placeholder rows — and it is the surface NAVIG's generated Tools/Actions menus and
file-type categories are verified on:

```powershell
navig system context-menu classic --yes        # use the classic, synchronous menu
navig system context-menu classic --off --yes  # restore the Windows 11 menu
```

It takes effect after Explorer restarts (`Stop-Process -Name explorer`; Windows restarts it
automatically). The switch is a single `HKCU` value, journaled like everything else, and
`rollback` (or `--off`) restores the modern menu exactly. Anchor's Settings › Context menu
pane carries the same switch.

## Recovery without NAVIG

Each applied transaction writes `~/.navig/contextmenu/recovery/recover-<id>.ps1`. It
restores the captured values with plain PowerShell (`Set-RegValue` / `Remove-RegValue`)
and works with Windows PowerShell 5.1, so it survives NAVIG being uninstalled or broken:

```powershell
pwsh -ExecutionPolicy Bypass -File "$env:USERPROFILE\.navig\contextmenu\recovery\recover-<id>.ps1"
```

It restores **menu registrations only**. It cannot recover a file that a destructive
command (Permanently Delete, BleachBit) already removed.

## Verifying what Explorer will actually show

The registry is necessary but not sufficient, so there is a way to ask the shell
itself. Get the item's `IContextMenu`, call `QueryContextMenu` into a `CreatePopupMenu`
handle, then walk it with `GetMenuItemCount` / `GetMenuStringW` / `GetSubMenu`. Two
gotchas, both learned the hard way:

- **Cascades are lazy.** A `SubCommands` submenu has one placeholder child until the
  shell receives `WM_INITMENUPOPUP` for it; call
  `IContextMenu2::HandleMenuMsg(WM_INITMENUPOPUP, hSubMenu, index)` before walking that
  level, and the real children appear. Without it, every cascade — including Explorer's
  own `Send to` — looks empty.
- **A COM handler's submenu stays empty even then.** `7-Zip >` is drawn by its DLL at
  display time, so the shell cannot enumerate it. That is the documented limit above,
  visible in the probe.

With that method the delivered menu was read back (2026-10-20) as: a PNG file →
`NAVIG Tools >` with 10 items and `Image >` with 5; a folder → `NAVIG Tools >` with 16 and
`NAVIG Actions >` with 15; a `.py` file → `Code >` with 5; the folder background/desktop →
only `NAVIG Tools` and `NAVIG Actions` (the EcMenu `Tools` root and File Locksmith are
absent on every surface). Every hidden entry was absent, every declared entry was present,
and each submenu stayed within the 16-item cap.
`core/tools/probe-menu.ps1` is that probe, run with Windows PowerShell in STA:

```powershell
powershell.exe -NoProfile -STA -File core\tools\probe-menu.ps1 -Path C:\path\to\file.png
powershell.exe -NoProfile -STA -File core\tools\probe-menu.ps1 -Path C:\path\to\folder -Background
```

**One limit of the probe itself:** the background-menu object accepts
`WM_INITMENUPOPUP` and returns `S_OK` without populating a registry cascade (Explorer does
that with a real menu window), so the probe reports the background roots but not their
children and says so. For that one surface the registry/`tools --json` read-back is
authoritative: the folded items and the hidden roots are verified there.

## Limits worth knowing

- A COM handler draws its own items at run time; the inventory shows the handler, not
  the commands inside it. Hiding the handler hides all of them.
- **A registry cascade renders at most 16 items.** Measured with the probe: 25 registered
  items produced a 16-item submenu. That is why the toolbox is two sibling roots (Tools and
  Actions) and why `MENU_ITEM_CAP` is enforced in the planner instead of trusted to the
  shell.
- **Nested cascades are not used.** A two-level `SubCommands` menu deadlocked the
  `IContextMenu` probe on this machine (`HandleMenuMsg`/`WM_INITMENUPOPUP` never
  returned). The menu is one level; the categories are the organising axis instead.
- An **`ExplorerCommandHandler` verb registered in HKLM ignores a per-user
  `LegacyDisable` shadow.** TeraCopy registers the same CLSID as both `TeraCopy` and
  `TeraCopy.Folder`; the shadow is written and reported as hidden, and Explorer still
  renders both. Blocking the CLSID per user works but hides TeraCopy entirely, so that
  remains a deliberate opt-in rather than the default.
- `AppliesTo` filters and shell policy can hide a registered verb, so registry state is
  necessary but not sufficient to predict what Explorer renders.
- Windows caches menus per process; a change appears in a newly opened menu (restarting
  Explorer is not required, but an already-open menu will not update).
- NAVIG's own legacy submenus (`Compress`, `Copy Structure`, `DevTools`, `Unlock File`)
  are installed from `registry/spaces/devtools-space/bin/menu.manifest.json`. Re-running
  that installer recreates them and drops any per-user override applied to them; the
  manager detects them as NAVIG-owned and leaves them in place rather than duplicating
  them inside `NAVIG Tools`.
