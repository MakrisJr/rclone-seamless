"""Loading and validating ~/.config/rclone-seamless/config.toml."""
from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import APP_ID

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
TIMESPAN_RE = re.compile(r"^\s*\d+\s*(us|ms|s|sec|m|min|h|hr|d|w)?(\s+\d+\s*(us|ms|s|sec|m|min|h|hr|d|w)?)*\s*$")


class ConfigError(Exception):
    pass


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / APP_ID


def config_path() -> Path:
    return Path(os.environ.get("RCLONE_SEAMLESS_CONFIG") or config_dir() / "config.toml")


@dataclass
class Pair:
    name: str
    local: Path
    remote: str
    interval: str = "10min"
    check_access: bool = True
    conflict_resolve: str = "newer"
    extra_args: list[str] = field(default_factory=list)
    interval_set: bool = False          # True if this pair sets its own interval

    @property
    def remote_is_local_path(self) -> bool:
        # "remote:path" is an rclone remote; "/abs/path" or a path without ":" is local
        return self.remote.startswith("/") or ":" not in self.remote


@dataclass
class Settings:
    interval: str = "10min"
    sync_on_shutdown: bool = True
    sync_on_wake: bool = True
    notify_on_failure: bool = True
    tray: bool = True
    icon: str = ""                      # theme icon name; "" = bundled icon
    rclone: str = "rclone"
    pairs: list[Pair] = field(default_factory=list)

    def pair(self, name: str) -> Pair:
        for p in self.pairs:
            if p.name == name:
                return p
        raise ConfigError(f"no pair named {name!r} in {config_path()}")


def _bool(table: dict, key: str, default: bool, where: str) -> bool:
    v = table.get(key, default)
    if not isinstance(v, bool):
        raise ConfigError(f"{where}: {key} must be true or false")
    return v


def _timespan(v, where: str) -> str:
    if not isinstance(v, str) or not TIMESPAN_RE.match(v):
        raise ConfigError(f"{where}: interval must be a systemd time span such as \"10min\" or \"1h\", got {v!r}")
    return v.strip()


def parse(data: dict) -> Settings:
    general = data.get("general", {})
    if not isinstance(general, dict):
        raise ConfigError("[general] must be a table")
    s = Settings(
        interval=_timespan(general.get("interval", "10min"), "[general]"),
        sync_on_shutdown=_bool(general, "sync_on_shutdown", True, "[general]"),
        sync_on_wake=_bool(general, "sync_on_wake", True, "[general]"),
        notify_on_failure=_bool(general, "notify_on_failure", True, "[general]"),
        tray=_bool(general, "tray", True, "[general]"),
        icon=str(general.get("icon", "")),
        rclone=str(general.get("rclone", "rclone")),
    )
    raw_pairs = data.get("pair", [])
    if not isinstance(raw_pairs, list):
        raise ConfigError("pairs must be written as [[pair]] tables")
    seen = set()
    for i, raw in enumerate(raw_pairs, 1):
        where = f"[[pair]] #{i}"
        for key in ("name", "local", "remote"):
            if not isinstance(raw.get(key), str) or not raw[key].strip():
                raise ConfigError(f"{where}: missing {key}")
        name = raw["name"]
        if not NAME_RE.match(name):
            raise ConfigError(f"{where}: name {name!r} may only use a-z, 0-9, - and _ (start with a letter or digit)")
        if name in seen:
            raise ConfigError(f"{where}: duplicate name {name!r}")
        seen.add(name)
        resolve = raw.get("conflict_resolve", "newer")
        if resolve not in ("none", "newer", "older", "larger", "smaller", "path1", "path2"):
            raise ConfigError(f"{where}: conflict_resolve must be one of none/newer/older/larger/smaller/path1/path2")
        extra = raw.get("extra_args", [])
        if not isinstance(extra, list) or not all(isinstance(a, str) for a in extra):
            raise ConfigError(f"{where}: extra_args must be a list of strings")
        s.pairs.append(Pair(
            name=name,
            local=Path(os.path.expandvars(os.path.expanduser(raw["local"]))),
            remote=raw["remote"],
            interval=_timespan(raw.get("interval", s.interval), where),
            interval_set="interval" in raw,
            check_access=_bool(raw, "check_access", True, where),
            conflict_resolve=resolve,
            extra_args=extra,
        ))
    return s


CONFLICT_CHOICES = ("newer", "older", "larger", "smaller", "path1", "path2", "none")
DEFAULTS = Settings()

_UNIT_SECONDS = {"us": 1e-6, "ms": 1e-3, "s": 1, "sec": 1, "m": 60, "min": 60,
                 "h": 3600, "hr": 3600, "d": 86400, "w": 604800, None: 1}


def timespan_minutes(span: str) -> int:
    """Rough minutes in a systemd time span ("1h 30min" -> 90); at least 1."""
    total = 0.0
    for num, unit in re.findall(r"(\d+)\s*(us|ms|sec|min|hr|s|m|h|d|w)?", span):
        total += int(num) * _UNIT_SECONDS[unit or None]
    return max(1, round(total / 60))


def minutes_span(minutes: int) -> str:
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}min"


def _tstr(v: str) -> str:
    return json.dumps(v, ensure_ascii=False)  # JSON strings are valid TOML basic strings


def _tpath(p: Path) -> str:
    home = os.path.expanduser("~")
    s = str(p)
    if s == home or s.startswith(home + os.sep):
        s = "~" + s[len(home):]
    return _tstr(s)


def dump(s: Settings) -> str:
    """Serialise settings back to TOML (only non-default values for optional keys)."""
    out = [
        "# rclone-seamless configuration (written by the Settings window).",
        "# You can also edit it by hand; run `rclone-seamless apply` afterwards.",
        "",
        "[general]",
        f"interval = {_tstr(s.interval)}",
        f"sync_on_shutdown = {str(s.sync_on_shutdown).lower()}",
        f"sync_on_wake = {str(s.sync_on_wake).lower()}",
        f"notify_on_failure = {str(s.notify_on_failure).lower()}",
        f"tray = {str(s.tray).lower()}",
    ]
    if s.icon:
        out.append(f"icon = {_tstr(s.icon)}")
    if s.rclone != DEFAULTS.rclone:
        out.append(f"rclone = {_tstr(s.rclone)}")
    for p in s.pairs:
        out += ["", "[[pair]]", f"name = {_tstr(p.name)}", f"local = {_tpath(p.local)}",
                f"remote = {_tstr(p.remote)}"]
        if p.interval_set:
            out.append(f"interval = {_tstr(p.interval)}")
        if not p.check_access:
            out.append("check_access = false")
        if p.conflict_resolve != "newer":
            out.append(f"conflict_resolve = {_tstr(p.conflict_resolve)}")
        if p.extra_args:
            out.append("extra_args = [" + ", ".join(_tstr(a) for a in p.extra_args) + "]")
    return "\n".join(out) + "\n"


def save(s: Settings, path: Path | None = None) -> Path:
    """Validate by re-parsing, keep one .bak of the previous file, then replace atomically."""
    path = path or config_path()
    text = dump(s)
    parse(tomllib.loads(text))  # raises ConfigError if we would write something invalid
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(path.name + ".bak")
        backup.write_bytes(path.read_bytes())
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".toml")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)
    return path


def load(path: Path | None = None) -> Settings:
    path = path or config_path()
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"no config file at {path}; run `{APP_ID} settings` (or `{APP_ID} init`) to create one") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    return parse(data)


EXAMPLE = '''\
# rclone-seamless configuration
# Apply changes with:  rclone-seamless apply

[general]
interval = "10min"          # how often each pair syncs (systemd time span: 5min, 1h, ...)
sync_on_shutdown = true     # final sync at logout/shutdown/reboot, with a notification
sync_on_wake = true         # sync once the network is back after resuming from sleep
notify_on_failure = true    # desktop notification when a sync fails
tray = true                 # system tray icon
# icon = "folder-cloud"     # theme icon for the tray; default is the bundled icon
# rclone = "/usr/bin/rclone"

# One [[pair]] per folder to keep in sync. Create the rclone remote first with `rclone config`.
[[pair]]
name = "cloud"              # short id used in service names: a-z 0-9 - _
local = "~/Cloud"
remote = "myremote:Cloud"   # "<remote name>:<folder on the remote>"
# interval = "5min"         # override [general] interval for this pair
# check_access = true       # require an RCLONE_TEST file on both sides (guards against syncing
#                           # against an empty/unmounted side); `setup` creates it
# conflict_resolve = "newer"  # none | newer | older | larger | smaller | path1 | path2
#                           # the losing copy is kept, renamed *.conflict1
# extra_args = ["--exclude", "*.tmp"]
'''
