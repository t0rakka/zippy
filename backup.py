"""One-way SFTP file backups, independent of project origins."""
import configparser
import hashlib
import os
from pathlib import Path
import posixpath
import stat
import tempfile
import time

from data import (BLOCK, check_names, checksum, digest, load, remember,
                  require, save_index, target, writer)


def component(name):
    require("/" not in name, f"Expected a single path component: {name!r}")
    check_names([name], assets=False)


def inventory(sftp, remote):
    files = {}

    def walk(folder, prefix):
        for entry in sftp.listdir_attr(folder):
            component(entry.filename)
            name = prefix + entry.filename
            if stat.S_ISDIR(entry.st_mode):
                walk(posixpath.join(remote, name), name + "/")
            else:
                require(stat.S_ISREG(entry.st_mode), f"Unsupported remote entry: {name}")
                files[name] = [entry.st_size, entry.st_mtime]
    walk(remote, "")
    check_names(sorted(files), assets=False)
    return files


def mirror(sftp, remote, destination, verify=False, dry=False):
    meta = target(destination, ".zippy")
    tree = target(destination, "public_html")
    index = target(meta, "backup.json")
    require(index.exists() or not any(p != meta for p in destination.iterdir()),
            "Refusing to adopt a nonempty backup destination")
    require(not (meta / "index.json").exists(), "Destination is a project origin")
    previous = load(index) if index.exists() else {}
    files = inventory(sftp, remote)
    check_names(sorted(set(files) | set(previous)), assets=False)
    changes = {}
    catalog = {}
    with tempfile.TemporaryDirectory(dir=meta) as tmp:
        for name, stamp in files.items():
            dest = target(tree, name)
            old = previous.get(name)
            if (not verify and old and stamp == old["stamp"] and dest.is_file()
                    and dest.stat().st_size == stamp[0]):
                catalog[name] = old
                continue
            staged = Path(tmp) / name
            staged.parent.mkdir(parents=True, exist_ok=True)
            h = hashlib.sha256()
            with sftp.open(posixpath.join(remote, name), "rb") as src, staged.open("wb") as out:
                for block in iter(lambda: src.read(BLOCK), b""):
                    h.update(block)
                    out.write(block)
            value = h.hexdigest()
            require(staged.stat().st_size == stamp[0] and digest(staged) == value,
                    f"Incomplete transfer: {name}")
            catalog[name] = dict(stamp=stamp, sha256=value)
            if checksum(dest) != value:
                changes[name] = staged
            else:
                staged.unlink()
        for name in previous.keys() - files.keys():
            changes[name] = None
        require(inventory(sftp, remote) == files, "Remote changed during backup. Retry.")
        print(f"{len(files)} remote files, {len(changes)} changes")
        for name, staged in changes.items():
            print("replace" if staged else "retire", name)
        if dry or (not changes and index.exists() and previous == catalog):
            return
        # Preserve every displaced file before publishing any replacements.
        for name in changes:
            dest = target(tree, name)
            if dest.exists():
                remember(meta, dest, digest(dest))
        if previous:
            history = target(meta, "history")
            history.mkdir(exist_ok=True)
            save_index(history, previous, f"{time.time_ns()}.json")
        for name, staged in changes.items():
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
