"""Running one rclone bisync for a pair: locking, offline detection, notifications."""
from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

from . import APP_ID, notify, status
from .config import Pair, Settings

# Flags used for every run. Chosen for safety:
#  --check-access      refuse to sync unless RCLONE_TEST exists on both sides
#  --resilient/--recover  retry/repair after an interrupted run instead of demanding --resync
#  --conflict-loser num   the losing side of a conflict is kept as *.conflict1, never dropped
BASE_FLAGS = [
    "--create-empty-src-dirs",
    "--resilient", "--recover", "--max-lock", "5m",
    "--conflict-loser", "num",
    "--verbose",
]

# At shutdown: no fixed time limit, but give up fast on a dead or stalled connection.
SHUTDOWN_FLAGS = ["--contimeout", "30s", "--timeout", "2m", "--retries", "2", "--low-level-retries", "3"]

SHUTDOWN_MIN_SHOW_S = 2.5   # keep the "syncing before shutdown" popup readable


def bisync_command(settings: Settings, pair: Pair, extra: list[str] | None = None,
                   shutdown: bool = False) -> list[str]:
    cmd = [settings.rclone, "bisync", str(pair.local), pair.remote, *BASE_FLAGS,
           "--conflict-resolve", pair.conflict_resolve]
    if pair.check_access:
        cmd.append("--check-access")
    if shutdown:
        cmd += SHUTDOWN_FLAGS
    cmd += pair.extra_args
    cmd += extra or []
    return cmd


def runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/{APP_ID}-{os.getuid()}"
    d = Path(base) / APP_ID
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def has_network() -> bool:
    """True if there is a default route (IPv4 or IPv6). Cheap and works without NetworkManager."""
    try:
        with open("/proc/net/route") as f:
            next(f, None)
            for line in f:
                cols = line.split()
                if len(cols) > 2 and cols[1] == "00000000" and int(cols[3], 16) & 1:  # RTF_UP
                    return True
    except OSError:
        return True  # can't tell: let rclone try
    try:
        with open("/proc/net/ipv6_route") as f:
            for line in f:
                cols = line.split()
                if len(cols) >= 10 and cols[0] == "0" * 32 and cols[1] == "00" and cols[9] != "lo":
                    return True
    except OSError:
        pass
    return False


def wait_for_network(timeout_s: float = 120, step_s: float = 2) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if has_network():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(step_s)


class PairLock:
    """One sync per pair at a time: timer, manual, wake and shutdown runs wait for each other."""

    def __init__(self, name: str):
        self.path = runtime_dir() / f"{name}.lock"
        self.fd = None

    def __enter__(self):
        self.fd = open(self.path, "w")
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        self.fd.close()


def run(settings: Settings, pair: Pair, extra: list[str] | None = None, shutdown: bool = False,
        notify_failure: bool | None = None) -> int:
    """Run one bisync. Returns rclone's exit code (0 when skipped because offline)."""
    if notify_failure is None:
        notify_failure = settings.notify_on_failure

    note_id = None
    started = time.monotonic()
    if shutdown:
        note_id = notify.send(
            f"Syncing {pair.name} before shutting down…",
            "Your computer will log out / shut down as soon as this finishes.",
            icon="folder-sync", urgency="critical", want_id=True)

    with PairLock(pair.name):
        if not pair.remote_is_local_path and not has_network():
            print("No network; skipping. The next scheduled run will sync.", flush=True)
            rc = 0
            status.write(pair.name, status.OFFLINE)
        else:
            cmd = bisync_command(settings, pair, extra, shutdown)
            print("+ " + " ".join(cmd), flush=True)
            try:
                rc = subprocess.call(cmd)
            except FileNotFoundError:
                print(f"rclone not found ({settings.rclone}); install rclone or set [general] rclone",
                      file=sys.stderr)
                rc = 127
            status.write(pair.name, status.SYNCED if rc == 0 else status.FAILED, rc)

    if shutdown:
        if note_id:
            left = SHUTDOWN_MIN_SHOW_S - (time.monotonic() - started)
            if left > 0:
                time.sleep(left)
            if rc == 0:
                notify.send(f"{pair.name} synced", "Continuing shutdown.", icon="folder-cloud",
                            expire_ms=2500, transient=True, replace_id=note_id)
            else:
                notify.send(f"{pair.name}: sync failed (exit {rc})",
                            "Shutting down anyway; changes will sync at next login.",
                            icon="dialog-warning", expire_ms=5000, replace_id=note_id)
        return 0  # never get in the way of shutting down

    if rc != 0 and notify_failure:
        notify.send(f"{pair.name}: sync failed (exit {rc})",
                    f"See: journalctl --user -u rclone-seamless@{pair.name} -n 50",
                    icon="dialog-warning")
    return rc
