"""One-way SFTP file backups, independent of project origins."""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import ExitStack
from threading import Event, Lock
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
                  regular, require, save_index, target, writer)


class Progress:
    """One throttled terminal line per phase. Leave redirected output clean."""
    def __init__(self):
        self.stream = sys.stderr if sys.stderr.isatty() else None
        self.color = (not os.getenv("NO_COLOR") and os.getenv("TERM") != "dumb"
                      and (os.name != "nt" or bool(os.getenv("WT_SESSION") or os.getenv("TERM"))))
        self.started = None
        self.samples = deque()
        self.use_mb = None
        self.last = 0
        self.width = 0

    def show(self, text, force=False, highlights=()):
        if not self.stream:
            return
        now = time.monotonic()
        if not force and now - self.last < 0.1:
            return
        self.last = now
        limit = max(1, shutil.get_terminal_size().columns - 1)
        line = text[:limit]
        # Clip and pad visible characters before adding terminal escapes.
        visible = len(line)
        line = line.ljust(min(limit, self.width))
        self.width = visible
        if self.color:
            for field, color in highlights:
                line = line.replace(field, f"\033[{color}m{field}\033[0m", 1)
        print("\r" + line, end="", file=self.stream, flush=True)

    @staticmethod
    def meter(done, total, finished):
        percent = 100 if finished else min(99, done * 100 // max(total, 1))
        filled = percent // 5
        bar = "#" * filled + "-" * (20 - filled)
        return f"[{bar}] {percent:3}%"

    def files(self, phase, done, total=None, *, finished=False, force=False):
        if not self.stream:
            return
        if total is None or done > total:
            self.show(f"{phase}  {done} files", force=force or finished)
            return
        count = f"{done}/{total}"
        self.show(f"{phase} {self.meter(done, total, finished)}  {count}",
                  force=force or finished, highlights=[(count, 92)])

    def transfer(self, done, total, item, count, name, finished=False):
        if not self.stream:
            return
        now = time.monotonic()
        if self.started is None:
            self.started = now
        elif not finished and now - self.last < 0.1:
            return

        # Keep one sample just before the window, including slow file opens.
        self.samples.append((now, done))
        while len(self.samples) > 1 and self.samples[1][0] <= now - 3:
            self.samples.popleft()
        start, baseline = (self.started, 0) if finished else self.samples[0]
        elapsed = now - start
        rate = "--"
        if elapsed > 0:
            speed = (done - baseline) / elapsed
            # Keep the previous unit inside the hysteresis band.
            if self.use_mb is None or speed < 900_000 or speed > 1_100_000:
                self.use_mb = speed >= 1_000_000
            rate = (f"{speed / 1000:.1f} KB/s" if not self.use_mb
                    else f"{speed / 1_000_000:.2f} MB/s")
        label = "  " + ascii(name) if name else ""
        amount = f"{done/1048576:.1f}/{total/1048576:.1f} MiB"
        highlights = [(amount, 92)]  # Bright green
        if elapsed > 0:
            highlights.append((rate, 93))  # Bright yellow
        self.show(f"Download {self.meter(done, total, finished)}  {amount}  {rate}  {item}/{count}{label}",
                  force=True, highlights=highlights)

    def end(self):
        if self.width:
            print(file=self.stream, flush=True)
            self.width = 0


def component(name):
    require("/" not in name, f"Expected a single path component: {name!r}")
    check_names([name], assets=False)


def inventory(channels, remote, progress, phase, expected=None):
    """List independent directories concurrently, with one request per channel."""
    files = {}
    folders = deque([""])
    free = list(channels)
    active = {}
    total = len(expected) if expected is not None else None
    progress.files(phase, 0, total, force=True)
    with ThreadPoolExecutor(max_workers=len(channels)) as pool:
        while folders or active:
            while free and folders:
                channel = free.pop()
                prefix = folders.popleft()
                folder = posixpath.join(remote, prefix.rstrip("/")) if prefix else remote
                future = pool.submit(channel.listdir_attr, folder)
                active[future] = channel, prefix
            completed, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in completed:
                channel, prefix = active.pop(future)
                free.append(channel)
                for entry in future.result():
                    component(entry.filename)
                    name = prefix + entry.filename
                    if stat.S_ISDIR(entry.st_mode):
                        folders.append(name + "/")
                    else:
                        require(stat.S_ISREG(entry.st_mode), f"Unsupported remote entry: {name}")
                        files[name] = [entry.st_size, entry.st_mtime]
                progress.files(phase, len(files), total)
    check_names(sorted(files), assets=False)
    if expected is not None:
        require(files == expected, "Remote changed during backup. Retry.")
    progress.files(phase, len(files), total, finished=True)
    progress.end()
    return files


def transfer_settings(site):
    workers = site.getint("workers", 1)
    prefetch = site.getint("prefetch", 0)
    require(1 <= workers <= 8, "workers must be between 1 and 8")
    require(0 <= prefetch <= 64, "prefetch must be between 0 and 64")
    return workers, prefetch


def download(channels, remote, files, pending, tmp, prefetch, progress):
    """Each worker owns one SFTP channel. Only the main thread publishes files."""
    total = sum(files[name][0] for name in pending)
    jobs = deque(sorted(pending, key=lambda n: files[n][0], reverse=True))
    lock = Lock()
    stop = Event()
    done = 0
    results = {}

    def worker(channel):
        nonlocal done
        while not stop.is_set():
            with lock:
                if not jobs:
                    return
                name = jobs.popleft()
                progress.transfer(done, total, len(results), len(pending), name)
            size = files[name][0]
            staged = tmp / name
            staged.parent.mkdir(parents=True, exist_ok=True)
            h = hashlib.sha256()
            with channel.open(posixpath.join(remote, name), "rb") as src, staged.open("wb") as out:
                if prefetch and size > 32768:
                    src.prefetch(file_size=size, max_concurrent_requests=prefetch)
                for block in iter(lambda: src.read(32768), b""):
                    if stop.is_set():
                        return
                    h.update(block)
                    out.write(block)
                    with lock:
                        done += len(block)
                        progress.transfer(done, total, len(results), len(pending), name)
            value = h.hexdigest()
            require(staged.stat().st_size == size and digest(staged) == value,
                    f"Incomplete transfer: {name}")
            with lock:
                results[name] = value

    if len(channels) == 1:
        worker(channels[0])
    else:
        with ThreadPoolExecutor(max_workers=len(channels)) as pool:
            try:
                for future in as_completed([pool.submit(worker, ch) for ch in channels]):
                    future.result()
            finally:
                stop.set()
    progress.transfer(done, total, len(results), len(pending), "", finished=True)
    progress.end()
    return results


def mirror(sftp, remote, destination, verify=False, dry=False, *,
           workers=1, prefetch=0, open_channel=None):
    progress = Progress()
    try:
        with ExitStack() as stack:
            channels = [sftp]
            for _ in range(1, workers):
                channel = open_channel()
                if channel is None:
                    break
                channels.append(stack.enter_context(channel))
            _mirror(channels, remote, destination, verify, dry, progress, prefetch)
    finally:
        progress.end()


def _mirror(channels, remote, destination, verify, dry, progress, prefetch):
    meta = target(destination, ".zippy")
    tree = target(destination, "public_html")
    index = target(meta, "backup.json")
    require(index.exists() or not any(p != meta for p in destination.iterdir()),
            "Refusing to adopt a nonempty backup destination")
    require(not (meta / "index.json").exists(), "Destination is a project origin")
    previous = load(index) if index.exists() else {}
    files = inventory(channels, remote, progress, "Scanning")
    check_names(sorted(set(files) | set(previous)), assets=False)
    changes = {}
    catalog = {}
    pending = []
    checked_dirs = set()
    if files:
        progress.files("Checking local files", 0, len(files), force=True)
    for i, (name, stamp) in enumerate(files.items(), 1):
        # Validate each parent once for this read-only pass. Recheck full
        # paths with target() before comparing, archiving or installing.
        parent = posixpath.dirname(name)
        if parent and parent not in checked_dirs:
            target(tree, parent)
            checked_dirs.add(parent)
        info = regular(tree / name)
        old = previous.get(name)
        if (not verify and old and stamp == old["stamp"] and info is not None
                and stat.S_ISREG(info.st_mode) and info.st_size == stamp[0]):
            catalog[name] = old
        else:
            pending.append(name)
        progress.files("Checking local files", i, len(files), finished=i == len(files))
    progress.end()
    if not verify and index.exists() and not pending and previous == catalog:
        # No writes to protect, so avoid a second full walk and NAS staging.
        print(f"{len(files)} remote files, 0 changes")
        return
    with tempfile.TemporaryDirectory(dir=meta) as tmp:
        if pending:
            transfers = channels[:len(pending)]
            if progress.stream:
                print(f"Downloading with {len(transfers)} channel(s), prefetch {prefetch}",
                      file=progress.stream)
            results = download(transfers, remote, files, pending, Path(tmp), prefetch, progress)
            progress.files("Comparing local files", 0, len(pending), force=True)
            for i, name in enumerate(pending, 1):
                value = results[name]
                catalog[name] = dict(stamp=files[name], sha256=value)
                if checksum(target(tree, name)) != value:
                    changes[name] = Path(tmp) / name
                progress.files("Comparing local files", i, len(pending), finished=i == len(pending))
            progress.end()
        for name in previous.keys() - files.keys():
            changes[name] = None
        inventory(channels, remote, progress, "Rechecking", expected=files)
        print(f"{len(files)} remote files, {len(changes)} changes")
        for name, staged in changes.items():
            print("replace" if staged else "retire", name)
        if dry or (not changes and index.exists() and previous == catalog):
            return
        # Only existing files that will actually be displaced need history.
        displaced = [name for name in changes if target(tree, name).is_file()]
        if displaced:
            history_files = previous.copy()
            for i, name in enumerate(displaced, 1):
                progress.show(f"Saving history  {i}/{len(displaced)}", force=i in (1, len(displaced)))
                dest = target(tree, name)
                value = digest(dest)
                remember(meta, dest, value)
                if name not in previous or previous[name]["sha256"] != value:
                    info = dest.stat()
                    history_files[name] = dict(sha256=value, stamp=[info.st_size, int(info.st_mtime)])
            progress.end()
            history = target(meta, "history")
            history.mkdir(exist_ok=True)
            save_index(history, history_files, f"{time.time_ns()}.json")
        removals = sum(staged is None for staged in changes.values())
        phase = "Installing files"
        if removals:
            phase = "Removing files" if removals == len(changes) else "Updating files"
        for i, (name, staged) in enumerate(changes.items(), 1):
            progress.show(f"{phase}  {i}/{len(changes)}", force=i in (1, len(changes)))
            dest = target(tree, name)
            if staged:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged, dest)
            else:
                dest.unlink(missing_ok=True)
        if not index.exists() or previous != catalog:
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
    workers, prefetch = transfer_settings(site)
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
            def open_channel():
                try:
                    channel = client.open_sftp()
                except paramiko.ChannelException as exc:
                    print(f"Server declined additional SFTP channel: {exc}", file=sys.stderr)
                    return None
                channel.get_channel().settimeout(60)
                return channel

            if prefetch:
                import inspect
                require("max_concurrent_requests" in inspect.signature(paramiko.SFTPFile.prefetch).parameters,
                        "Prefetch needs Paramiko 3.3 or later. Run install.py --sftp")
            with client.open_sftp() as sftp:
                sftp.get_channel().settimeout(60)
                destination.mkdir(exist_ok=True)
                meta = target(destination, ".zippy")
                meta.mkdir(exist_ok=True)
                with writer(meta):
                    mirror(sftp, site["remote"], destination, args.verify, args.dry_run,
                           workers=workers, prefetch=prefetch, open_channel=open_channel)
    except paramiko.SSHException as exc:
        raise ValueError(f"SFTP connection failed: {exc}") from exc
