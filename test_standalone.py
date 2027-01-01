import io
import itertools
from unittest.mock import patch
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from backup import mirror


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
