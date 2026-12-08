#!/usr/bin/env python3
"""Regenerate the README screenshots in docs/screenshots/ with demo data.

Run from the repo root inside a desktop session:

    python3 tools/screenshots.py          # windows with title bar + shadow (KDE Spectacle)
    python3 tools/screenshots.py --flat   # widget-only renders, nothing shown on screen

The decorated mode (needs spectacle and numpy) briefly shows each window on screen and captures
it with Spectacle (`spectacle -b -n -a`). Don't click anything while it runs; every capture is
checked to really contain our window and is retried (never kept) if it doesn't. Nothing touches systemd, rclone
or your config: remotes, sync status and folders are faked, so no personal paths or account
names end up in the images.
"""
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
OUT = ROOT / "docs" / "screenshots"

from PyQt6.QtCore import QEventLoop, QRect, Qt, QTimer  # noqa: E402
from PyQt6.QtGui import QColor, QFont, QPainter, QPixmap  # noqa: E402
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon, QTabWidget, QWidget  # noqa: E402

from rclone_seamless import APP_ID, pairsetup, units  # noqa: E402
from rclone_seamless.config import Pair, Settings  # noqa: E402

HOME = Path.home()
DEMO = Settings(interval="10min", pairs=[
    Pair("documents", HOME / "Cloud/Documents", "onedrive:Documents"),
    Pair("photos", HOME / "Pictures/Cloud", "gdrive:Photos", interval="1h", interval_set=True),
    Pair("work", HOME / "Work", "dropbox:Work"),
])
NOW = time.time()
try:
    import numpy  # noqa: F401  (needed to verify decorated captures)
    HAVE_NUMPY = True
except ImportError:
    HAVE_NUMPY = False
DECORATED = "--flat" not in sys.argv and shutil.which("spectacle") is not None and HAVE_NUMPY


def fake_systemctl(*args, **kw):
    """`systemctl --user show` answers for the demo pairs."""
    name = next((a for a in args if a.startswith("rclone-seamless@")), "")
    failed = name.startswith("rclone-seamless@work")
    stamp = time.strftime("Tue %Y-%m-%d %H:%M:%S GMT", time.localtime(NOW - (300 if failed else 120)))
    out = f"ActiveState=inactive\nResult={'exit-code' if failed else 'success'}\nInactiveEnterTimestamp={stamp}\n"
    return type("R", (), {"stdout": out, "returncode": 0, "stderr": ""})()


def pump(ms=200):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def prepare(w: QWidget, size=None, on_screen=False) -> QWidget:
    if not on_screen:
        w.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    if size:
        w.resize(*size)
    w.show()
    pump()
    return w


def flat_capture(w: QWidget, name: str):
    w.grab().save(str(OUT / name))
    print("wrote", OUT / name)


def _gray(img) -> "np.ndarray":
    """QImage -> 2-D uint8 array, shadows/transparency composited onto white."""
    import numpy as np
    from PyQt6.QtGui import QImage
    rgb = QImage(img.size(), QImage.Format.Format_RGB32)
    rgb.fill(QColor("white"))
    p = QPainter(rgb)
    p.drawImage(0, 0, img)
    p.end()
    g = rgb.convertToFormat(QImage.Format.Format_Grayscale8)
    arr = np.frombuffer(g.constBits().asstring(g.sizeInBytes()), np.uint8)
    return arr.reshape(g.height(), g.bytesPerLine())[:, : g.width()].astype(np.int16)


def shows_widget(captured_path: Path, w: QWidget) -> bool:
    """True if the widget's own contents appear somewhere inside the captured image.

    Guards against Spectacle grabbing some other window that happened to be active."""
    import numpy as np
    from PyQt6.QtGui import QImage
    cap = _gray(QImage(str(captured_path)))[::4, ::4]
    own = _gray(w.grab().toImage())[::4, ::4]
    (ch, cw), (oh, ow) = cap.shape, own.shape
    if oh > ch or ow > cw:
        return False
    best = min(np.abs(cap[y:y + oh, x:x + ow] - own).mean()
               for y in range(ch - oh + 1) for x in range(cw - ow + 1))
    return best < 12


def window_capture(make, name: str, tries: int = 3):
    """Show a fresh window from make(), capture it with title bar and shadow, verify, keep.

    A freshly shown window gets focus, so Spectacle's "active window" is ours. If the check
    still fails (e.g. you clicked elsewhere), the capture is deleted and retried; a wrong
    capture is never left on disk."""
    dest = OUT / name
    tmp = OUT / f".capture-{name}"
    for attempt in range(1, tries + 1):
        w = make()
        w.show()
        w.raise_()
        w.activateWindow()
        pump(1000)  # map, focus, open animation
        tmp.unlink(missing_ok=True)
        proc = subprocess.Popen(["spectacle", "-b", "-n", "-a", "-o", str(tmp)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while proc.poll() is None:  # keep the window responsive while it's captured
            pump(100)
        ok = proc.returncode == 0 and tmp.exists() and shows_widget(tmp, w)
        w.hide()
        w.deleteLater()
        pump(300)
        if ok:
            tmp.replace(dest)
            print("wrote", dest)
            return
        tmp.unlink(missing_ok=True)
        print(f"{name}: capture {attempt} did not show our window; retrying")
    raise SystemExit(f"{name}: could not capture the window (keep focus off other windows while this runs)")


def shot(make, name: str, size=None):
    """make() builds the widget; decorated: fresh on-screen window per shot; flat: offscreen grab."""
    def build():
        w = make()
        if size:
            w.resize(*size)
        return w
    if DECORATED:
        window_capture(build, name)
    else:
        flat_capture(prepare(build()), name)


def status_strip(tray_mod):
    """The tray icon in its four states, side by side with labels."""
    base = tray_mod.QIcon.fromTheme(APP_ID, tray_mod.bundled_icon())
    states = [(None, "Up to date"), ("syncing", "Syncing"), ("failed", "Sync failed"), ("paused", "Paused")]
    cell_w, icon = 150, 64
    pm = QPixmap(cell_w * len(states), icon + 44)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    f = QFont()
    f.setPointSize(11)
    p.setFont(f)
    p.setPen(QColor("#4d4d4d"))
    for i, (kind, label) in enumerate(states):
        tray_mod.badge(base, kind).paint(p, QRect(i * cell_w + (cell_w - icon) // 2, 4, icon, icon))
        p.drawText(QRect(i * cell_w, icon + 12, cell_w, 26), Qt.AlignmentFlag.AlignHCenter, label)
    p.end()
    pm.save(str(OUT / "tray-states.png"))
    print("wrote", OUT / "tray-states.png")


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_ID)
    app.setDesktopFileName(APP_ID)
    OUT.mkdir(parents=True, exist_ok=True)
    patches = [
        mock.patch.object(units, "systemctl", fake_systemctl),
        mock.patch.object(pairsetup, "list_remotes", lambda s: ["dropbox:", "gdrive:", "onedrive:"]),
        mock.patch("rclone_seamless.desktop.shutdown_limit_minutes", lambda: 30),
        mock.patch.object(QSystemTrayIcon, "show", lambda self: None),  # no real tray icon
    ]
    for p in patches:
        p.start()

    from rclone_seamless import settings as settings_mod, tray as tray_mod
    app.setWindowIcon(tray_mod.QIcon.fromTheme(APP_ID, tray_mod.bundled_icon()))

    def settings_window(tab: int):
        def make():
            d = settings_mod.SettingsDialog(DEMO)
            d.table.setCurrentItem(d.table.topLevelItem(0))
            d.findChild(QTabWidget).setCurrentIndex(tab)
            return d
        return make

    def folder_dialog():
        d = settings_mod.PairDialog(DEMO, DEMO.pairs[0], {"photos", "work"})
        d.setFixedSize(d.sizeHint())  # otherwise the window manager may reuse another window's size
        return d

    shot(settings_window(0), "settings-folders.png", (760, 460))
    shot(settings_window(1), "settings-general.png", (760, 460))
    shot(folder_dialog, "folder-dialog.png")

    # Tray menu (a popup: no title bar either way), with faked unit state
    def fake_get(self, iface, prop):
        failed = self.unit.startswith("rclone-seamless@work")
        if self.unit.endswith(".timer"):
            return "active" if prop == "ActiveState" else None
        return {"ActiveState": "inactive",
                "InactiveEnterTimestamp": int((NOW - (300 if failed else 120)) * 1e6),
                "Result": "exit-code" if failed else "success"}.get(prop)

    with mock.patch.object(tray_mod.UnitWatch, "get", fake_get):
        t = tray_mod.Tray(app, DEMO)
        t.poll()
        menu = prepare(t.menu)
        menu.adjustSize()
        flat_capture(menu, "tray-menu.png")
        t.timer.stop()

    status_strip(tray_mod)
    for p in patches:
        p.stop()


if __name__ == "__main__":
    main()
