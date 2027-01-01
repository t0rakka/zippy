"""Integration checks with disposable client and share directories."""
import hashlib
import io
import re
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import data


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.client = base / "working tree"
        self.store = base / "mounted share"
        self.store.mkdir()
        self.archive = base / "delivery.hbs"
        self.tool = Path(__file__).with_name("data.py").resolve()
        self.name = "games/sample/data/room A/sprite.dat"
        self.file = self.client / self.name
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"first")
        self.remote = self.store / self.name
        self.cli("config", self.store)
        self.cli("init")
        self.cli("pull")
        self.cli("add", "games/sample/data/")
        self.cli("push")

    def cli(self, *args, fail=False):
        env = os.environ.copy()
        env.pop("RETROGAMES_DATA", None)
        env.pop("ZIPPY_ORIGIN", None)
        result = subprocess.run([sys.executable, self.tool, *args], env=env,
                                capture_output=True, text=True, cwd=self.client, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode == 0, not fail, result.stdout + result.stderr)
        return result.stdout.splitlines()

    def test_registration_and_untrack(self):
        folder = self.client / "art/textures"
        folder.mkdir(parents=True)
        asset = folder / "sky"
        asset.write_bytes(b"blue")
        self.cli("add", asset, fail=True)
        self.cli("add", folder)
        self.cli("unstage", folder)
        self.assertEqual(self.cli("status"), ["1 tracked, 0 staged, 0 unstaged"])
        self.cli("add", folder)
        self.cli("push", "--game", "sample")
        self.assertFalse((self.store / "art/textures").exists())
        self.cli("push")
        original = self.client
        self.client = original.parent / "fresh"
        self.client.mkdir()
        self.cli("config", self.store)
        self.cli("pull")
        self.assertEqual((self.client / "art/textures/sky").read_bytes(), b"blue")
        self.cli("verify")
        self.client = original
        asset.write_bytes(b"green")
        self.cli("rm", folder, fail=True)
        self.cli("untrack", folder)
        self.assertIn("untrack", " ".join(self.cli("status")))
        self.assertIn("untrack art/textures/sky", self.cli("push", "--dry-run"))
        self.assertTrue((self.store / "art/textures/sky").exists())
        self.cli("unstage", asset, fail=True)
        self.cli("unstage", folder)
        self.cli("untrack", folder)
        self.cli("push")
        self.assertEqual(asset.read_bytes(), b"green")
        self.assertFalse((self.store / "art/textures/sky").exists())
        self.assertEqual(self.cli("status"), ["1 tracked, 0 staged, 0 unstaged"])
        self.cli("pull", "--previous", asset, fail=True)
        self.cli("pull", "--previous", "--force", asset)
        self.assertEqual(asset.read_bytes(), b"blue")

    def test_untrack_cancel_and_removed_flag(self):
        self.cli("rm", "--cached", self.name, fail=True)
        self.cli("untrack", self.name)
        self.cli("unstage", self.name)
        self.cli("push")
        self.cli("verify")
        self.assertEqual(self.file.read_bytes(), b"first")
        self.assertEqual(self.remote.read_bytes(), b"first")

    def test_last_file_and_empty_registration(self):
        folder = self.client / "music"
        folder.mkdir()
        self.cli("add", folder)
        self.cli("push")
        folder.rmdir()
        self.cli("pull")
        self.assertTrue(folder.is_dir())
        self.cli("untrack", self.name)
        self.cli("push")
        self.assertTrue(self.file.exists())
        self.assertIn("untracked", " ".join(self.cli("status")))
        self.cli("add", self.file)
        self.cli("push")
        self.cli("rm", self.file)
        self.cli("push")
        self.file.write_bytes(b"new")
        self.assertIn("untracked", " ".join(self.cli("status")))
        self.cli("rm", "games/sample/data")
        self.cli("push")
        self.assertTrue(self.file.exists())
        self.assertEqual(self.cli("status"), ["0 tracked, 0 staged, 0 unstaged"])

    def test_concurrent_folder_deletion(self):
        first = self.client
        self.cli("rm", "games/sample/data")
        self.client = first.parent / "second"
        self.client.mkdir()
        self.cli("config", self.store)
        self.cli("pull")
        new = self.client / "games/sample/data/new"
        new.write_bytes(b"new")
        self.cli("add", new)
        self.cli("push")
        self.client = first
        self.cli("push", fail=True)
        self.assertTrue(self.remote.exists())
        self.cli("unstage", "games/sample/data")
        self.cli("pull")
        self.cli("rm", "games/sample/data")
        self.cli("push")
        self.client = new.parents[3]
        new.write_bytes(b"modified")
        self.cli("add", new)
        self.cli("push", fail=True)

    def test_upgrade_v1(self):
        origin = self.store / ".zippy/index.json"
        client = self.client / ".zippy/index.json"
        old = json.loads(origin.read_bytes())
        old.pop("roots")
        old["format"] = 1
        origin.write_text(json.dumps(old))
        state = json.loads(client.read_bytes())
        for key in ("roots", "staged_roots", "cached"):
            state.pop(key)
        client.write_text(json.dumps(state))
        self.cli("init")
        self.cli("pull")
        self.cli("verify")
        self.assertEqual(json.loads(origin.read_bytes()), dict(old, format=2, roots=["games/sample/data"]))
        self.assertEqual(json.loads(client.read_bytes())["roots"], ["games/sample/data"])

    def test_reserved_and_overlapping_folders(self):
        for name in (".git", ".zippy", "games/sample", "games/sample/DATA", "foo/.git"):
            (self.client / name).mkdir(parents=True, exist_ok=True)
            self.cli("add", name, fail=True)
        self.cli("add", ".", fail=True)

    def test_status_groups_and_alignment(self):
        self.assertEqual(self.cli("status"), ["1 tracked, 0 staged, 0 unstaged"])
        folder = self.file.parent
        for name in ("update", "missing"):
            (folder / name).write_bytes(b"first")
        self.cli("add", folder)
        self.cli("push")
        (folder / "missing").unlink()
        (folder / "update").write_bytes(b"edited")
        (folder / "add").write_bytes(b"new")
        self.cli("add", folder / "update", folder / "add")
        self.cli("rm", self.file)
        self.file.unlink()
        (folder / "add").write_bytes(b"edited after staging")
        (folder / "another").write_bytes(b"untracked")
        self.assertEqual(self.cli("status", "--game", "sample"), [
            "Staged",
            "  remove     games/sample/data/room A/sprite.dat",
            "  update     games/sample/data/room A/update",
            "  add        games/sample/data/room A/add",
            "",
            "Unstaged",
            "  missing    games/sample/data/room A/missing",
            "  modified   games/sample/data/room A/add",
            "  untracked  games/sample/data/room A/another",
            "",
            "3 tracked, 3 staged, 3 unstaged",
        ])

    def test_status_colors(self):
        state = {**data.empty_state(), "files": {"a": "old", "b": "old", "d": "old"},
                 "staged": {"a": None, "b": "new", "c": "new"}}
        local = {"b": "new", "c": "edited", "e": "new"}

        def render(tty=True, no_color=""):
            output = io.StringIO()
            output.isatty = lambda: tty
            with patch("sys.stdout", output), patch("data.scan", return_value=local), \
                    patch.dict(os.environ, TERM="xterm", NO_COLOR=no_color):
                data.status(state, None)
            return output.getvalue()

        colored = render()
        for code, labels in [(92, ("add", "untracked")), (91, ("remove", "missing")),
                             (94, ("update", "modified"))]:
            for label in labels:
                self.assertIn(f"\033[{code}m{label}\033[0m", colored)
        plain = re.sub(r"\033\[\d+m", "", colored)
        self.assertEqual(render(tty=False), plain)
        self.assertEqual(render(no_color="1"), plain)

    def test_verify_labels(self):
        self.assertEqual(self.cli("verify"), ["Origin: 1 file verified", "Local: 1 file verified"])
        self.file.write_bytes(b"edited")
        self.assertEqual(self.cli("verify", fail=True), ["Origin: 1 file verified", f"Local: different {self.name}"])
        self.remote.unlink()
        self.assertEqual(self.cli("verify", fail=True), [f"Origin: missing {self.name}"])

    def test_round_trip(self):
        self.file.write_bytes(b"second")
        self.cli("verify", fail=True)
        self.cli("add", self.name)
        self.cli("push", "--dry-run")
        self.assertEqual(self.remote.read_bytes(), b"first")
        self.cli("push", "--game", "sample")
        self.cli("push")
        self.cli("pull", "--previous")
        self.assertEqual(self.file.read_bytes(), b"first")
        self.cli("pull", "--force")
        self.assertEqual(self.file.read_bytes(), b"second")
        self.file.unlink()
        self.cli("pull")
        self.cli("verify")
        extra = self.file.with_name("local")
        extra.write_bytes(b"keep")
        self.cli("pull")
        self.assertEqual(extra.read_bytes(), b"keep")

    @unittest.skipUnless(shutil.which("mango-compress") and shutil.which("mango-decompress"), "Mango tools required")
    def test_archive_without_share(self):
        self.cli("archive", self.archive)
        self.cli("archive", self.archive, fail=True)
        self.store.rename(self.store.with_name("offline"))
        self.file.unlink()
        self.cli("restore", self.archive)
        self.assertEqual(self.file.read_bytes(), b"first")

    def test_corruption(self):
        self.remote.write_bytes(b"damaged")
        self.cli("pull", fail=True)
        self.cli("archive", self.archive, fail=True)
        self.assertEqual(self.file.read_bytes(), b"first")

    def test_hbs_only(self):
        for suffix in (".zip", ".other"):
            path = self.archive.with_suffix(suffix)
            self.cli("archive", path, fail=True)
            self.cli("export", self.name, path, fail=True)
            self.assertFalse(path.exists())
            path.write_bytes(b"not an HBS package")
            self.cli("restore", path, fail=True)
            self.cli("import", path, fail=True)
            self.assertEqual(self.file.read_bytes(), b"first")

    def test_interrupted_push(self):
        pending = self.store / ".zippy/pending.json"
        obj = self.store / ".zippy/objects" / hashlib.sha256(b"first").hexdigest()
        obj.parent.mkdir()
        obj.write_bytes(b"first")
        pending.write_text(json.dumps({self.name: hashlib.sha256(b"second").hexdigest()}))
        self.remote.write_bytes(b"unexpected")
        self.cli("recover", fail=True)
        self.remote.write_bytes(b"second")
        self.cli("pull", fail=True)
        self.cli("recover")
        self.cli("pull", "--force")
        self.assertEqual(self.file.read_bytes(), b"second")

    def test_busy_and_aliases(self):
        lock = self.store / ".zippy/lock"
        lock.mkdir()
        self.cli("push", fail=True)
        self.cli("pull", fail=True)
        lock.rmdir()
        self.cli("--store", self.client, "push", fail=True)
        self.cli("--store", self.client / "missing", "push", fail=True)
        self.assertFalse((self.client / "missing").exists())


    def test_only_staged(self):
        new = self.file.parent / "other"
        new.write_bytes(b"ignored")
        self.file.unlink()
        self.cli("push")
        self.assertEqual(self.remote.read_bytes(), b"first")
        self.assertFalse((self.remote.parent / "other").exists())
        self.cli("add", new)
        new.write_bytes(b"changed")
        self.cli("push", fail=True)
        self.cli("unstage", new)
        self.cli("push")
        self.assertFalse((self.remote.parent / "other").exists())
        self.cli("add", "tools/data.py", fail=True)
        self.cli("rm", "../outside", fail=True)

    def test_delete_and_recover(self):
        self.cli("rm", self.name)
        self.cli("push", "--dry-run")
        self.assertTrue(self.remote.exists() and self.file.exists())
        self.cli("unstage", self.name)
        self.cli("push")
        self.assertTrue(self.remote.exists())
        self.cli("rm", self.name)
        self.cli("push")
        self.assertFalse(self.remote.exists() or self.file.exists())
        self.assertTrue(list((self.client / ".zippy/trash").rglob("sprite.dat")))
        self.cli("optimize", "--yes")
        self.cli("pull", "--previous", self.name)
        self.assertEqual(self.file.read_bytes(), b"first")
        self.cli("add", self.name)
        self.cli("push")
        self.assertEqual(self.remote.read_bytes(), b"first")

    def test_conflicting_clients(self):
        original = self.client
        self.client = other = original.parent / "second"
        (other / "games/sample").mkdir(parents=True)
        self.cli("config", self.store)
        self.cli("push")
        self.cli("pull")
        (other / self.name).write_bytes(b"second")
        self.cli("add", self.name)
        self.cli("push")
        self.client = original
        self.cli("rm", self.name)
        self.cli("push", fail=True)
        self.file.write_bytes(b"stale")
        self.cli("add", self.name)
        self.cli("push", fail=True)
        self.assertEqual(self.remote.read_bytes(), b"second")
        self.cli("unstage", self.name)
        self.cli("pull", fail=True)
        self.cli("pull", "--force")
        self.cli("verify")

    def test_history_and_pruning(self):
        other = self.file.with_name("same")
        other.write_bytes(b"first")
        self.cli("add", other)
        self.cli("push")
        for version in (b"second", b"third"):
            self.file.write_bytes(version)
            other.write_bytes(b"second")
            self.cli("add", "games/sample/data")
            self.cli("push")
        objects = self.store / ".zippy/objects"
        self.assertEqual(len(list(objects.iterdir())), 2)
        self.cli("pull", "--back", "2", self.name)
        self.assertEqual(self.file.read_bytes(), b"first")
        self.cli("pull", "--force")
        self.cli("optimize", "--yes")
        self.cli("pull", "--back", "2", self.name, fail=True)
        self.cli("pull", "--previous", self.name)
        self.assertEqual(self.file.read_bytes(), b"second")
        self.cli("pull", "--force")
        self.cli("pull", "--previous", other)
        self.assertEqual(other.read_bytes(), b"first")
        self.cli("pull", "--force")
        self.cli("optimize-harder", "--dry-run")
        self.cli("optimize-harder", fail=True)
        self.assertEqual(len(list(objects.iterdir())), 2)
        self.cli("optimize-harder", "--yes")
        self.assertFalse(list(objects.iterdir()))
        self.cli("pull", "--previous", fail=True)
        self.cli("verify")

    def test_migration(self):
        legacy = self.store.parent / "old"
        path = legacy / self.name
        path.parent.mkdir(parents=True)
        path.write_bytes(b"first")
        old_index = legacy / "SHA256.json"
        old_index.write_text(json.dumps({self.name: hashlib.sha256(b"first").hexdigest()}))
        self.cli("config", legacy)
        self.cli("init")
        self.cli("pull", fail=True)
        self.cli("pull", "--force")
        self.cli("verify")
        self.assertEqual(path.read_bytes(), b"first")
        self.assertTrue((legacy / ".zippy/legacy-SHA256.json").exists())


    @unittest.skipUnless(shutil.which("mango-compress") and shutil.which("mango-decompress"), "Mango tools required")
    def test_hbs_contribution(self):
        package = self.archive
        new = self.file.with_name("second.dat")
        new.write_bytes(b"added")
        ignored = self.file.with_name("ignored.txt")
        ignored.write_bytes(b"local only")
        self.file.write_bytes(b"replacement")
        self.store.rename(self.store.with_name("offline"))
        self.cli("export", "games/sample/data/room A/*.dat", package)
        self.cli("export", self.name, package, fail=True)
        self.file.write_bytes(b"first")
        new.unlink()
        self.cli("import", package, "--dry-run")
        self.assertFalse(new.exists())
        self.assertEqual(self.file.read_bytes(), b"first")
        self.cli("import", package)
        self.assertEqual(new.read_bytes(), b"added")
        self.assertEqual(self.file.read_bytes(), b"replacement")
        self.assertEqual(ignored.read_bytes(), b"local only")
        self.assertFalse(list(self.client.rglob("index.zippy")))
        index = json.loads((self.client / ".zippy/index.json").read_bytes())
        self.assertEqual(set(index["staged"]), {self.name, new.relative_to(self.client).as_posix()})
        self.store.with_name("offline").rename(self.store)
        self.assertEqual(self.remote.read_bytes(), b"first")
        self.cli("push")
        self.assertEqual(self.remote.read_bytes(), b"replacement")
        self.assertFalse((self.remote.parent / ignored.name).exists())

    @unittest.skipUnless(shutil.which("mango-compress") and shutil.which("mango-decompress"), "Mango tools required")
    def test_hbs_local_conflict_and_archive(self):
        package = self.archive
        self.cli("archive", package)
        self.file.write_bytes(b"unsaved")
        self.cli("import", package, fail=True)
        self.cli("add", self.name)
        self.cli("import", "--force", package, fail=True)
        self.assertEqual(self.file.read_bytes(), b"unsaved")
        self.cli("unstage", self.name)
        self.cli("restore", package)
        self.assertEqual(self.file.read_bytes(), b"first")
        self.assertFalse(json.loads((self.client / ".zippy/index.json").read_bytes())["staged"])

    @unittest.skipUnless(shutil.which("mango-compress") and shutil.which("mango-decompress"), "Mango tools required")
    def test_bad_hbs_manifest(self):
        tree = self.client.parent / "payload"
        src = tree / self.name
        src.parent.mkdir(parents=True)
        src.write_bytes(b"other")
        package = self.archive
        for path, size, value in [(self.name, 5, b"wrong"), (self.name, 99, b"other"),
                                  ("games/sample/data/../bad", 5, b"other"),
                                  ("games/sample/data/C:bad", 5, b"other"),
                                  ("games/sample/data/CON", 5, b"other")]:
            manifest = {"format": 1, "files": {path: {"size": size, "sha256": hashlib.sha256(value).hexdigest()}}}
            (tree/"index.zippy").write_text(json.dumps(manifest))
            subprocess.run(["mango-compress", "--output", package, tree], check=True, capture_output=True)
            self.cli("import", package, fail=True)
            self.assertEqual(self.file.read_bytes(), b"first")
            self.assertFalse(json.loads((self.client / ".zippy/index.json").read_bytes())["staged"])


if __name__ == "__main__":
    unittest.main()
