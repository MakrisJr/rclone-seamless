"""systemd --user units: templates, installation and applying the config."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import APP_ID, HOMEPAGE
from . import status
from .config import Settings

SYSTEM_UNIT_DIRS = [Path("/usr/lib/systemd/user"), Path("/etc/systemd/user")]

# Stop (= run the final sync) before the desktop shell and compositor exit, so the
# notification is still visible. Ordering against units that don't exist is ignored.
SHELL_UNITS = ("graphical-session.target plasma-plasmashell.service plasma-kwin_wayland.service "
               "plasma-kwin_x11.service org.gnome.Shell@wayland.service org.gnome.Shell@x11.service")


def templates(exe: str) -> dict[str, str]:
    return {
        "rclone-seamless@.service": f"""\
[Unit]
Description=rclone bisync: %i
Documentation={HOMEPAGE}

[Service]
Type=oneshot
ExecStart={exe} sync %i
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=6h
""",
        "rclone-seamless@.timer": """\
[Unit]
Description=Periodic rclone bisync: %i

[Timer]
OnStartupSec=1min
OnUnitInactiveSec=10min

[Install]
WantedBy=timers.target
""",
        "rclone-seamless-shutdown@.service": f"""\
[Unit]
Description=Final rclone bisync before logout/shutdown: %i
After={SHELL_UNITS}
PartOf=graphical-session.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=true
ExecStop={exe} sync %i --shutdown
# Bounded by user@.service's own stop timeout (2 min by default; see README).
TimeoutStopSec=29min

[Install]
WantedBy=graphical-session.target
""",
        "rclone-seamless-wake.service": f"""\
[Unit]
Description=rclone bisync after resuming from sleep

[Service]
ExecStart={exe} wake-listener
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
""",
        "rclone-seamless-tray.service": f"""\
[Unit]
Description=Seamless rclone tray icon
PartOf=graphical-session.target
After=graphical-session.target plasma-plasmashell.service

[Service]
ExecStart={exe} tray
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
""",
    }


def user_unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "systemd" / "user"


def find_exe() -> str:
    """Absolute path of the rclone-seamless command for ExecStart= lines."""
    exe = shutil.which(APP_ID)
    if exe:
        return os.path.abspath(exe)
    # running from a checkout: python -m rclone_seamless
    pkg_parent = Path(__file__).resolve().parent.parent
    return f"/usr/bin/env PYTHONPATH={pkg_parent} {sys.executable} -m rclone_seamless"


def system_units_installed() -> bool:
    return any((d / "rclone-seamless@.service").exists() for d in SYSTEM_UNIT_DIRS)


def write_units(dest: Path, exe: str) -> list[Path]:
    dest.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in templates(exe).items():
        p = dest / name
        if not p.exists() or p.read_text() != text:
            p.write_text(text)
            written.append(p)
    return written


def install_desktop_entry(log=print) -> None:
    """For pip/pipx installs: put the launcher entry and icon under ~/.local/share."""
    if Path(f"/usr/share/applications/{APP_ID}.desktop").exists():
        return
    from importlib import resources
    data = resources.files("rclone_seamless") / "data"
    share = Path(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"))
    for src, dest in ((data / f"{APP_ID}.desktop", share / "applications" / f"{APP_ID}.desktop"),
                      (data / f"{APP_ID}.svg", share / "icons/hicolor/scalable/apps" / f"{APP_ID}.svg")):
        content = src.read_bytes()
        if not dest.exists() or dest.read_bytes() != content:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            log(f"wrote {dest}")


def interval_dropin(interval: str) -> str:
    return f"[Timer]\nOnUnitInactiveSec=\nOnUnitInactiveSec={interval}\n"


def systemctl(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, check=check)


def instances(prefix: str, suffix: str) -> set[str]:
    """Names of enabled instances of a template, e.g. rclone-seamless@NAME.timer."""
    out = systemctl("list-unit-files", "--no-legend", "--plain", f"{prefix}*{suffix}").stdout
    names = set()
    for line in out.splitlines():
        unit = line.split()[0] if line.split() else ""
        if unit.startswith(prefix) and unit.endswith(suffix) and unit != f"{prefix}{suffix}":
            names.add(unit[len(prefix):-len(suffix)])
    # list-unit-files may not list enabled template instances; check the wants dirs too
    for wants in user_unit_dir().glob("*.wants"):
        for link in wants.glob(f"{prefix}*{suffix}"):
            names.add(link.name[len(prefix):-len(suffix)])
    return names


def apply(settings: Settings, *, start: bool = True, log=print, from_tray: bool = False) -> None:
    """Make the systemd user units match the config.

    from_tray: called from inside the running tray (Settings window). Don't restart or stop the
    tray service then; the tray reloads its settings itself, or quits if it was turned off.
    """
    udir = user_unit_dir()
    if system_units_installed():
        log("Using system-wide units from the package.")
    else:
        for p in write_units(udir, find_exe()):
            log(f"wrote {p}")
        install_desktop_entry(log)

    wanted = {p.name: p for p in settings.pairs}

    # per-pair interval drop-ins
    for name, pair in wanted.items():
        d = udir / f"rclone-seamless@{name}.timer.d"
        d.mkdir(parents=True, exist_ok=True)
        f = d / "interval.conf"
        text = interval_dropin(pair.interval)
        if not f.exists() or f.read_text() != text:
            f.write_text(text)
            log(f"wrote {f}")
    systemctl("daemon-reload")

    def enable(unit: str):
        r = systemctl("enable", *(["--now"] if start else []), unit)
        log(f"enabled {unit}" if r.returncode == 0 else f"could not enable {unit}: {r.stderr.strip()}")

    def disable(unit: str):
        r = systemctl("disable", "--now", unit)
        if r.returncode == 0:
            log(f"disabled {unit}")

    for name in wanted:
        enable(f"rclone-seamless@{name}.timer")
        if settings.sync_on_shutdown:
            enable(f"rclone-seamless-shutdown@{name}.service")
        else:
            disable(f"rclone-seamless-shutdown@{name}.service")

    # pairs removed from the config
    for name in instances("rclone-seamless@", ".timer") - wanted.keys():
        disable(f"rclone-seamless@{name}.timer")
        shutil.rmtree(udir / f"rclone-seamless@{name}.timer.d", ignore_errors=True)
        status.forget(name)
    for name in instances("rclone-seamless-shutdown@", ".service") - wanted.keys():
        disable(f"rclone-seamless-shutdown@{name}.service")

    (enable if settings.sync_on_wake and wanted else disable)("rclone-seamless-wake.service")
    if settings.tray and wanted:
        enable("rclone-seamless-tray.service")
        if start and not from_tray:
            systemctl("try-restart", "rclone-seamless-tray.service")  # pick up config changes
    elif from_tray:
        systemctl("disable", "rclone-seamless-tray.service")  # the tray quits by itself
        log("disabled rclone-seamless-tray.service")
    else:
        disable("rclone-seamless-tray.service")
    systemctl("daemon-reload")


def uninstall(log=print) -> None:
    udir = user_unit_dir()
    for name in instances("rclone-seamless@", ".timer"):
        systemctl("disable", "--now", f"rclone-seamless@{name}.timer")
        shutil.rmtree(udir / f"rclone-seamless@{name}.timer.d", ignore_errors=True)
    for name in instances("rclone-seamless-shutdown@", ".service"):
        # stop without running the final sync is not possible; disabling is enough
        systemctl("disable", f"rclone-seamless-shutdown@{name}.service")
    for unit in ("rclone-seamless-wake.service", "rclone-seamless-tray.service"):
        systemctl("disable", "--now", unit)
    if not system_units_installed():
        for name in templates("x"):
            p = udir / name
            if p.exists():
                p.unlink()
                log(f"removed {p}")
    systemctl("daemon-reload")
    log("Units disabled. Your config and synced files were left alone.")
