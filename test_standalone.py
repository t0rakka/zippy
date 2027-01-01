import configparser
from contextlib import nullcontext
import io
from threading import Barrier
import itertools
from unittest.mock import patch
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from backup import Progress, mirror, transfer_settings


class LocalSFTP:
    def listdir_attr(self, folder):
        from types import SimpleNamespace
        return [SimpleNamespace(filename=p.name, st_mode=p.stat().st_mode,
                                st_size=p.stat().st_size, st_mtime=int(p.stat().st_mtime))
                for p in Path(folder).iterdir()]

    def open(self, name, mode):
        return open(name, mode)


class Standalone(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dest = self.root / "example.org"
        self.meta = self.dest / ".zippy"
        self.meta.mkdir(parents=True)
        self.remote = self.root / "site"
        self.remote.mkdir()

    def test_backup(self):
        src = self.remote / ".htaccess"
        src.write_bytes(b"first")
        dest = self.dest / "public_html/.htaccess"
        def run(**kwargs):
            mirror(LocalSFTP(), str(self.remote), self.dest, **kwargs)
        run(dry=True)
        self.assertFalse(dest.exists())
        run()
        stamp = src.stat().st_mtime
        src.write_bytes(b"other")
        os.utime(src, (stamp, stamp))
        run()
        self.assertEqual(dest.read_bytes(), b"first")
        run(verify=True)
        self.assertEqual(dest.read_bytes(), b"other")
        src.unlink()
        run()
        self.assertFalse(dest.exists())
        self.assertEqual({p.read_bytes() for p in (self.meta / "objects").iterdir()}, {b"first", b"other"})
        self.assertEqual(json.loads((self.meta / "backup.json").read_bytes()), {})

    def test_backup_phase_labels(self):
        def run():
            output = io.StringIO()
            output.isatty = lambda: True
            with patch("sys.stderr", output):
                mirror(LocalSFTP(), str(self.remote), self.dest)
            return output.getvalue()

        old = self.remote / "old.zip"
        old.write_bytes(b"old")
        self.assertIn("Installing files  1/1", run())
        old.unlink()
        new = self.remote / "new.zip"
        new.write_bytes(b"new")
        self.assertIn("Updating files  2/2", run())
        new.unlink()
        self.assertIn("Removing files  1/1", run())

    def test_history_only_for_displaced_files(self):
        def run():
            output = io.StringIO()
            output.isatty = lambda: True
            with patch("sys.stderr", output):
                mirror(LocalSFTP(), str(self.remote), self.dest)
            return output.getvalue()

        local = self.dest / "public_html"
        for name in ("lost", "changed"):
            (self.remote / name).write_bytes(b"old")
        self.assertNotIn("Saving history", run())
        (local / "lost").unlink()
        self.assertNotIn("Saving history", run())
        self.assertFalse((self.meta / "history").exists())
        self.assertFalse((self.meta / "objects").exists())
        self.assertEqual((local / "lost").read_bytes(), b"old")
        (local / "lost").unlink()
        (self.remote / "changed").write_bytes(b"updated")
        (self.remote / "new").write_bytes(b"added")
        self.assertIn("Saving history  1/1", run())
        self.assertEqual([p.read_bytes() for p in (self.meta / "objects").iterdir()], [b"old"])

    def test_parallel_scans(self):
        barrier = Barrier(2, timeout=5)
        listings = []

        class Channel(LocalSFTP):
            def listdir_attr(self, folder):
                listings.append(folder)
                if Path(folder).name in ("left", "right"):
                    barrier.wait()
                return super().listdir_attr(folder)

        for name in ("left", "right"):
            sub = self.remote / name
            sub.mkdir()
            (sub / "file").write_bytes(b"asset")

        def run(**kwargs):
            listings.clear()
            mirror(Channel(), str(self.remote), self.dest, workers=2,
                   open_channel=lambda: nullcontext(Channel()), **kwargs)
            return len(listings)

        self.assertEqual(run(), 6)
        self.assertEqual(run(), 3)
        self.assertEqual(run(verify=True), 6)
        (self.remote / "left/file").unlink()
        self.assertEqual(run(), 6)

    def test_scan_change_prevents_install(self):
        source = self.remote / "asset"
        source.write_bytes(b"first")

        class Moving(LocalSFTP):
            def open(self, name, mode):
                (source.parent / "new").touch()
                return super().open(name, mode)

        with self.assertRaisesRegex(ValueError, "Remote changed"):
            mirror(Moving(), str(self.remote), self.dest)
        self.assertFalse((self.dest / "public_html").exists())
        self.assertFalse((self.meta / "backup.json").exists())

    def test_meter_colors(self):
        def render(columns, no_color=""):
            output = io.StringIO()
            output.isatty = lambda: True
            with patch.dict(os.environ, TERM="xterm", NO_COLOR=no_color), \
                    patch("sys.stderr", output), patch("backup.time.monotonic") as clock, \
                    patch("backup.shutil.get_terminal_size", return_value=os.terminal_size((columns, 24))):
                meter = Progress()
                clock.return_value = 0
                meter.transfer(0, 2097152, 0, 1, "demo")
                clock.return_value = 1
                meter.transfer(1048576, 2097152, 0, 1, "demo")
                return output.getvalue().split("\r")[-1], meter.width

        line, width = render(100)
        self.assertIn("\033[93m1.05 MB/s\033[0m", line)
        self.assertIn("\033[92m1.0/2.0 MiB\033[0m", line)
        plain, plain_width = render(100, "1")
        self.assertIn("1.0/2.0 MiB  1.05 MB/s  0/1", plain)
        self.assertNotIn("\033", plain)
        self.assertEqual(width, plain_width)
        narrow, width = render(42)
        self.assertEqual(width, 41)
        self.assertNotIn("\033", narrow)

    def test_transfer_rate(self):
        output = io.StringIO()
        output.isatty = lambda: True
        with patch("sys.stderr", output), patch("backup.time.monotonic") as clock:
            meter = Progress()
            for seconds, done, expected in [
                (0, 0, "--"),
                (1, 20_000, "20.0 KB/s"),
                (4, 3_020_000, "1000.0 KB/s"),
                (7, 9_020_000, "2.00 MB/s"),
                (10, 9_080_000, "0.91 MB/s"),
            ]:
                clock.return_value = seconds
                meter.transfer(done, 9_080_000, 1, 1, "demo", finished=seconds == 10)
                self.assertIn(expected, output.getvalue().split("\r")[-1])

    def test_rate_hysteresis(self):
        output = io.StringIO()
        output.isatty = lambda: True
        with patch("sys.stderr", output), patch("backup.time.monotonic") as clock:
            meter = Progress()
            clock.return_value = 0
            meter.transfer(0, 30_000_000, 1, 1, "demo")
            done = 0
            for speed, unit in [(1000, "MB/s"), (900, "MB/s"), (899, "KB/s"),
                                (1001, "KB/s"), (1100, "KB/s"), (1101, "MB/s"),
                                (999, "MB/s")]:
                clock.return_value += 3
                done += speed * 3000
                meter.transfer(done, 30_000_000, 1, 1, "demo")
                self.assertIn(unit, output.getvalue().split("\r")[-1])

    def test_check_meters(self):
        for name in ("one", "two"):
            (self.remote / name).write_bytes(b"asset")
        output = io.StringIO()
        output.isatty = lambda: True
        with patch("sys.stderr", output), patch.dict(os.environ, NO_COLOR="1"), \
                patch("backup.shutil.get_terminal_size", return_value=os.terminal_size((80, 24))), \
                patch("backup.time.monotonic", side_effect=itertools.count(1)):
            mirror(LocalSFTP(), str(self.remote), self.dest, dry=True)
        text = output.getvalue()
        self.assertIn("Scanning  2 files", text)
        for phase in ("Checking local files", "Comparing local files", "Rechecking"):
            self.assertIn(phase + " [--------------------]   0%  0/2", text)
            self.assertIn(phase + " [####################] 100%  2/2", text)
        self.assertIn("Checking local files [##########----------]  50%  1/2", text)

    def test_progress(self):
        src = self.remote / "large.bin"
        src.write_bytes(b"x" * 131072)
        def run(tty=True, **kwargs):
            output = io.StringIO()
            output.isatty = lambda: tty
            with patch("sys.stderr", output), patch("backup.time.monotonic", side_effect=itertools.count(1)):
                mirror(LocalSFTP(), str(self.remote), self.dest, **kwargs)
            return output.getvalue()

        progress = run(dry=True)
        self.assertIn(" 50%", progress)
        self.assertIn("100%", progress)
        self.assertIn("large.bin", progress)
        self.assertEqual(run(tty=False), "")
        self.assertNotIn("Download", run())
        (self.remote / "empty").touch()
        self.assertIn("100%", run())
        self.assertIn(" 50%", run(verify=True))

    def test_parallel_downloads(self):
        channels = set()
        calls = []
        barrier = Barrier(4, timeout=5)

        class Reader(io.BytesIO):
            def prefetch(self, file_size, max_concurrent_requests):
                calls.append((file_size, max_concurrent_requests))
                barrier.wait()

        class Channel(LocalSFTP):
            def open(self, name, mode):
                channels.add(self)
                return Reader(Path(name).read_bytes())

        for i in range(4):
            (self.remote / str(i)).write_bytes(bytes([i]) * 65536)
        mirror(Channel(), str(self.remote), self.dest, workers=4, prefetch=16,
               open_channel=lambda: nullcontext(Channel()))
        self.assertEqual(len(channels), 4)
        self.assertEqual(calls, [(65536, 16)] * 4)
        for src in self.remote.iterdir():
            self.assertEqual((self.dest / "public_html" / src.name).read_bytes(), src.read_bytes())

    def test_channel_limit_and_parallel_failure(self):
        for name in ("one", "two"):
            (self.remote / name).write_bytes(b"first")
        mirror(LocalSFTP(), str(self.remote), self.dest, workers=4, open_channel=lambda: None)
        before = (self.meta / "backup.json").read_bytes()
        (self.remote / "one").write_bytes(b"new")
        (self.remote / "two").write_bytes(b"updated")

        class Broken(LocalSFTP):
            def open(self, name, mode):
                if Path(name).name == "one":
                    raise OSError("disconnected")
                return super().open(name, mode)

        with self.assertRaisesRegex(OSError, "disconnected"):
            mirror(Broken(), str(self.remote), self.dest, workers=2,
                   open_channel=lambda: nullcontext(Broken()))
        self.assertEqual((self.meta / "backup.json").read_bytes(), before)
        for name in ("one", "two"):
            self.assertEqual((self.dest / "public_html" / name).read_bytes(), b"first")

    def test_transfer_settings(self):
        config = configparser.ConfigParser()
        config.add_section("site")
        site = config["site"]
        self.assertEqual(transfer_settings(site), (1, 0))
        site.update(workers="4", prefetch="16")
        self.assertEqual(transfer_settings(site), (4, 16))
        for key, value in (("workers", "0"), ("prefetch", "65")):
            with patch.dict(site, {key: value}), self.assertRaises(ValueError):
                transfer_settings(site)

    def test_interrupted_backup(self):
        src = self.remote / "index"
        src.write_bytes(b"live")
        mirror(LocalSFTP(), str(self.remote), self.dest)
        src.write_bytes(b"changed")
        class Moving(LocalSFTP):
            def open(self, name, mode):
                src.write_bytes(b"short")
                return super().open(name, mode)
        with self.assertRaises(ValueError):
            mirror(Moving(), str(self.remote), self.dest)
        self.assertEqual((self.dest / "public_html/index").read_bytes(), b"live")

    def test_install(self):
        env = dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root),
                   LOCALAPPDATA=str(self.root), ZDOTDIR=str(self.root))
        env.pop("ZIPPY_ORIGIN", None)
        source = Path(__file__).resolve().parent
        subprocess.run([sys.executable, source / "install.py", "--no-path"], env=env, check=True)
        command = self.root / ("Zippy/bin/zippy.cmd" if os.name == "nt" else ".local/bin/zippy")
        def run(*args):
            return subprocess.check_output([command, *args], cwd=project, env=env, text=True)
        project = self.root / "work"
        project.mkdir()
        hint = subprocess.run([command], cwd=project, env=env, text=True, capture_output=True, check=True)
        version = run("--version").strip()
        self.assertRegex(version, r"^Zippy \d+\.\d+\.\d+$")
        self.assertEqual(hint.stdout.splitlines()[0], version)
        self.assertIn("zippy --help", hint.stdout)
        self.assertEqual(hint.stderr, "")
        help_text = run("--help")
        self.assertIn("pull", help_text)
        self.assertIn("backup", help_text)
        (self.root / ".zippy").mkdir()
        (self.root / ".zippy/config").write_text("[storage]\nroot = test\n[backup example.org]\n")
        self.assertEqual(run("list").split(), ["backup", "example.org"])
        self.assertFalse((project / ".zippy").exists())
        store = self.root / "nas"
        store.mkdir()
        run("config", store)
        run("init")
        project = project / "data"
        project.mkdir()
        (project / "test").write_bytes(b"asset")
        run("add", ".")
        run("push")
        self.assertEqual((store / "data/test").read_bytes(), b"asset")
        run("verify")
