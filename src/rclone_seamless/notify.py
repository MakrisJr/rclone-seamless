"""Desktop notifications via notify-send (libnotify). Silently does nothing without it."""
from __future__ import annotations

import shutil
import subprocess

APP_NAME = "Seamless rclone"


def send(summary: str, body: str = "", *, icon: str = "folder-cloud", urgency: str = "normal",
         expire_ms: int | None = None, transient: bool = False, replace_id: str | None = None,
         want_id: bool = False) -> str | None:
    """Show a notification. Returns its id when want_id is set (for later replacement)."""
    exe = shutil.which("notify-send")
    if not exe:
        return None
    cmd = [exe, f"--app-name={APP_NAME}", f"--icon={icon}", f"--urgency={urgency}"]
    if expire_ms is not None:
        cmd.append(f"--expire-time={expire_ms}")
    if transient:
        cmd.append("--hint=boolean:transient:true")
    if replace_id:
        cmd.append(f"--replace-id={replace_id}")
    if want_id:
        cmd.append("--print-id")
    cmd += [summary, body]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None if want_id else None
