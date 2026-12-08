"""System tray icon: shows sync state and offers Sync now / Sync, then sleep / pause / log."""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime
from importlib import resources

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, QUrl
from PyQt6.QtDBus import QDBusConnection, QDBusInterface
from PyQt6.QtGui import QAction, QColor, QDesktopServices, QIcon, QPainter, QPen, QPixmap, QPolygonF
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from . import APP_ID, desktop, notify
from .config import ConfigError, Pair, Settings, config_path, load

POLL_MS = 1500
RUNNING = ("activating", "active", "deactivating", "reloading")

def unit_path(unit: str) -> str:
    """systemd D-Bus object path for a unit name (every non-alphanumeric byte -> _xx)."""
    return "/org/freedesktop/systemd1/unit/" + "".join(
        c if c.isascii() and c.isalnum() else "".join(f"_{b:02x}" for b in c.encode()) for c in unit)


def systemctl(*args: str) -> None:
    subprocess.Popen(["systemctl", "--user", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def suspend_now() -> None:
    """Suspend via logind. Not `systemctl --user suspend`: that fails ("Bad action for --user mode")."""
    r = subprocess.run(["systemctl", "suspend"], capture_output=True, text=True)
    if r.returncode != 0:
        notify.send("Could not go to sleep", r.stderr.strip() or f"systemctl suspend exited {r.returncode}",
                    icon="dialog-warning", urgency="critical")


class UnitWatch:
    """Reads a systemd user unit's properties over D-Bus (no process spawning per poll)."""

    def __init__(self, unit: str):
        self.unit = unit
        self.props = QDBusInterface("org.freedesktop.systemd1", unit_path(unit),
                                    "org.freedesktop.DBus.Properties", QDBusConnection.sessionBus())

    def get(self, iface: str, name: str):
        args = self.props.call("Get", f"org.freedesktop.systemd1.{iface}", name).arguments()
        if not args:
            return None
        v = args[0]
        return v.variant() if hasattr(v, "variant") else v

    def state(self) -> str | None:
        return self.get("Unit", "ActiveState")

    def finished_ts(self) -> int:
        return int(self.get("Unit", "InactiveEnterTimestamp") or 0)

    def result(self) -> str | None:
        return self.get("Service", "Result")


class PairState:
    def __init__(self, pair: Pair):
        self.pair = pair
        self.svc = UnitWatch(f"rclone-seamless@{pair.name}.service")
        self.timer = UnitWatch(f"rclone-seamless@{pair.name}.timer")
        self.running = False
        self.last_ts = 0
        self.last_result: str | None = None
        self.request_baseline: int | None = None  # set while a run we asked for is pending
        self.queued = False                       # asked while busy: run again afterwards
        self.refresh()

    def refresh(self):
        self.running = self.svc.state() in RUNNING
        if not self.running:
            ts = self.svc.finished_ts()
            if ts != self.last_ts:
                self.last_ts = ts
                self.last_result = self.svc.result() if ts else None

    @property
    def failed(self) -> bool:
        return bool(self.last_ts) and self.last_result not in (None, "success")

    @property
    def busy(self) -> bool:
        return self.running or self.request_baseline is not None or self.queued

    def when(self) -> str:
        if not self.last_ts:
            return "never synced"
        t = datetime.fromtimestamp(self.last_ts / 1e6)
        fmt = "%H:%M" if t.date() == datetime.now().date() else "%d %b %H:%M"
        return ("failed " if self.failed else "synced ") + t.strftime(fmt)

    def start(self):
        if self.running or self.request_baseline is not None:
            self.queued = True
            return
        self.request_baseline = self.svc.finished_ts()
        systemctl("start", "--no-block", self.svc.unit)

    def poll_request(self) -> bool | None:
        """Returns True/False (success) once the run we asked for has finished, else None."""
        if self.request_baseline is not None and not self.running and self.last_ts != self.request_baseline:
            self.request_baseline = None
            ok = not self.failed
            if self.queued:
                self.queued = False
                self.start()
                return None if self.request_baseline is not None else ok
            return ok
        if self.queued and self.request_baseline is None and not self.running:
            self.queued = False
            self.start()
        return None


def bundled_icon() -> QIcon:
    try:
        path = resources.files("rclone_seamless") / "data" / f"{APP_ID}.svg"
        return QIcon(str(path))
    except Exception:
        return QIcon()


def badge(base: QIcon, kind: str | None) -> QIcon:
    size = 64
    pm = base.pixmap(size, size)
    if pm.isNull():
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
    if not kind:
        return QIcon(pm)
    # Drawn by hand rather than taken from the icon theme: themes disagree on these
    # (Papirus' "state-error" is green), and the badge colour must mean the same everywhere.
    color = {"syncing": "#3daee9", "failed": "#da4453", "paused": "#7f8c8d"}[kind]
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    b = size * 0.56
    r = QRectF(size - b, size - b, b, b).adjusted(1.5, 1.5, -1.5, -1.5)
    p.setPen(QPen(QColor("white"), 3))
    p.setBrush(QColor(color))
    p.drawEllipse(r)
    c, u = r.center(), r.width() / 10  # centre and a unit for the symbol
    white = QColor("white")
    if kind == "syncing":  # circular arrow
        p.setPen(QPen(white, 1.6 * u, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.setBrush(Qt.BrushStyle.NoBrush)
        arc = QRectF(c.x() - 2.8 * u, c.y() - 2.8 * u, 5.6 * u, 5.6 * u)
        p.drawArc(arc, 60 * 16, 280 * 16)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(white)
        tip = QPointF(c.x() + 1.4 * u, c.y() - 2.45 * u)  # arrowhead at the arc's start
        p.drawPolygon(QPolygonF([tip + QPointF(-2.2 * u, -1.6 * u), tip + QPointF(1.0 * u, 0.0),
                                 tip + QPointF(-1.4 * u, 2.0 * u)]))
    elif kind == "failed":  # exclamation mark
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(white)
        p.drawRoundedRect(QRectF(c.x() - 0.85 * u, c.y() - 3.4 * u, 1.7 * u, 4.4 * u), 0.8 * u, 0.8 * u)
        p.drawEllipse(QPointF(c.x(), c.y() + 2.5 * u), 1.0 * u, 1.0 * u)
    else:  # paused: two bars
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(white)
        for dx in (-1.9, 0.6):
            p.drawRoundedRect(QRectF(c.x() + dx * u, c.y() - 2.6 * u, 1.3 * u, 5.2 * u), 0.4 * u, 0.4 * u)
    p.end()
    return QIcon(pm)


class Tray:
    def __init__(self, app: QApplication, settings: Settings):
        self.app = app
        self.settings_window = None
        self.sleep_pending: set[str] | None = None  # pairs that must finish before suspending
        self.sleep_ok = True
        self.tray = QSystemTrayIcon()
        self.tray.activated.connect(self.on_activated)
        self.load_settings(settings)
        self.poll()
        self.tray.show()

        self.timer = QTimer()
        self.timer.timeout.connect(self.poll)
        self.timer.start(POLL_MS)

    def load_settings(self, settings: Settings):
        """(Re)build pairs, icons and menu from settings. Used at start and after Settings → Save."""
        self.settings = settings
        self.pairs = [PairState(p) for p in settings.pairs]
        self.sleep_pending = None
        base = QIcon.fromTheme(settings.icon) if settings.icon and QIcon.hasThemeIcon(settings.icon) else QIcon()
        if base.isNull():
            base = QIcon.fromTheme(APP_ID, bundled_icon())
        self.icons = {k: badge(base, k) for k in (None, "syncing", "failed", "paused")}
        self.tray.setIcon(self.icons[None])
        self.build_menu()

    # ----- menu -----
    def build_menu(self):
        m = QMenu()
        self.status = m.addAction("…")
        self.status.setEnabled(False)
        m.addSeparator()
        label = "Sync now" if len(self.pairs) == 1 else "Sync all now"
        self.sync_all = self._act(m, label, "view-refresh", self.sync_now)
        self._act(m, label.removesuffix(" now") + ", then sleep", "system-suspend", self.sync_then_sleep)
        m.addSeparator()
        self.pair_menus = {}
        for ps in self.pairs:
            sub = m.addMenu(QIcon.fromTheme("folder-cloud"), ps.pair.name) if len(self.pairs) > 1 else m
            if len(self.pairs) > 1:
                self._act(sub, "Sync now", "view-refresh", lambda _=False, ps=ps: self.sync_now([ps]))
                self.pair_menus[ps.pair.name] = sub
            self._act(sub, "Open folder" if len(self.pairs) > 1 else "Open synced folder", "folder-open",
                      lambda _=False, ps=ps: QDesktopServices.openUrl(QUrl.fromLocalFile(str(ps.pair.local))))
        self._act(m, "Show sync log", "utilities-terminal", self.show_log)
        self.pause = self._act(m, "Pause automatic sync (until next login)", "media-playback-pause", self.toggle_pause)
        self.pause.setCheckable(True)
        self._act(m, "Settings…", "configure", self.open_settings)
        m.addSeparator()
        self._act(m, "Quit tray icon", "application-exit", self.app.quit)
        self.menu = m
        self.tray.setContextMenu(m)

    def _act(self, menu, text, icon, slot):
        a = QAction(QIcon.fromTheme(icon), text, menu)
        a.triggered.connect(slot)
        menu.addAction(a)
        return a

    # ----- state -----
    def poll(self):
        for ps in self.pairs:
            ps.refresh()
            done = ps.poll_request()
            if done is not None:
                self.on_pair_finished(ps, done)

        paused = all(ps.timer.state() not in ("active", "activating") for ps in self.pairs)
        self.pause.setChecked(paused)
        busy = any(ps.busy for ps in self.pairs)
        failed = [ps for ps in self.pairs if ps.failed]

        if busy:
            key = "syncing"
            text = "Syncing, then going to sleep…" if self.sleep_pending is not None else "Syncing…"
        elif failed:
            key = "failed"
            text = "Sync failed: " + ", ".join(ps.pair.name for ps in failed)
        elif paused:
            key, text = "paused", "Automatic sync paused"
        else:
            key, text = None, "Up to date"
        if len(self.pairs) == 1 and not busy:
            text += f" · {self.pairs[0].when()}"
        for ps in self.pairs:
            if ps.pair.name in self.pair_menus:
                state = "syncing…" if ps.busy else ps.when()
                self.pair_menus[ps.pair.name].setTitle(f"{ps.pair.name} — {state}")
        if not self.pairs:
            key, text = "failed", "No synced folders yet: open Settings to add one"

        self.tray.setIcon(self.icons[key])
        tip = text if len(self.pairs) <= 1 else text + "\n" + "\n".join(
            f"{ps.pair.name}: {'syncing…' if ps.busy else ps.when()}" for ps in self.pairs)
        self.tray.setToolTip(f"Seamless rclone\n{tip}")
        self.status.setText(text)

    def on_pair_finished(self, ps: PairState, ok: bool):
        if self.sleep_pending is not None and ps.pair.name in self.sleep_pending:
            self.sleep_pending.discard(ps.pair.name)
            self.sleep_ok &= ok
            if not self.sleep_pending:
                self.sleep_pending = None
                if self.sleep_ok:
                    notify.send("Synced", "Going to sleep now.", transient=True)
                    QTimer.singleShot(1500, suspend_now)
                else:
                    notify.send("Sync failed — not going to sleep",
                                "Check the sync log from the tray menu, or sleep as usual.",
                                icon="dialog-warning", urgency="critical")
            return
        if ok:
            notify.send(f"{ps.pair.name} synced", "Everything is up to date.", transient=True)
        # failures already raise a notification from the sync command itself

    # ----- actions -----
    def on_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.sync_now() if self.pairs else self.open_settings()

    def sync_now(self, which=None):
        for ps in (which or self.pairs):
            ps.start()
        self.poll()

    def sync_then_sleep(self):
        self.sleep_pending = {ps.pair.name for ps in self.pairs}
        self.sleep_ok = True
        self.sync_now()

    def toggle_pause(self):
        verb = "stop" if self.pause.isChecked() else "start"
        for ps in self.pairs:
            systemctl(verb, ps.timer.unit)
        if verb == "stop":
            notify.send("Automatic sync paused", "Use “Sync now”, or un-pause from the tray menu.", transient=True)
        else:
            notify.send("Automatic sync resumed", transient=True)

    def show_log(self):
        cmd = ["journalctl", "--user", "-n", "200", "-f", "-o", "short"]
        for ps in self.pairs:
            cmd += ["-u", f"rclone-seamless@{ps.pair.name}.service", "-u", f"rclone-seamless-shutdown@{ps.pair.name}.service"]
        cmd += ["-u", "rclone-seamless-wake.service"]
        if not desktop.open_in_terminal(cmd):
            notify.send("No terminal found", " ".join(cmd), icon="dialog-warning")

    def open_settings(self):
        from .settings import SettingsDialog  # imported lazily: only needed when opened
        if self.settings_window is not None:
            self.settings_window.raise_()
            self.settings_window.activateWindow()
            return
        try:
            current = load()  # the file may have been edited by hand since we started
        except ConfigError:
            current = None   # the dialog shows the error
        w = SettingsDialog(current, from_tray=True)
        w.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        w.saved.connect(self.on_settings_saved)
        w.destroyed.connect(lambda: setattr(self, "settings_window", None))
        self.settings_window = w
        w.show()

    def on_settings_saved(self, settings: Settings):
        if not settings.tray:
            notify.send("Tray icon turned off", f"Run `{APP_ID} settings` to open Settings again.", transient=True)
            QTimer.singleShot(500, self.app.quit)
            return
        self.load_settings(settings)
        self.poll()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName(APP_ID)
    app.setDesktopFileName(APP_ID)
    app.setQuitOnLastWindowClosed(False)
    try:
        settings = load()
    except ConfigError as e:
        print(e, file=sys.stderr)
        settings = Settings()
    if not QSystemTrayIcon.isSystemTrayAvailable():
        print("No system tray available on this desktop.", file=sys.stderr)
    _tray = Tray(app, settings)
    return app.exec()
