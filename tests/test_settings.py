"""Config writer and Settings window tests.  Run:  python -m unittest discover -s tests"""
import os
import shutil
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from rclone_seamless import config  # noqa: E402
from rclone_seamless.config import ConfigError, Pair, Settings  # noqa: E402

try:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtCore import QEventLoop, QTimer
    from PyQt6.QtWidgets import QApplication, QMessageBox
    HAVE_QT = True
except ImportError:
    HAVE_QT = False

HAVE_RCLONE = shutil.which("rclone") is not None


class WriterTests(unittest.TestCase):
    def roundtrip(self, s: Settings) -> Settings:
        return config.parse(tomllib.loads(config.dump(s)))

    def test_example_roundtrip(self):
        s = config.parse(tomllib.loads(config.EXAMPLE))
        self.assertEqual(self.roundtrip(s), s)

    def test_full_roundtrip(self):
        home = Path.home()
        s = Settings(interval="15min", sync_on_wake=False, tray=False, icon="folder-cloud",
                     rclone="/opt/rclone", pairs=[
                         Pair("docs", home / "Documents/Cloud Docs", "od:Docs/ünï", interval="15min"),
                         Pair("pics", Path("/data/pics"), "gd:Pictures", interval="1h", interval_set=True,
                              check_access=False, conflict_resolve="path2",
                              extra_args=["--exclude", '*.tmp "quoted"', "--max-delete", "10"]),
                     ])
        text = config.dump(s)
        self.assertIn('local = "~/Documents/Cloud Docs"', text)      # home collapsed to ~
        self.assertNotIn('interval = "15min"\n\n', text.split("[[pair]]")[1])  # inherited: not written
        self.assertEqual(self.roundtrip(s), s)

    def test_global_interval_change_follows_to_inheriting_pairs(self):
        s = config.parse(tomllib.loads('[general]\ninterval="10min"\n[[pair]]\nname="a"\nlocal="/a"\nremote="r:a"'))
        s.interval = "30min"
        self.assertEqual(self.roundtrip(s).pairs[0].interval, "30min")

    def test_save_keeps_backup_and_rejects_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            path.write_text("# hand-written\n")
            good = Settings(pairs=[Pair("a", Path("/a"), "r:a")])
            config.save(good, path)
            self.assertEqual((Path(d) / "config.toml.bak").read_text(), "# hand-written\n")
            self.assertEqual(config.load(path), good)
            before = path.read_text()
            with self.assertRaises(ConfigError):
                config.save(Settings(pairs=[Pair("Bad Name", Path("/a"), "r:a")]), path)
            self.assertEqual(path.read_text(), before)              # untouched on error
            self.assertEqual([p.name for p in Path(d).iterdir() if p.name.startswith(".config-")], [])

    def test_timespans(self):
        self.assertEqual(config.timespan_minutes("1h 30min"), 90)
        self.assertEqual(config.timespan_minutes("10min"), 10)
        self.assertEqual(config.timespan_minutes("20s"), 1)
        self.assertEqual(config.minutes_span(120), "2h")
        self.assertEqual(config.minutes_span(45), "45min")


def wait_until(cond, timeout_ms=30000):
    loop = QEventLoop()
    timer = QTimer()
    timer.timeout.connect(lambda: loop.quit() if cond() else None)
    timer.start(50)
    QTimer.singleShot(timeout_ms, loop.quit)
    loop.exec()
    timer.stop()
    return cond()


@unittest.skipUnless(HAVE_QT, "PyQt6 not installed")
class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._env = dict(os.environ)
        os.environ.update(XDG_CONFIG_HOME=str(self.tmp / "cfg"), XDG_CACHE_HOME=str(self.tmp / "cache"),
                          XDG_STATE_HOME=str(self.tmp / "state"), XDG_RUNTIME_DIR=str(self.tmp))
        # never touch the real systemd or show notifications from tests
        self.patches = [mock.patch("rclone_seamless.units.apply"),
                        mock.patch("rclone_seamless.units.systemctl"),
                        mock.patch("rclone_seamless.notify.send")]
        self.apply = self.patches[0].start()
        for p in self.patches[1:]:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_first_run_starts_empty(self):
        from rclone_seamless.settings import SettingsDialog
        dlg = SettingsDialog()
        self.assertIsNone(dlg.load_error)
        self.assertEqual(dlg.s.pairs, [])
        dlg.deleteLater()

    def test_general_tab_and_pair_dialog_values(self):
        from rclone_seamless.settings import PairDialog, SettingsDialog
        s = Settings(interval="10min", pairs=[Pair("od", Path.home() / "OneDrive", "OneDrive:rclone",
                                                   conflict_resolve="older")])
        dlg = SettingsDialog(s)
        dlg.g_interval.set_span("2h")
        dlg.g_wake.setChecked(False)
        out = dlg.collect()
        self.assertEqual((out.interval, out.sync_on_wake), ("2h", False))
        self.assertEqual(out.pairs[0].interval, "2h")       # inherits the new global interval

        pd = PairDialog(s, s.pairs[0], set())
        self.assertTrue(wait_until(lambda: pd.remote.findData("OneDrive:") >= 0, 15000))
        self.assertEqual(pd.local.text(), "~/OneDrive")
        self.assertEqual(pd.remote_path.text(), "rclone")
        p = pd.pair("10min")
        self.assertEqual((p.name, p.remote, p.conflict_resolve, p.local),
                         ("od", "OneDrive:rclone", "older", Path.home() / "OneDrive"))
        pd.own_interval.setChecked(True)
        pd.interval.set_span("5min")
        self.assertEqual((pd.pair("10min").interval, pd.pair("10min").interval_set), ("5min", True))
        pd.name.setText("Bad Name")
        pd.validate_and_accept()
        self.assertIn("a-z", pd.error.text())
        for w in (dlg, pd):
            w.deleteLater()

    @unittest.skipUnless(HAVE_RCLONE, "rclone not installed")
    def test_save_new_pair_runs_previewed_first_sync(self):
        from rclone_seamless.settings import SettingsDialog
        local, remote = self.tmp / "L", self.tmp / "R"
        remote.mkdir()
        (remote / "hello.txt").write_text("hi")
        dlg = SettingsDialog()
        dlg.s.pairs.append(Pair("t", local, str(remote)))
        shown = {}

        def fake_exec(box):
            shown["text"] = box.text()
            return QMessageBox.StandardButton.Ok

        with mock.patch.object(QMessageBox, "exec", fake_exec):
            dlg.on_save()
            self.assertTrue(wait_until(lambda: self.apply.called or "⚠" in dlg.status.text()), dlg.status.text())
        self.assertIn("hello.txt", shown.get("text", ""))           # preview listed the file
        self.assertTrue((local / "hello.txt").exists())             # first sync ran
        self.assertTrue((local / "RCLONE_TEST").exists() and (remote / "RCLONE_TEST").exists())
        saved = config.load()
        self.assertEqual([p.name for p in saved.pairs], ["t"])
        self.assertEqual(self.apply.call_args.kwargs.get("from_tray"), False)
        dlg.deleteLater()

    @unittest.skipUnless(HAVE_RCLONE, "rclone not installed")
    def test_cancelling_first_sync_saves_nothing(self):
        from rclone_seamless.settings import SettingsDialog
        (self.tmp / "R").mkdir()
        dlg = SettingsDialog()
        dlg.s.pairs.append(Pair("t", self.tmp / "L", str(self.tmp / "R")))
        with mock.patch.object(QMessageBox, "exec", lambda box: QMessageBox.StandardButton.Cancel):
            dlg.on_save()
            self.assertTrue(wait_until(lambda: dlg.status.text() == "Not saved."), dlg.status.text())
        self.assertFalse(config.config_path().exists())
        self.apply.assert_not_called()
        dlg.deleteLater()


if __name__ == "__main__":
    unittest.main()
