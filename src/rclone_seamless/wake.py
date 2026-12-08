"""Listens for logind's PrepareForSleep(false) and syncs every pair once the network is back.

Why not sync *before* sleep as well? NetworkManager takes the network down as soon as logind
announces sleep, the same moment any sleep-delay hook is told, so the sync would race the
network going away. The tray's "Sync, then sleep" covers that case instead.
"""
from __future__ import annotations

import subprocess
import sys

from PyQt6.QtCore import QCoreApplication, QObject, QTimer, pyqtSlot
from PyQt6.QtDBus import QDBusConnection, QDBusMessage

from .config import ConfigError, load
from .sync import has_network

NETWORK_WAIT_S = 120


class WakeListener(QObject):
    def __init__(self):
        super().__init__()
        bus = QDBusConnection.systemBus()
        if not bus.isConnected():
            raise RuntimeError("cannot connect to the system D-Bus")
        ok = bus.connect("org.freedesktop.login1", "/org/freedesktop/login1",
                         "org.freedesktop.login1.Manager", "PrepareForSleep", self.on_prepare_for_sleep)
        if not ok:
            raise RuntimeError("cannot subscribe to logind's PrepareForSleep signal")
        self.waited = 0
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.check_network)

    @pyqtSlot(QDBusMessage)
    def on_prepare_for_sleep(self, msg: QDBusMessage):
        args = msg.arguments()
        going_to_sleep = bool(args[0]) if args else True
        if going_to_sleep:
            self.poll.stop()
            return
        print("Resumed from sleep; waiting for network…", flush=True)
        self.waited = 0
        self.poll.start(2000)
        self.check_network()

    def check_network(self):
        if has_network():
            self.poll.stop()
            self.sync_all()
        else:
            self.waited += 2
            if self.waited >= NETWORK_WAIT_S:
                self.poll.stop()
                print(f"No network within {NETWORK_WAIT_S} s; the timer will sync later.", flush=True)

    def sync_all(self):
        try:
            pairs = load().pairs  # re-read so config changes apply without a restart
        except ConfigError as e:
            print(e, file=sys.stderr, flush=True)
            return
        for p in pairs:
            print(f"Network up; starting sync for {p.name}.", flush=True)
            subprocess.run(["systemctl", "--user", "start", "--no-block", f"rclone-seamless@{p.name}.service"])


def main() -> int:
    app = QCoreApplication(sys.argv)
    try:
        _listener = WakeListener()
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    print("Listening for resume from sleep.", flush=True)
    return app.exec()
