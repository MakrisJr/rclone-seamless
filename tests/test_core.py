"""Run with:  python -m unittest discover -s tests   (from the repo root)"""
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from rclone_seamless import config, sync, units  # noqa: E402
from rclone_seamless.config import ConfigError  # noqa: E402

HAVE_RCLONE = shutil.which("rclone") is not None


def parse(text: str):
    return config.parse(tomllib.loads(text))


class ConfigTests(unittest.TestCase):
    def test_example_parses(self):
        s = parse(config.EXAMPLE)
        self.assertEqual(len(s.pairs), 1)
        self.assertEqual(s.pairs[0].interval, "10min")
        self.assertTrue(s.pairs[0].check_access)

    def test_defaults_and_overrides(self):
        s = parse('''
[general]
interval = "15min"
sync_on_wake = false
[[pair]]
name = "a"
local = "~/A"
remote = "r:A"
[[pair]]
name = "b-2"
local = "/tmp/B"
remote = "r:B"
interval = "1h"
conflict_resolve = "path1"
extra_args = ["--exclude", "*.tmp"]
''')
        a, b = s.pairs
        self.assertFalse(s.sync_on_wake)
        self.assertEqual(a.interval, "15min")
        self.assertEqual(a.local, Path(os.path.expanduser("~/A")))
        self.assertEqual(b.interval, "1h")
        self.assertEqual(b.conflict_resolve, "path1")
        self.assertEqual(s.pair("b-2"), b)

    def test_rejects_bad_input(self):
        bad = [
            '[[pair]]\nname="Bad Name"\nlocal="/x"\nremote="r:x"',
            '[[pair]]\nname="a"\nlocal="/x"',
            '[[pair]]\nname="a"\nlocal="/x"\nremote="r:x"\n[[pair]]\nname="a"\nlocal="/y"\nremote="r:y"',
            '[[pair]]\nname="a"\nlocal="/x"\nremote="r:x"\ninterval="soon"',
            '[[pair]]\nname="a"\nlocal="/x"\nremote="r:x"\nconflict_resolve="random"',
            '[general]\ntray="yes"',
        ]
        for text in bad:
            with self.subTest(text=text), self.assertRaises(ConfigError):
                parse(text)

    def test_local_remote_detection(self):
        s = parse('[[pair]]\nname="a"\nlocal="/x"\nremote="/backup/x"\n'
                  '[[pair]]\nname="b"\nlocal="/y"\nremote="od:y"')
        self.assertTrue(s.pairs[0].remote_is_local_path)
        self.assertFalse(s.pairs[1].remote_is_local_path)


class CommandTests(unittest.TestCase):
    def test_bisync_command(self):
        s = parse('[[pair]]\nname="a"\nlocal="/x"\nremote="r:x"\nextra_args=["--exclude","*.tmp"]')
        cmd = sync.bisync_command(s, s.pairs[0], ["--dry-run"])
        self.assertEqual(cmd[:4], ["rclone", "bisync", "/x", "r:x"])
        self.assertIn("--check-access", cmd)
        self.assertIn("--recover", cmd)
        self.assertEqual(cmd[cmd.index("--conflict-resolve") + 1], "newer")
        self.assertEqual(cmd[-3:], ["--exclude", "*.tmp", "--dry-run"])
        self.assertNotIn("--contimeout", cmd)
        self.assertIn("--contimeout", sync.bisync_command(s, s.pairs[0], shutdown=True))


class UnitTests(unittest.TestCase):
    def test_templates(self):
        t = units.templates("/usr/bin/rclone-seamless")
        self.assertIn("ExecStart=/usr/bin/rclone-seamless sync %i", t["rclone-seamless@.service"])
        self.assertIn("ExecStop=/usr/bin/rclone-seamless sync %i --shutdown", t["rclone-seamless-shutdown@.service"])
        self.assertIn("plasma-plasmashell.service", t["rclone-seamless-shutdown@.service"])

    def test_units_verify(self):
        if not shutil.which("systemd-analyze"):
            self.skipTest("no systemd-analyze")
        with tempfile.TemporaryDirectory() as d:
            units.write_units(Path(d), "/usr/bin/true")
            files = sorted(str(p) for p in Path(d).iterdir() if "@" not in p.name)
            r = subprocess.run(["systemd-analyze", "--user", "verify", *files], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_interval_dropin_resets_default(self):
        self.assertEqual(units.interval_dropin("5min"), "[Timer]\nOnUnitInactiveSec=\nOnUnitInactiveSec=5min\n")

    def test_dbus_unit_path(self):
        try:
            from rclone_seamless.tray import unit_path
        except ImportError:
            self.skipTest("PyQt6 not installed")
        self.assertEqual(unit_path("rclone-seamless@my_pair.service"),
                         "/org/freedesktop/systemd1/unit/rclone_2dseamless_40my_5fpair_2eservice")

    def test_suspend_uses_system_scope(self):
        # `systemctl --user suspend` fails ("Bad action for --user mode"), silently breaking
        # "Sync, then sleep". Suspend must go through the system manager / logind.
        try:
            from rclone_seamless import tray
        except ImportError:
            self.skipTest("PyQt6 not installed")
        from unittest import mock
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(tray.subprocess, "run", return_value=done) as run, \
                mock.patch.object(tray.notify, "send") as send:
            tray.suspend_now()
        self.assertEqual(run.call_args.args[0], ["systemctl", "suspend"])
        send.assert_not_called()
        failed = subprocess.CompletedProcess([], 1, "", "Access denied")
        with mock.patch.object(tray.subprocess, "run", return_value=failed), \
                mock.patch.object(tray.notify, "send") as send:
            tray.suspend_now()
        send.assert_called_once()
        self.assertIn("Access denied", send.call_args.args[1])


@unittest.skipUnless(HAVE_RCLONE, "rclone not installed")
class EndToEndTests(unittest.TestCase):
    """Real bisync between two local folders (no network, no systemd)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.local, self.remote = self.tmp / "local", self.tmp / "remote"
        self.remote.mkdir()
        self._env = dict(os.environ)
        os.environ["XDG_RUNTIME_DIR"] = str(self.tmp)
        os.environ["XDG_CACHE_HOME"] = str(self.tmp / "cache")  # keep bisync state out of ~/.cache
        self.settings = parse(f'[general]\nnotify_on_failure=false\n'
                              f'[[pair]]\nname="t"\nlocal="{self.local}"\nremote="{self.remote}"')
        self.pair = self.settings.pairs[0]

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_first_sync_then_two_way(self):
        from rclone_seamless.cli import needs_resync, setup_pair
        (self.remote / "from-remote.txt").write_text("r")
        self.local.mkdir()
        (self.local / "from-local.txt").write_text("l")

        self.assertTrue(needs_resync(self.settings, self.pair)[0])
        self.assertTrue(setup_pair(self.settings, self.pair, assume_yes=True))
        self.assertTrue((self.local / "from-remote.txt").exists())
        self.assertTrue((self.remote / "from-local.txt").exists())
        self.assertTrue((self.remote / "RCLONE_TEST").exists())
        self.assertFalse(needs_resync(self.settings, self.pair)[0])

        (self.local / "new.txt").write_text("n")
        (self.remote / "from-remote.txt").unlink()
        self.assertEqual(sync.run(self.settings, self.pair), 0)
        self.assertTrue((self.remote / "new.txt").exists())
        self.assertFalse((self.local / "from-remote.txt").exists())

    def test_check_access_blocks_missing_marker(self):
        from rclone_seamless.cli import setup_pair
        self.local.mkdir()
        self.assertTrue(setup_pair(self.settings, self.pair, assume_yes=True))
        (self.remote / "RCLONE_TEST").unlink()   # e.g. the remote folder got emptied
        self.assertNotEqual(sync.run(self.settings, self.pair), 0)


if __name__ == "__main__":
    unittest.main()
