"""Command-line entry point."""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys

from . import APP_ID, __version__
from .config import EXAMPLE, ConfigError, Pair, Settings, config_path, load
from . import sync as syncmod
from . import units

USER_TIMEOUT_HINT = f"""\
Note: systemd gives your whole user session 2 minutes to stop at shutdown, which also caps
the final sync. To allow up to 30 minutes (systemd's own shutdown limit), run once:

  sudo mkdir -p /etc/systemd/system/user@.service.d
  printf '[Service]\\nTimeoutStopSec=30min\\n' | sudo tee /etc/systemd/system/user@.service.d/{APP_ID}-timeout.conf
  sudo systemctl daemon-reload
"""


def confirm(question: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        print(f"{question} [refusing without a terminal; pass --yes]")
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def rclone(settings: Settings, *args: str, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run([settings.rclone, *args], capture_output=capture, text=True)


# ---------------- commands ----------------

def cmd_init(a) -> int:
    path = config_path()
    if path.exists():
        print(f"Config already exists: {path}")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EXAMPLE)
    print(f"Wrote an example config to {path}\n"
          f"Edit it (set local folder and remote for each [[pair]]), then run:  {APP_ID} setup")
    return 0


def needs_resync(settings: Settings, pair: Pair) -> tuple[bool, str]:
    r = subprocess.run(syncmod.bisync_command(settings, pair, ["--dry-run"]), capture_output=True, text=True)
    out = r.stdout + r.stderr
    return (r.returncode != 0 and "--resync" in out), out


def setup_pair(settings: Settings, pair: Pair, assume_yes: bool) -> bool:
    print(f"\n== {pair.name}: {pair.local}  <->  {pair.remote}")
    if not pair.remote_is_local_path:
        remote_name = pair.remote.split(":", 1)[0] + ":"
        remotes = rclone(settings, "listremotes").stdout.split()
        if remote_name not in remotes:
            print(f"  rclone has no remote called {remote_name!r}. Create it with `rclone config` first.")
            return False
    r = rclone(settings, "mkdir", pair.remote)
    if r.returncode != 0:
        print(f"  cannot reach {pair.remote}:\n{r.stderr.strip()}")
        return False
    pair.local.mkdir(parents=True, exist_ok=True)

    if pair.check_access:
        marker = pair.local / "RCLONE_TEST"
        if not marker.exists():
            marker.touch()
            print(f"  created {marker} (access check marker; keep it)")
        r = rclone(settings, "touch", f"{pair.remote.rstrip('/')}/RCLONE_TEST")
        if r.returncode != 0:
            print(f"  could not create RCLONE_TEST on the remote:\n{r.stderr.strip()}")
            return False

    resync, out = needs_resync(settings, pair)
    if not resync:
        print("  already initialised (bisync history found).")
        return True

    print("  First sync: both sides will be merged. Nothing is deleted; files that differ\n"
          "  are copied so both sides end up with the newer version. Preview:")
    preview = subprocess.run(syncmod.bisync_command(settings, pair, ["--resync", "--dry-run"]),
                             capture_output=True, text=True)
    lines = [l for l in (preview.stdout + preview.stderr).splitlines() if "Skipped copy" in l or "Skipped" in l]
    for l in lines[:15]:
        print("   ", l.split(": ", 1)[-1] if ": " in l else l)
    if len(lines) > 15:
        print(f"    … and {len(lines) - 15} more")
    if not lines:
        print("    (no copies needed)")
    if not confirm("  Run the first sync now?", assume_yes):
        print("  skipped; run setup again when ready.")
        return False
    rc = subprocess.call(syncmod.bisync_command(settings, pair, ["--resync"]))
    if rc != 0:
        print(f"  first sync failed (exit {rc}).")
        return False
    print("  first sync done.")
    return True


def cmd_setup(a) -> int:
    try:
        settings = load()
    except ConfigError as e:
        print(e)
        return 1
    if not shutil.which(settings.rclone):
        print(f"rclone not found ({settings.rclone}). Install rclone first.")
        return 1
    if not settings.pairs:
        print(f"No [[pair]] in {config_path()}.")
        return 1
    pairs = [settings.pair(n) for n in a.pairs] if a.pairs else settings.pairs
    ok = all([setup_pair(settings, p, a.yes) for p in pairs])
    if not ok:
        print("\nSome pairs are not ready; fix the above and run setup again. Units were not changed.")
        return 1
    print()
    units.apply(settings)
    print("\nDone. Syncing in the background" +
          (", with a tray icon." if settings.tray else "."))
    if settings.sync_on_shutdown:
        print("\n" + USER_TIMEOUT_HINT)
    return 0


def cmd_apply(a) -> int:
    try:
        settings = load()
    except ConfigError as e:
        print(e)
        return 1
    units.apply(settings)
    return 0


def cmd_sync(a) -> int:
    try:
        settings = load()
    except ConfigError as e:
        print(e)
        return 1
    if a.all:
        pairs = settings.pairs
    elif a.name:
        pairs = [settings.pair(a.name)]
    else:
        print("give a pair name or --all")
        return 2
    extra = list(a.rclone_args)
    if a.dry_run:
        extra.append("--dry-run")
    rc = 0
    for p in pairs:
        rc = syncmod.run(settings, p, extra, shutdown=a.shutdown) or rc
    return rc


def cmd_status(a) -> int:
    try:
        settings = load()
    except ConfigError as e:
        print(e)
        return 1
    for p in settings.pairs:
        svc = f"rclone-seamless@{p.name}.service"
        show = units.systemctl("show", svc, "-p", "ActiveState", "-p", "Result",
                               "-p", "InactiveEnterTimestamp").stdout
        info = dict(l.split("=", 1) for l in show.splitlines() if "=" in l)
        timer = units.systemctl("list-timers", "--no-legend", f"rclone-seamless@{p.name}.timer").stdout.split()
        nxt = " ".join(timer[:4]) if timer else "timer not active"
        last = info.get("InactiveEnterTimestamp") or "never"
        state = "syncing now" if info.get("ActiveState") in ("activating", "active") else info.get("Result", "?")
        print(f"{p.name}: {p.local} <-> {p.remote}\n  last run: {last} ({state})\n  next run: {nxt}")
    return 0


def cmd_uninstall(a) -> int:
    units.uninstall()
    return 0


def cmd_tray(a) -> int:
    from .tray import main
    return main()


def cmd_wake(a) -> int:
    from .wake import main
    return main()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog=APP_ID, description="Background two-way sync for rclone remotes, with a tray icon.")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="write an example config file").set_defaults(fn=cmd_init)

    p = sub.add_parser("setup", help="first sync for each pair, then install and start the services")
    p.add_argument("pairs", nargs="*", help="only these pairs (default: all)")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask before the first sync")
    p.set_defaults(fn=cmd_setup)

    sub.add_parser("apply", help="update services after editing the config").set_defaults(fn=cmd_apply)

    p = sub.add_parser("sync", help="sync now (in the foreground); extra rclone flags go after --")
    p.add_argument("name", nargs="?", help="pair name")
    p.add_argument("--all", action="store_true", help="sync every pair")
    p.add_argument("--dry-run", action="store_true", help="show what would change")
    p.add_argument("--shutdown", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_sync)

    sub.add_parser("status", help="last and next sync for each pair").set_defaults(fn=cmd_status)
    sub.add_parser("uninstall", help="stop and remove the services (keeps config and files)").set_defaults(fn=cmd_uninstall)
    sub.add_parser("tray", help="run the tray icon (normally started by its service)").set_defaults(fn=cmd_tray)
    sub.add_parser("wake-listener", help=argparse.SUPPRESS).set_defaults(fn=cmd_wake)

    argv = list(sys.argv[1:] if argv is None else argv)
    passthrough: list[str] = []
    if "--" in argv:  # everything after -- goes to rclone untouched
        i = argv.index("--")
        argv, passthrough = argv[:i], argv[i + 1:]
    a = ap.parse_args(argv)
    a.rclone_args = passthrough
    try:
        return a.fn(a) or 0
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
