"""Preparing a folder pair for its first sync. Shared by `setup` (CLI) and the Settings window."""
from __future__ import annotations

import subprocess

from .config import Pair, Settings
from . import status
from . import sync as syncmod


class SetupError(Exception):
    pass


def rclone(settings: Settings, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([settings.rclone, *args], capture_output=True, text=True)
    except FileNotFoundError:
        raise SetupError(f"rclone not found ({settings.rclone}). Install rclone first.") from None


def list_remotes(settings: Settings) -> list[str]:
    """Configured rclone remotes, e.g. ["gdrive:", "onedrive:"]."""
    try:
        return rclone(settings, "listremotes").stdout.split()
    except SetupError:
        return []


def list_dirs(settings: Settings, remote_path: str) -> list[str]:
    """Sub-folders of remote:path (one level), for the remote folder browser."""
    r = rclone(settings, "lsf", "--dirs-only", "--max-depth", "1", remote_path)
    if r.returncode != 0:
        raise SetupError(r.stderr.strip() or f"cannot list {remote_path}")
    return sorted(d.rstrip("/") for d in r.stdout.splitlines() if d.strip())


def prepare(settings: Settings, pair: Pair) -> list[str]:
    """Check the remote, create both folders and the RCLONE_TEST markers. Returns notes."""
    notes = []
    if not pair.remote_is_local_path:
        remote_name = pair.remote.split(":", 1)[0] + ":"
        if remote_name not in list_remotes(settings):
            raise SetupError(f"rclone has no remote called {remote_name!r}. Create it with `rclone config` first.")
    r = rclone(settings, "mkdir", pair.remote)
    if r.returncode != 0:
        raise SetupError(f"cannot reach {pair.remote}:\n{r.stderr.strip()}")
    pair.local.mkdir(parents=True, exist_ok=True)
    if pair.check_access:
        marker = pair.local / "RCLONE_TEST"
        if not marker.exists():
            marker.touch()
            notes.append(f"created {marker} (access check marker; keep it)")
        remote_marker = f"{pair.remote.rstrip('/')}/RCLONE_TEST"
        exists = rclone(settings, "lsf", remote_marker)
        if exists.returncode != 0 or not exists.stdout.strip():
            # only create it when missing: touching an existing one changes its time and
            # makes the next sync copy it for no reason
            r = rclone(settings, "touch", remote_marker)
            if r.returncode != 0:
                raise SetupError(f"could not create RCLONE_TEST on the remote:\n{r.stderr.strip()}")
            notes.append(f"created {remote_marker}")
    return notes


def needs_resync(settings: Settings, pair: Pair) -> tuple[bool, str]:
    """True if bisync has no history for this pair yet (first sync still to do)."""
    r = subprocess.run(syncmod.bisync_command(settings, pair, ["--dry-run"]), capture_output=True, text=True)
    out = r.stdout + r.stderr
    return (r.returncode != 0 and "--resync" in out), out


def resync_preview(settings: Settings, pair: Pair) -> list[str]:
    """Files the first sync would copy (in either direction)."""
    r = subprocess.run(syncmod.bisync_command(settings, pair, ["--resync", "--dry-run"]),
                       capture_output=True, text=True)
    files = []
    for line in (r.stdout + r.stderr).splitlines():
        if "Skipped copy" in line:
            # "2026/.. NOTICE: some/file.txt: Skipped copy as --dry-run is set (size 3)"
            head = line.split(": Skipped copy", 1)[0]
            files.append(head.split(": ", 1)[-1].strip())
    return files


def run_resync(settings: Settings, pair: Pair, capture: bool = False) -> tuple[int, str]:
    cmd = syncmod.bisync_command(settings, pair, ["--resync"])
    if capture:
        r = subprocess.run(cmd, capture_output=True, text=True)
        rc, out = r.returncode, r.stdout + r.stderr
    else:
        rc, out = subprocess.call(cmd), ""
    status.write(pair.name, status.SYNCED if rc == 0 else status.FAILED, rc)
    return rc, out
