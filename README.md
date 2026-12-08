# rclone-seamless

Background two-way sync for [rclone](https://rclone.org) remotes on Linux, built on
`rclone bisync` and systemd. It works with OneDrive, Google Drive, Dropbox, Nextcloud, S3,
Proton Drive and any other rclone backend, and adds a system tray icon to control it.

The aim is to make a cloud folder on Linux feel like the official clients on Windows and macOS:
files sync on their own, the last changes are saved before shutdown, and a tray icon shows
the state.

<p align="center">
  <img src="docs/screenshots/settings-folders.png" width="720" alt="Settings window listing three synced folders (OneDrive, Google Drive and Dropbox) with their last sync status">
</p>

## Features

- **Automatic sync** of one or more folder pairs, every 10 minutes by default (set per pair).
- **Sync at logout, shutdown and reboot.** A notification explains why shutdown is waiting.
  It never stops the shutdown: a dead or stalled connection is abandoned quickly, and anything
  left over syncs at the next login.
- **Sync after waking from sleep**, as soon as the network is back.
- **Tray icon** with:
  - a badge for syncing, failed and paused;
  - left-click to sync now;
  - **Sync, then sleep**, which suspends only after a successful sync;
  - open the folder, view the live log, pause automatic sync, open Settings.

  <img src="docs/screenshots/tray-menu.png" width="300" alt="Tray menu: status line, Sync all now, Sync all then sleep, one submenu per folder with its last sync time, Show sync log, Pause automatic sync, Settings, Quit">
  <br>
  <img src="docs/screenshots/tray-states.png" width="480" alt="The tray icon in its four states: up to date (no badge), syncing (blue arrow badge), sync failed (red exclamation badge), paused (grey pause badge)">

- **Settings window** to add, edit and remove synced folders (with folder pickers for both this
  computer and the cloud), choose the interval and conflict rule, and turn features on or off.
  You can also edit a plain config file by hand.
- **Safe by default:**
  - an `RCLONE_TEST` marker must exist on both sides, so it never syncs against an empty or
    unmounted folder;
  - conflicts keep both copies (`file.conflict1`);
  - interrupted runs recover on their own;
  - rclone's built-in limit stops any run that would delete more than half the files;
  - one sync per pair at a time: timer, manual, wake and shutdown runs wait for each other.
- **Plain systemd user units.** No custom daemon, logs go to the journal, and you can inspect
  everything with `systemctl --user`.

Tested on KDE Plasma 6 (Wayland). It should work on any desktop with a StatusNotifierItem tray
(GNOME needs the AppIndicator extension) and on any systemd-based distro.

## Why there's no automatic sync *before* sleep

When the system goes to sleep, NetworkManager takes the network down as soon as logind announces
it. That is the same moment any "delay sleep" hook gets told, so a sync started then races the
network going away and usually loses. Use **Sync, then sleep** from the tray instead: it syncs
first and suspends only once the sync has finished.

## Install

### Arch Linux (AUR)

```bash
paru -S rclone-seamless-git
```

A PKGBUILD is in [`packaging/arch`](packaging/arch/PKGBUILD).

### Anywhere else (pipx)

Requirements: Python ≥ 3.11, rclone, systemd, `notify-send` (libnotify). PyQt6 comes from pip,
or use your distro's package.

```bash
pipx install git+https://github.com/MakrisJr/rclone-seamless.git
```

## Quick start

1. Connect your cloud account to rclone if you haven't yet, for example for OneDrive:
   ```bash
   rclone config
   ```
2. Open the Settings window, from the app menu ("Seamless rclone" → Settings) or with:
   ```bash
   rclone-seamless settings
   ```
3. On **Synced folders**, click **Add…** and pick a folder on this computer, the cloud account
   and the folder in the cloud. Then click **Save**.

   <img src="docs/screenshots/folder-dialog.png" width="520" alt="Edit synced folder dialog: local folder with Browse, cloud account dropdown with New remote, cloud folder with Browse, name, optional own interval, and the rule for files changed on both sides">

   Before the first sync of a new folder, the window lists the files it will copy and asks you to
   confirm. The first sync merges both sides and deletes nothing. Saving then starts the
   background sync, the shutdown and wake syncs, and the tray icon.

### Without the window

```bash
rclone-seamless init
```
```bash
$EDITOR ~/.config/rclone-seamless/config.toml
```
```bash
rclone-seamless setup
```

`setup` does the same checks, preview and confirmation in the terminal. After editing the config
by hand later, run `rclone-seamless apply`.

## Configuration

Everything below can be changed on the Settings window's **General** tab or per folder, or by
hand in the config file.

<img src="docs/screenshots/settings-general.png" width="640" alt="General settings: sync interval, sync at logout/shutdown/restart, sync after waking from sleep, failure notifications, show tray icon, current shutdown sync time limit, tray icon name">

The file is `~/.config/rclone-seamless/config.toml`. The Settings window reads and writes this file. When it
saves, it rewrites the file in a standard layout, so comments you added by hand are dropped. The
previous version is kept as `config.toml.bak`.

```toml
[general]
interval = "10min"          # systemd time span: 5min, 1h, ...
sync_on_shutdown = true
sync_on_wake = true
notify_on_failure = true
tray = true
# icon = "folder-cloud"     # any theme icon name; default is the bundled icon

[[pair]]
name = "onedrive"           # used in unit names: a-z 0-9 - _
local = "~/OneDrive"
remote = "onedrive:Documents"
# interval = "5min"
# check_access = true
# conflict_resolve = "newer"   # none | newer | older | larger | smaller | path1 | path2
# extra_args = ["--exclude", "*.tmp"]

[[pair]]
name = "photos"
local = "~/Pictures/Cloud"
remote = "gdrive:Photos"
interval = "30min"
```

## Commands

| Command | What it does |
| --- | --- |
| `rclone-seamless settings` | Open the Settings window |
| `rclone-seamless init` | Write an example config |
| `rclone-seamless setup [PAIR…] [--yes]` | First sync, then install and start the services |
| `rclone-seamless apply` | Update the services after editing the config |
| `rclone-seamless sync NAME` / `--all` | Sync now in the foreground. `--dry-run` previews; extra rclone flags go after `--` |
| `rclone-seamless status` | Last result and next run for each pair |
| `rclone-seamless uninstall` | Stop and remove the services. Config and files are kept |

## How it works

| Unit | Purpose |
| --- | --- |
| `rclone-seamless@NAME.service` | One `rclone bisync` run for a pair |
| `rclone-seamless@NAME.timer` | Runs it 1 min after login, then every *interval* |
| `rclone-seamless-shutdown@NAME.service` | Does nothing at start. Its stop action is the final sync at logout or shutdown, ordered before the desktop shell exits so the notification is visible |
| `rclone-seamless-wake.service` | Listens for resume from sleep on logind, waits for the network, then starts a sync |
| `rclone-seamless-tray.service` | The tray icon |

Logs:

```bash
journalctl --user -u 'rclone-seamless*'
```

### Giving the shutdown sync more time

systemd gives your whole user session **2 minutes** to stop at shutdown, and that also limits the
final sync. To allow up to 30 minutes, which is systemd's own hard limit for a shutdown, run once:

```bash
sudo mkdir -p /etc/systemd/system/user@.service.d
```
```bash
printf '[Service]\nTimeoutStopSec=30min\n' | sudo tee /etc/systemd/system/user@.service.d/rclone-seamless-timeout.conf
```
```bash
sudo systemctl daemon-reload
```

This applies to every user service, so another service that hangs at shutdown could also delay
it by up to 30 minutes instead of 2.

## Things to know

- `rclone bisync` is one of rclone's newer commands. Keep backups of anything irreplaceable, and
  preview with `rclone-seamless sync NAME --dry-run` when in doubt.
- **Don't sync live databases** that an app keeps open: a Zotero or Thunderbird profile, browser
  profiles, `.sqlite` files in use. Sync tools copy them mid-write. Sync exports or attachments
  instead. For example, keep Zotero's data directory local and put only linked attachments in
  the synced folder.
- If a run ever stops with "must run --resync", check what changed with `--dry-run` and then run:
  ```bash
  rclone-seamless sync NAME -- --resync
  ```

## Screenshots

The images in `docs/screenshots/` use demo folders and accounts, and are generated with:

```bash
python3 tools/screenshots.py
```

On KDE Plasma with Spectacle and numpy installed, each window briefly appears on screen and is
captured with its title bar and shadow, so don't click anything while it runs. Every capture is
checked to really contain the app's window, and is deleted and retried if it doesn't.
`--flat` renders the windows without decorations and never shows anything on screen. Neither
mode touches rclone, systemd or your config.

## License

GPL-3.0-or-later. Not affiliated with rclone, Microsoft, Google or any storage provider.
