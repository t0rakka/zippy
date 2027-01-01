"""One-way SFTP file backups, independent of project origins."""
import configparser
import hashlib
import os
from pathlib import Path
import posixpath
import shutil
import stat
import sys
import tempfile
import time

from data import (check_names, checksum, digest, load, remember,
                  require, save_index, target, writer)


class Progress:
    """One throttled terminal line per phase. Leave redirected output clean."""
    def __init__(self):
        self.stream = sys.stderr if sys.stderr.isatty() else None
        self.last = 0
        self.width = 0

    def show(self, text, force=False):
        if not self.stream:
            return
        now = time.monotonic()
        if not force and now - self.last < 0.1:
            return
        self.last = now
        limit = max(1, shutil.get_terminal_size().columns - 1)
        line = text[:limit]
        print("\r" + line.ljust(min(limit, self.width)), end="", file=self.stream, flush=True)
        self.width = len(line)

    def transfer(self, done, total, item, count, name, finished=False):
        if not self.stream:
            return
        percent = 100 if finished else min(99, done * 100 // max(total, 1))
        filled = percent // 5
        bar = "#" * filled + "-" * (20 - filled)
        label = "  " + ascii(name) if name else ""
        self.show(f"Download [{bar}] {percent:3}%  {item}/{count}  "
                  f"{done/1048576:.1f}/{total/1048576:.1f} MiB{label}",
                  force=finished or (item == 1 and done == 0))

    def end(self):
        if self.width:
            print(file=self.stream, flush=True)
            self.width = 0


def component(name):
    require("/" not in name, f"Expected a single path component: {name!r}")
    check_names([name], assets=False)


def inventory(sftp, remote, progress, phase):
    files = {}

    def walk(folder, prefix):
        progress.show(f"{phase}  {len(files)} files", force=not prefix)
        for entry in sftp.listdir_attr(folder):
            component(entry.filename)
            name = prefix + entry.filename
            if stat.S_ISDIR(entry.st_mode):
                walk(posixpath.join(remote, name), name + "/")
            else:
                require(stat.S_ISREG(entry.st_mode), f"Unsupported remote entry: {name}")
                files[name] = [entry.st_size, entry.st_mtime]
    walk(remote, "")
    progress.show(f"{phase}  {len(files)} files", force=True)
    progress.end()
    check_names(sorted(files), assets=False)
    return files


def mirror(sftp, remote, destination, verify=False, dry=False):
    progress = Progress()
    try:
        _mirror(sftp, remote, destination, verify, dry, progress)
    finally:
        progress.end()


def _mirror(sftp, remote, destination, verify, dry, progress):
    meta = target(destination, ".zippy")
    tree = target(destination, "public_html")
    index = target(meta, "backup.json")
    require(index.exists() or not any(p != meta for p in destination.iterdir()),
            "Refusing to adopt a nonempty backup destination")
    require(not (meta / "index.json").exists(), "Destination is a project origin")
    previous = load(index) if index.exists() else {}
    files = inventory(sftp, remote, progress, "Scanning")
    check_names(sorted(set(files) | set(previous)), assets=False)
    changes = {}
    catalog = {}
    pending = []
    for i, (name, stamp) in enumerate(files.items(), 1):
        progress.show(f"Checking local files  {i}/{len(files)}", force=i in (1, len(files)))
        dest = target(tree, name)
        old = previous.get(name)
        if (not verify and old and stamp == old["stamp"] and dest.is_file()
                and dest.stat().st_size == stamp[0]):
            catalog[name] = old
        else:
            pending.append(name)
    progress.end()
    total = sum(files[name][0] for name in pending)
    done = 0
    with tempfile.TemporaryDirectory(dir=meta) as tmp:
        for item, name in enumerate(pending, 1):
            stamp = files[name]
            dest = target(tree, name)
            progress.transfer(done, total, item, len(pending), name)
            staged = Path(tmp) / name
            staged.parent.mkdir(parents=True, exist_ok=True)
            h = hashlib.sha256()
            with sftp.open(posixpath.join(remote, name), "rb") as src, staged.open("wb") as out:
                for block in iter(lambda: src.read(32768), b""):
                    h.update(block)
                    out.write(block)
                    done += len(block)
                    progress.transfer(done, total, item, len(pending), name)
            value = h.hexdigest()
            require(staged.stat().st_size == stamp[0] and digest(staged) == value,
                    f"Incomplete transfer: {name}")
            catalog[name] = dict(stamp=stamp, sha256=value)
            if checksum(dest) != value:
                changes[name] = staged
            else:
                staged.unlink()
        if pending:
            progress.transfer(done, total, len(pending), len(pending), "", finished=True)
            progress.end()
        for name in previous.keys() - files.keys():
            changes[name] = None
        require(inventory(sftp, remote, progress, "Rechecking") == files, "Remote changed during backup. Retry.")
        print(f"{len(files)} remote files, {len(changes)} changes")
        for name, staged in changes.items():
            print("replace" if staged else "retire", name)
        if dry or (not changes and index.exists() and previous == catalog):
            return
        # Preserve every displaced file before publishing any replacements.
        for i, name in enumerate(changes, 1):
            progress.show(f"Saving history  {i}/{len(changes)}", force=i in (1, len(changes)))
            dest = target(tree, name)
            if dest.exists():
                remember(meta, dest, digest(dest))
        progress.end()
        if previous:
            history = target(meta, "history")
            history.mkdir(exist_ok=True)
            save_index(history, previous, f"{time.time_ns()}.json")
        for i, (name, staged) in enumerate(changes.items(), 1):
            progress.show(f"Installing files  {i}/{len(changes)}", force=i in (1, len(changes)))
            dest = target(tree, name)
            if staged:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged, dest)
            else:
                dest.unlink(missing_ok=True)
        save_index(meta, catalog, "backup.json")


def dispatch(args):
    config = configparser.ConfigParser(interpolation=None)
    path = Path.home() / ".zippy/config"
    if path.exists():
        with path.open(encoding="utf-8") as f:
            config.read_file(f)
    names = sorted(s[7:] for s in config if s.startswith("backup "))
    if args.action == "list":
        for name in names:
            print("backup  ", name)
        return
    component(args.name)
    require(args.name in names, f"No backup {args.name!r} in {path}")
    site = config["backup " + args.name]
    root = Path(config["storage"]["root"]).expanduser()
    require(root.is_absolute() and root.is_dir(), "Check storage root and NAS mount")
    require(args.name.casefold() != ".zippy", "Reserved backup name")
    destination = target(root, args.name)
    require(not (destination / ".zippy/index.json").exists(), "Destination is a project origin")
    try:
        import paramiko
    except ImportError:
        raise ValueError("SFTP needs Paramiko. Run install.py --sftp") from None
    try:
        if sys.stderr.isatty():
            print(f"Connecting to {args.name}...", file=sys.stderr)
        with paramiko.SSHClient() as client:
            client.load_system_host_keys()
            client.connect(site["host"], port=site.getint("port", 22), username=site["user"],
                           key_filename=site.get("key"), timeout=20)
            with client.open_sftp() as sftp:
                destination.mkdir(exist_ok=True)
                meta = target(destination, ".zippy")
                meta.mkdir(exist_ok=True)
                with writer(meta):
                    mirror(sftp, site["remote"], destination, args.verify, args.dry_run)
    except paramiko.SSHException as exc:
        raise ValueError(f"SFTP connection failed: {exc}") from exc
