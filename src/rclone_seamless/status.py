"""The outcome of each pair's last sync, kept on disk so it survives a reboot.

systemd forgets a unit's last run when the user manager restarts, so after a reboot the tray had
nothing to show until the first timer run. Every sync (timer, manual, wake and shutdown) records
its outcome here, and the tray and Settings window read it back.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from . import APP_ID

SYNCED, FAILED, OFFLINE = "synced", "failed", "offline"


@dataclass
class Record:
    outcome: str                      # SYNCED, FAILED or OFFLINE (skipped: no network)
    time: float                       # when that run ended, seconds since the epoch
    last_synced: float | None = None  # the last run that succeeded
    rc: int = 0                       # rclone's exit code, for FAILED


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / APP_ID / "status"


def path(name: str) -> Path:
    return state_dir() / f"{name}.json"


def read(name: str) -> Record | None:
    try:
        d = json.loads(path(name).read_text())
        return Record(outcome=str(d["outcome"]), time=float(d["time"]),
                      last_synced=float(d["last_synced"]) if d.get("last_synced") else None,
                      rc=int(d.get("rc", 0)))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write(name: str, outcome: str, rc: int = 0, now: float | None = None) -> Record:
    """Record a run's outcome, keeping the time of the last successful sync."""
    now = time.time() if now is None else now
    prev = read(name)
    last_synced = now if outcome == SYNCED else (prev.last_synced if prev else None)
    rec = Record(outcome, now, last_synced, rc if outcome == FAILED else 0)
    d = state_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=f".{name}.", suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(rec), f)
        os.replace(tmp, path(name))
    except OSError:
        pass  # status display only; never fail a sync over it
    return rec


def forget(name: str) -> None:
    path(name).unlink(missing_ok=True)


def merge(rec: Record | None, unit_failed: bool, started: float, finished: float) -> Record | None:
    """Combine the file with what systemd knows about the service's last run (seconds since the
    epoch, 0 if none since boot). If that run didn't write the file (it crashed, was killed, or
    ran an older version), go by systemd's result."""
    if finished and (rec is None or rec.time < started):
        if unit_failed:
            return Record(FAILED, finished, rec.last_synced if rec else None)
        return Record(SYNCED, finished, finished)
    return rec


def when(t: float) -> str:
    dt = datetime.fromtimestamp(t)
    today = datetime.now().date()
    if dt.date() == today:
        return dt.strftime("%H:%M")
    if (today - dt.date()).days == 1:
        return dt.strftime("yesterday %H:%M")
    return dt.strftime("%d %b %H:%M")


def describe(rec: Record | None) -> str:
    """Short text for menus and lists, e.g. 'synced 14:02'."""
    if rec is None:
        return "never synced"
    if rec.outcome == SYNCED:
        return f"synced {when(rec.time)}"
    if rec.outcome == FAILED:
        return f"failed {when(rec.time)}"
    last = f"last synced {when(rec.last_synced)}" if rec.last_synced else "never synced"
    return f"offline at {when(rec.time)}, {last}"
