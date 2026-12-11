"""Settings window: general options and the list of synced folders.

Saving runs the same first-sync checks as `rclone-seamless setup` (with a preview and a
confirmation before any first sync), writes the config file and applies it to systemd.
"""
from __future__ import annotations

import copy
import re
import shlex
import subprocess
import sys
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QGuiApplication, QIcon
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QMessageBox,
    QProgressBar, QPushButton, QSpinBox, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
    QWidget,
)

from . import APP_ID, desktop, notify, pairsetup, status, units
from .config import (CONFLICT_CHOICES, NAME_RE, ConfigError, Pair, Settings, config_path, load,
                     minutes_span, save, timespan_minutes)

CONFLICT_LABELS = {
    "newer": "Keep the newer file (recommended)",
    "older": "Keep the older file",
    "larger": "Keep the larger file",
    "smaller": "Keep the smaller file",
    "path1": "Always keep the copy on this computer",
    "path2": "Always keep the copy in the cloud",
    "none": "Keep both, renaming both copies",
}
PREVIEW_MAX = 12


# ---------------------------------------------------------------- background work

class _Task(QObject):
    done = pyqtSignal(object, object)  # result, exception

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def run(self):
        try:
            self.done.emit(self.fn(), None)
        except Exception as e:  # delivered to the UI thread
            self.done.emit(None, e)


class _Relay(QObject):
    """Lives in the UI thread, so the callback runs there (queued connection)."""

    def __init__(self, callback, parent):
        super().__init__(parent)
        self.callback = callback

    def deliver(self, result, error):
        self.callback(result, error)


def run_async(owner: QObject, fn, callback) -> None:
    """Run fn() in a worker thread; call callback(result, error) in the UI thread."""
    thread = QThread(owner)
    task = _Task(fn)
    task.moveToThread(thread)
    relay = _Relay(callback, owner)
    thread.started.connect(task.run)
    task.done.connect(relay.deliver)
    task.done.connect(thread.quit)
    thread.finished.connect(lambda: owner._jobs.remove(job) if job in owner._jobs else None)
    job = (thread, task, relay)
    if not hasattr(owner, "_jobs"):
        owner._jobs = []
    owner._jobs.append(job)
    thread.start()


# ---------------------------------------------------------------- small widgets

class IntervalEdit(QWidget):
    def __init__(self, span: str = "10min", parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.num = QSpinBox()
        self.num.setRange(1, 9999)
        self.unit = QComboBox()
        self.unit.addItems(["minutes", "hours"])
        lay.addWidget(self.num)
        lay.addWidget(self.unit)
        lay.addStretch()
        self.set_span(span)

    def set_span(self, span: str):
        m = timespan_minutes(span)
        if m % 60 == 0:
            self.num.setValue(m // 60)
            self.unit.setCurrentIndex(1)
        else:
            self.num.setValue(m)
            self.unit.setCurrentIndex(0)

    def span(self) -> str:
        m = self.num.value() * (60 if self.unit.currentIndex() == 1 else 1)
        return minutes_span(m)

    def setEnabled(self, on: bool):  # noqa: N802 (Qt naming)
        self.num.setEnabled(on)
        self.unit.setEnabled(on)


class RemoteBrowser(QDialog):
    """Pick a folder on an rclone remote, one level at a time."""

    def __init__(self, settings: Settings, remote: str, start: str = "", parent=None):
        super().__init__(parent)
        self.settings, self.remote = settings, remote
        self.path = start.strip("/")
        self.setWindowTitle(f"Choose a folder on {remote}")
        self.resize(440, 420)
        lay = QVBoxLayout(self)
        self.where = QLabel()
        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda item: self.enter(item.text()))
        self.status = QLabel()
        self.status.setWordWrap(True)
        lay.addWidget(self.where)
        lay.addWidget(self.list)
        lay.addWidget(self.status)
        row = QHBoxLayout()
        up = QPushButton(QIcon.fromTheme("go-up"), "Up")
        up.clicked.connect(self.up)
        new = QLineEdit()
        new.setPlaceholderText("or type a new folder name…")
        self.new = new
        row.addWidget(up)
        row.addWidget(new)
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Use this folder")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.refresh()

    def full(self) -> str:
        return f"{self.remote}{self.path}"

    def refresh(self):
        self.where.setText(f"<b>{self.full() or self.remote}</b>  (double-click to open)")
        self.list.clear()
        self.status.setText("Loading…")
        run_async(self, lambda: pairsetup.list_dirs(self.settings, self.full()), self.loaded)

    def loaded(self, dirs, err):
        if err:
            self.status.setText(f"Could not list this folder: {err}")
            return
        self.list.addItems(dirs)
        self.status.setText("" if dirs else "No sub-folders here.")

    def enter(self, name: str):
        self.path = f"{self.path}/{name}".strip("/")
        self.refresh()

    def up(self):
        self.path = self.path.rsplit("/", 1)[0] if "/" in self.path else ""
        self.refresh()

    def chosen(self) -> str:
        extra = self.new.text().strip().strip("/")
        return "/".join(p for p in (self.path, extra) if p)


# ---------------------------------------------------------------- one folder pair

class PairDialog(QDialog):
    def __init__(self, settings: Settings, pair: Pair | None, taken: set[str], parent=None):
        super().__init__(parent)
        self.settings = settings
        self.taken = taken
        self.setWindowTitle("Edit synced folder" if pair else "Add a synced folder")
        self.setMinimumWidth(560)
        form = QFormLayout()

        self.local = QLineEdit()
        self.local.setPlaceholderText("Folder on this computer, e.g. ~/OneDrive")
        browse_local = QPushButton(QIcon.fromTheme("folder-open"), "Browse…")
        browse_local.clicked.connect(self.pick_local)
        row = QHBoxLayout()
        row.addWidget(self.local)
        row.addWidget(browse_local)
        form.addRow("Local folder:", row)

        self.remote = QComboBox()
        self.remote.setEditable(False)
        new_remote = QPushButton(QIcon.fromTheme("list-add"), "New remote…")
        new_remote.setToolTip("Opens `rclone config` in a terminal to connect a new cloud account")
        new_remote.clicked.connect(self.new_remote)
        reload_icon = QIcon.fromTheme("view-refresh")
        refresh = QPushButton(reload_icon, "" if not reload_icon.isNull() else "Reload")
        refresh.setToolTip("Reload the list of remotes")
        refresh.clicked.connect(self.load_remotes)
        row = QHBoxLayout()
        row.addWidget(self.remote, 1)
        row.addWidget(refresh)
        row.addWidget(new_remote)
        form.addRow("Cloud account:", row)

        self.remote_path = QLineEdit()
        self.remote_path.setPlaceholderText("Folder in the cloud, e.g. Documents (empty = top level)")
        browse_remote = QPushButton(QIcon.fromTheme("folder-cloud"), "Browse…")
        browse_remote.clicked.connect(self.pick_remote)
        row = QHBoxLayout()
        row.addWidget(self.remote_path)
        row.addWidget(browse_remote)
        form.addRow("Cloud folder:", row)

        self.name = QLineEdit()
        self.name.setPlaceholderText("short id, e.g. onedrive")
        self.name.setToolTip("Used in service names and logs: a-z, 0-9, - and _")
        form.addRow("Name:", self.name)
        self.name_edited = pair is not None
        self.name.textEdited.connect(lambda _: setattr(self, "name_edited", True))
        self.local.textChanged.connect(self.suggest_name)

        self.own_interval = QCheckBox("Use its own sync interval:")
        self.interval = IntervalEdit(settings.interval)
        self.own_interval.toggled.connect(self.interval.setEnabled)
        row = QHBoxLayout()
        row.addWidget(self.own_interval)
        row.addWidget(self.interval)
        form.addRow("Interval:", row)

        self.conflict = QComboBox()
        for key in CONFLICT_CHOICES:
            self.conflict.addItem(CONFLICT_LABELS[key], key)
        self.conflict.setToolTip("When a file changed on both sides since the last sync. "
                                 "The other copy is never thrown away: it is kept as file.conflict1")
        form.addRow("If a file changed on both sides:", self.conflict)

        adv = QGroupBox("Advanced")
        adv.setCheckable(True)
        adv.setChecked(False)
        advl = QFormLayout(adv)
        self.check_access = QCheckBox("Require the RCLONE_TEST safety marker on both sides")
        self.check_access.setToolTip("Stops a sync against an empty or unmounted folder, which could "
                                     "otherwise look like 'everything was deleted'.")
        self.extra = QLineEdit()
        self.extra.setPlaceholderText('extra rclone flags, e.g. --exclude "*.tmp"')
        advl.addRow(self.check_access)
        advl.addRow("Extra rclone flags:", self.extra)
        self.adv = adv
        adv_widgets = (self.check_access, self.extra, advl.labelForField(self.extra))

        def show_advanced(on: bool):
            for w in adv_widgets:
                w.setVisible(on)
            adv.setFlat(not on)  # collapsed: just the checkbox title, no empty frame
            self.adjustSize()

        adv.toggled.connect(show_advanced)

        self.error = QLabel()
        self.error.setStyleSheet("color: #da4453")
        self.error.setWordWrap(True)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.validate_and_accept)
        bb.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(adv)
        lay.addWidget(self.error)
        lay.addWidget(bb)

        # fill in
        self.pending_remote = None
        if pair:
            self.local.setText(_display_path(pair.local))
            if pair.remote_is_local_path:
                self.pending_remote, path = pair.remote, ""
            else:
                rname, path = pair.remote.split(":", 1)
                self.pending_remote = rname + ":"
            self.remote_path.setText(path)
            self.name.setText(pair.name)
            self.own_interval.setChecked(pair.interval_set)
            self.interval.set_span(pair.interval)
            self.conflict.setCurrentIndex(CONFLICT_CHOICES.index(pair.conflict_resolve))
            self.check_access.setChecked(pair.check_access)
            self.extra.setText(shlex.join(pair.extra_args))
            if not pair.check_access or pair.extra_args:
                adv.setChecked(True)
        else:
            self.check_access.setChecked(True)
        self.interval.setEnabled(self.own_interval.isChecked())
        adv.toggled.emit(adv.isChecked())
        self.load_remotes()

    # remotes
    def load_remotes(self):
        current = self.remote.currentData() or self.pending_remote
        self.remote.clear()
        self.remote.addItem("Loading…", None)
        run_async(self, lambda: pairsetup.list_remotes(self.settings), lambda r, e: self.remotes_loaded(r or [], current))

    def remotes_loaded(self, remotes: list[str], current: str | None):
        self.remote.clear()
        if current and current not in remotes:
            remotes = [current] + remotes
        if not remotes:
            self.remote.addItem("No rclone remotes yet: click “New remote…”", None)
            return
        for r in remotes:
            self.remote.addItem(r, r)
        if current:
            self.remote.setCurrentIndex(max(0, self.remote.findData(current)))

    def new_remote(self):
        if not desktop.open_in_terminal([self.settings.rclone, "config"]):
            QMessageBox.warning(self, "No terminal found", "Run `rclone config` in a terminal, then click the reload button.")
            return
        QMessageBox.information(self, "Connect a cloud account",
                                "Follow the steps in the terminal window (choose “n” for a new remote).\n\n"
                                "When it's done, click the reload button next to the list.")

    # pickers
    def pick_local(self):
        start = str(Path(self.local.text()).expanduser()) if self.local.text() else str(Path.home())
        d = QFileDialog.getExistingDirectory(self, "Choose the local folder", start)
        if d:
            self.local.setText(_display_path(Path(d)))

    def pick_remote(self):
        remote = self.remote.currentData()
        if not remote:
            QMessageBox.information(self, "Choose an account first", "Pick a cloud account from the list first.")
            return
        dlg = RemoteBrowser(self.settings, remote, self.remote_path.text(), self)
        if dlg.exec():
            self.remote_path.setText(dlg.chosen())

    def suggest_name(self, text: str):
        if self.name_edited:
            return
        base = re.sub(r"[^a-z0-9_-]+", "-", Path(text.rstrip("/")).name.lower()).strip("-_") or "cloud"
        name, n = base, 2
        while name in self.taken:
            name, n = f"{base}-{n}", n + 1
        self.name.setText(name[:64])

    # result
    def validate_and_accept(self):
        name = self.name.text().strip()
        problems = []
        if not NAME_RE.match(name):
            problems.append("Name may only use a-z, 0-9, - and _, starting with a letter or digit.")
        elif name in self.taken:
            problems.append(f"There is already a folder called “{name}”.")
        if not self.local.text().strip():
            problems.append("Choose a local folder.")
        if not self.remote.currentData():
            problems.append("Choose a cloud account.")
        try:
            shlex.split(self.extra.text())
        except ValueError as e:
            problems.append(f"Extra rclone flags: {e}")
        self.error.setText("\n".join(problems))
        if not problems:
            self.accept()

    def pair(self, default_interval: str) -> Pair:
        remote = self.remote.currentData()
        path = self.remote_path.text().strip().strip("/")
        full = remote if remote.startswith("/") else f"{remote}{path}"
        own = self.own_interval.isChecked()
        return Pair(
            name=self.name.text().strip(),
            local=Path(self.local.text().strip()).expanduser(),
            remote=full,
            interval=self.interval.span() if own else default_interval,
            interval_set=own,
            check_access=self.check_access.isChecked(),
            conflict_resolve=self.conflict.currentData(),
            extra_args=shlex.split(self.extra.text()),
        )


def _display_path(p: Path) -> str:
    home = str(Path.home())
    s = str(p)
    return "~" + s[len(home):] if s == home or s.startswith(home + "/") else s


def last_sync_text(name: str) -> str:
    out = units.systemctl("show", "--timestamp=unix", f"rclone-seamless@{name}.service", "-p", "Result",
                          "-p", "InactiveEnterTimestamp", "-p", "InactiveExitTimestamp",
                          "-p", "ActiveState").stdout
    info = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if info.get("ActiveState") in ("activating", "active"):
        return "syncing now…"

    def ts(key: str) -> float:
        try:
            return float(info.get(key, "").strip().lstrip("@") or 0)
        except ValueError:
            return 0

    finished = ts("InactiveEnterTimestamp")
    unit_failed = bool(finished) and info.get("Result", "success") != "success"
    rec = status.merge(status.read(name), unit_failed, ts("InactiveExitTimestamp"), finished)
    return "not synced yet" if rec is None else status.describe(rec)


# ---------------------------------------------------------------- main window

class SettingsDialog(QDialog):
    saved = pyqtSignal(object)  # Settings

    def __init__(self, settings: Settings | None = None, *, from_tray: bool = False, parent=None):
        super().__init__(parent)
        self.from_tray = from_tray
        self.load_error = None
        if settings is None:
            if not config_path().exists():
                settings = Settings()  # first run: start empty
            else:
                try:
                    settings = load()
                except ConfigError as e:
                    self.load_error = str(e)
                    settings = Settings()
        self.original = settings
        self.s = copy.deepcopy(settings)
        self.setWindowTitle("Seamless rclone — Settings")
        self.setWindowIcon(QIcon.fromTheme(APP_ID))
        self.resize(760, 520)

        tabs = QTabWidget()
        tabs.addTab(self.build_folders(), QIcon.fromTheme("folder-cloud"), "Synced folders")
        tabs.addTab(self.build_general(), QIcon.fromTheme("configure"), "General")

        self.busy = QProgressBar()
        self.busy.setRange(0, 0)
        self.busy.hide()
        self.status = QLabel()
        self.status.setWordWrap(True)
        if self.load_error:
            self.status.setText(f"⚠ Could not read the existing settings ({self.load_error}). "
                                "Saving will replace them; the old file is kept as config.toml.bak.")

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        open_file = self.buttons.addButton("Open settings file", QDialogButtonBox.ButtonRole.HelpRole)
        open_file.clicked.connect(self.open_file)
        self.buttons.accepted.connect(self.on_save)
        self.buttons.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.addWidget(tabs)
        lay.addWidget(self.status)
        lay.addWidget(self.busy)
        lay.addWidget(self.buttons)
        self.refresh_table()

    # ----- tabs
    def build_general(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        self.g_interval = IntervalEdit(self.s.interval)
        form.addRow("Sync every:", self.g_interval)
        self.g_shutdown = QCheckBox("Sync one last time when logging out, shutting down or restarting")
        self.g_wake = QCheckBox("Sync after waking from sleep")
        self.g_notify = QCheckBox("Show a notification when a sync fails")
        self.g_tray = QCheckBox("Show the tray icon")
        for box, val in ((self.g_shutdown, self.s.sync_on_shutdown), (self.g_wake, self.s.sync_on_wake),
                         (self.g_notify, self.s.notify_on_failure), (self.g_tray, self.s.tray)):
            box.setChecked(val)
            form.addRow(box)

        limit = desktop.shutdown_limit_minutes()
        if limit is not None:
            if limit >= 30:
                text = f"Your system lets the shutdown sync run for up to {limit} minutes."
            else:
                text = (f"Your system lets the shutdown sync run for at most <b>{limit} min</b>; a larger upload "
                        "is finished at the next login. Allowing up to 30 minutes needs one admin command.")
            info = QLabel(text)
            info.setWordWrap(True)
            form.addRow(info)
            if limit < 30:
                copy_btn = QPushButton(QIcon.fromTheme("edit-copy"), "Copy the command")
                copy_btn.clicked.connect(self.copy_limit_command)
                form.addRow("", copy_btn)

        self.g_icon = QLineEdit(self.s.icon)
        self.g_icon.setPlaceholderText("default (bundled icon)")
        self.g_icon.setToolTip("Any icon name from your icon theme, e.g. folder-cloud")
        form.addRow("Tray icon name:", self.g_icon)
        return w

    def build_folders(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        intro = QLabel("Each row keeps a folder on this computer and a folder in the cloud identical.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.table = QTreeWidget()
        self.table.setRootIsDecorated(False)
        self.table.setHeaderLabels(["Name", "On this computer", "In the cloud", "Status"])
        self.table.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemDoubleClicked.connect(lambda *_: self.edit_pair())
        lay.addWidget(self.table)
        row = QHBoxLayout()
        for text, icon, slot in (("Add…", "list-add", self.add_pair), ("Edit…", "document-edit", self.edit_pair),
                                 ("Remove", "list-remove", self.remove_pair),
                                 ("Sync now", "view-refresh", self.sync_selected)):
            b = QPushButton(QIcon.fromTheme(icon), text)
            b.clicked.connect(slot)
            row.addWidget(b)
        row.addStretch()
        lay.addLayout(row)
        return w

    def refresh_table(self):
        self.table.clear()
        saved_names = {p.name for p in self.original.pairs}
        for p in self.s.pairs:
            status = last_sync_text(p.name) if p.name in saved_names else "new — synced after Save"
            item = QTreeWidgetItem([p.name, _display_path(p.local), p.remote, status])
            item.setData(0, Qt.ItemDataRole.UserRole, p.name)
            self.table.addTopLevelItem(item)
        if not self.s.pairs:
            self.table.addTopLevelItem(QTreeWidgetItem(["", "No folders yet: click “Add…”", "", ""]))

    def selected_pair(self) -> Pair | None:
        item = self.table.currentItem()
        name = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        return next((p for p in self.s.pairs if p.name == name), None)

    # ----- folder actions
    def add_pair(self):
        dlg = PairDialog(self.s, None, {p.name for p in self.s.pairs}, self)
        if dlg.exec():
            self.s.pairs.append(dlg.pair(self.g_interval.span()))
            self.refresh_table()

    def edit_pair(self):
        p = self.selected_pair()
        if not p:
            return
        dlg = PairDialog(self.s, p, {q.name for q in self.s.pairs} - {p.name}, self)
        if dlg.exec():
            self.s.pairs[self.s.pairs.index(p)] = dlg.pair(self.g_interval.span())
            self.refresh_table()

    def remove_pair(self):
        p = self.selected_pair()
        if not p:
            return
        r = QMessageBox.question(self, "Stop syncing this folder?",
                                 f"Stop syncing “{p.name}”?\n\nNo files are deleted, on this computer or "
                                 "in the cloud; they just stop being kept in step.")
        if r == QMessageBox.StandardButton.Yes:
            self.s.pairs.remove(p)
            self.refresh_table()

    def sync_selected(self):
        p = self.selected_pair()
        if not p:
            return
        if p.name not in {q.name for q in self.original.pairs}:
            QMessageBox.information(self, "Save first", "This folder is new. Click Save to set it up and sync it.")
            return
        units.systemctl("start", "--no-block", f"rclone-seamless@{p.name}.service")
        self.status.setText(f"Syncing {p.name}… (watch the tray icon)")

    # ----- misc
    def copy_limit_command(self):
        cmd = ("sudo mkdir -p /etc/systemd/system/user@.service.d && "
               "printf '[Service]\\nTimeoutStopSec=30min\\n' | sudo tee "
               f"/etc/systemd/system/user@.service.d/{APP_ID}-timeout.conf && sudo systemctl daemon-reload")
        QGuiApplication.clipboard().setText(cmd)
        self.status.setText("Command copied. Paste it into a terminal; it asks for your password.")

    def open_file(self):
        path = config_path()
        if not path.exists():
            QMessageBox.information(self, "No settings file yet", "Click Save first to create it.")
            return
        subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def collect(self) -> Settings:
        s = copy.deepcopy(self.s)
        s.interval = self.g_interval.span()
        s.sync_on_shutdown = self.g_shutdown.isChecked()
        s.sync_on_wake = self.g_wake.isChecked()
        s.notify_on_failure = self.g_notify.isChecked()
        s.tray = self.g_tray.isChecked()
        s.icon = self.g_icon.text().strip()
        for p in s.pairs:
            if not p.interval_set:
                p.interval = s.interval
        return s

    # ----- save flow: check -> (preview + confirm first syncs) -> first syncs -> write -> apply
    def set_busy(self, text: str | None):
        self.busy.setVisible(text is not None)
        self.buttons.setEnabled(text is None)
        if text is not None:
            self.status.setText(text)

    def changed_pairs(self, new: Settings) -> list[Pair]:
        before = {p.name: (p.local, p.remote) for p in self.original.pairs}
        return [p for p in new.pairs if before.get(p.name) != (p.local, p.remote)]

    def on_save(self):
        self.new = self.collect()
        todo = self.changed_pairs(self.new)
        if not todo:
            self.write_and_apply()
            return
        self.set_busy("Checking " + ", ".join(p.name for p in todo) + "…")

        def check():
            result = []
            for p in todo:
                pairsetup.prepare(self.new, p)
                if pairsetup.needs_resync(self.new, p)[0]:
                    result.append((p, pairsetup.resync_preview(self.new, p)))
            return result

        run_async(self, check, self.checked)

    def checked(self, first_syncs, err):
        if err:
            self.set_busy(None)
            self.status.setText(f"⚠ {err}")
            return
        if not first_syncs:
            self.write_and_apply()
            return
        lines = []
        for p, files in first_syncs:
            lines.append(f"<b>{p.name}</b>: {_display_path(p.local)} ⇄ {p.remote}")
            if files:
                shown = "<br>".join(f"&nbsp;&nbsp;• {f}" for f in files[:PREVIEW_MAX])
                more = f"<br>&nbsp;&nbsp;… and {len(files) - PREVIEW_MAX} more" if len(files) > PREVIEW_MAX else ""
                lines.append(f"{len(files)} file(s) to copy:<br>{shown}{more}")
            else:
                lines.append("Both sides already match.")
        box = QMessageBox(self)
        box.setWindowTitle("First sync")
        box.setIcon(QMessageBox.Icon.Question)
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText("These folders have not been synced before. The first sync merges both sides: "
                    "<b>nothing is deleted</b>, and files are copied so both end up with the newer "
                    "version.<br><br>" + "<br>".join(lines))
        box.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Ok).setText("Run first sync and save")
        if box.exec() != QMessageBox.StandardButton.Ok:
            self.set_busy(None)
            self.status.setText("Not saved.")
            return
        self.set_busy("Running the first sync… (this can take a while for big folders)")

        def resync():
            for p, _ in first_syncs:
                rc, out = pairsetup.run_resync(self.new, p, capture=True)
                if rc != 0:
                    tail = "\n".join(out.strip().splitlines()[-6:])
                    raise pairsetup.SetupError(f"First sync of {p.name} failed (exit {rc}):\n{tail}")

        run_async(self, resync, lambda _, e: self.write_and_apply() if not e else self.failed(e))

    def failed(self, err):
        self.set_busy(None)
        self.status.setText(f"⚠ {err}\nNothing was saved.")

    def write_and_apply(self):
        try:
            save(self.new)
        except (ConfigError, OSError) as e:
            self.failed(e)
            return
        self.set_busy("Applying…")
        log = []

        def apply():
            units.apply(self.new, log=log.append, from_tray=self.from_tray)
            return log

        run_async(self, apply, self.applied)

    def applied(self, _log, err):
        self.set_busy(None)
        if err:
            self.status.setText(f"Settings were saved, but applying them failed: {err}\n"
                                f"Run `{APP_ID} apply` in a terminal to see details.")
            return
        notify.send("Settings saved", "Seamless rclone is using the new settings.", transient=True)
        self.saved.emit(self.new)
        self.accept()


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(APP_ID)
    app.setDesktopFileName(APP_ID)
    dlg = SettingsDialog()
    dlg.show()
    return app.exec()
