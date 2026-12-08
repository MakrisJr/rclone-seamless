"""Small desktop helpers shared by the tray and the Settings window."""
from __future__ import annotations

import os
import shutil
import subprocess

# (executable, args before the command)
TERMINALS = [
    ("x-terminal-emulator", ["-e"]), ("konsole", ["--hold", "-e"]), ("gnome-terminal", ["--"]),
    ("kgx", ["-e"]), ("ptyxis", ["--"]), ("xfce4-terminal", ["--hold", "-x"]), ("alacritty", ["-e"]),
    ("kitty", []), ("foot", []), ("wezterm", ["start", "--"]), ("xterm", ["-hold", "-e"]),
]


def open_in_terminal(cmd: list[str]) -> bool:
    """Run cmd in the first terminal emulator found. Returns False if none is installed."""
    for exe, pre in TERMINALS:
        if shutil.which(exe):
            subprocess.Popen([exe, *pre, *cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return True
    return False


def shutdown_limit_minutes() -> int | None:
    """How long systemd lets this user's session take to stop at shutdown (minutes), if known."""
    try:
        out = subprocess.run(["systemctl", "show", f"user@{os.getuid()}.service", "-p", "TimeoutStopUSec",
                              "--value"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    if not out:
        return None
    if out == "infinity":
        return 10 ** 6
    total = 0.0
    for part in out.split():
        for suffix, mult in (("min", 1), ("ms", 1 / 60000), ("us", 1 / 6e7), ("h", 60), ("s", 1 / 60)):
            if part.endswith(suffix) and part[: -len(suffix)].isdigit():
                total += int(part[: -len(suffix)]) * mult
                break
    return round(total) if total else None
