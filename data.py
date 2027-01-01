"""Stage and synchronize assets with a mounted directory or portable HBS packages."""
import argparse
import contextlib
import configparser
import fnmatch
import uuid
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata

VERSION = "0.2.1"


def checkout():
    here = Path.cwd()
    boundary = Path(tempfile.gettempdir()).resolve()
    for folder in (here, *here.parents):
        if folder == Path.home() or folder == boundary:
            break
        if (folder / ".zippy").is_dir() or (folder / ".git").exists():
            return folder
    return here


ROOT = checkout()
# Retain the original grouped layout for existing game collections.
GROUPED = (ROOT / "games").is_dir()


def managed(parts):
    if GROUPED:
        return len(parts) >= 3 and parts[0] == "games" and parts[2] == "data"
    return bool(parts) and parts[0] == "data"



INDEX = "SHA256.json"
MANIFEST = "index.zippy"
META = ROOT / ".zippy"
CONFIG = META / "config"
CATALOG = "index.json"
PENDING = "pending.json"
BLOCK = 1024 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(BLOCK), b""):
            h.update(block)
    return h.hexdigest()


def check_names(names, *, assets=True):
    # Reject ambiguous paths before writing anything, even on a case-sensitive host.
    seen = {}
    files = set()
    for name in names:
        parts = name.split("/")
        if assets:
            require(managed(parts[:-1]), f"Outside project data: {name!r}")
        for i, part in enumerate(parts):
            require(part and not part.endswith((".", " ")) and
                    not re.search(r'[<>:"\\|?*\x00-\x1f]', part) and
                    not re.match(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", part),
                    f"Non-portable path: {name!r}")
            prefix = "/".join(parts[:i+1])
            key = unicodedata.normalize("NFC", prefix).casefold()
            require(seen.setdefault(key, prefix) == prefix and prefix not in files,
                    f"Duplicate or conflicting path: {prefix}")
        files.add(name)
    for name in files:
        require(not any(p.as_posix() in files for p in Path(name).parents),
                f"File used as directory: {name}")


def regular(path):
    # Avoid traversing symlinks, Windows junctions and other reparse points.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    require((stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)) and
            not getattr(info, "st_file_attributes", 0) & 0x400, f"Unsafe path: {path}")
    return info


def target(root, name):
    path = root
    for part in name.split("/"):
        path = path / part
        regular(path)
    return path


def paths_in(root, game=None):
    def walk(folder):
        for p in sorted(folder.iterdir()):
            regular(p)
            if p.name in (".DS_Store", "Thumbs.db", "desktop.ini") or p.name.startswith("._"):
                continue
            if p.name.startswith(".data-") and p.name.endswith(".tmp"):
                continue
            if p.is_dir():
                yield from walk(p)
            else:
                yield p.relative_to(root).as_posix()

    paths = []
    if not GROUPED:
        data = target(root, "data")
        if data.is_dir():
            paths.extend(walk(data))
        check_names(paths)
        return paths
    games = target(root, "games")
    if games.exists():
        for folder in sorted(games.iterdir()):
            if game and game != folder.name:
                continue
            regular(folder)
            if not folder.is_dir():
                continue
            data = folder / "data"
            regular(data)
            if data.is_dir():
                paths.extend(walk(data))
    check_names(paths)
    return paths


def scan(root, game=None):
    return {name: digest(root / name) for name in paths_in(root, game)}


@contextlib.contextmanager
def temporary(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=".data-", suffix=".tmp")
    os.close(fd)
    tmp = Path(filename)
    try:
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def save_index(store, hashes, name=CATALOG):
    dest = target(store, name)
    content = (json.dumps(hashes, sort_keys=True, indent=2) + "\n").encode()
    with temporary(dest) as tmp:
        tmp.write_bytes(content)
        require(tmp.read_bytes() == content, "Index verification failed")
        os.replace(tmp, dest)


def validate(result):
    require(isinstance(result, dict) and all(isinstance(v, str) and
            re.fullmatch("[0-9a-f]{64}", v) for v in result.values()), "Invalid checksum index")
    check_names(result)
    return result


@contextlib.contextmanager
def writer(store):
    lock = store / "lock"
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError(f"Busy: {lock}") from None
    try:
        yield
    finally:
        lock.rmdir()


def install(source, dest, expected, old):
    with temporary(dest) as tmp:
        with tmp.open("wb") as out:
            shutil.copyfileobj(source, out, BLOCK)
            out.flush()
            os.fsync(out.fileno())
        require(digest(tmp) == expected, f"Checksum mismatch: {dest}")
        regular(dest)
        require((digest(dest) if dest.exists() else None) == old, f"Changed during copy: {dest}")
        os.replace(tmp, dest)


def transfer(hashes, current, dest, opener, dry=False):
    check_names(sorted(set(hashes) | set(current)))
    changes = [n for n in hashes if hashes[n] != current.get(n)]
    for name in changes:
        path = target(dest, name)
        require(not path.is_dir(), f"Directory blocks file: {path}")
    for name in changes:
        if dry:
            print("Would copy", name)
            continue
        path = target(dest, name)
        old = current.get(name)
        with opener(name) as src:
            install(src, path, hashes[name], old)
    print(f"{len(changes)} changed, {len(hashes)-len(changes)} identical")


def mango(tool, *args):
    exe = shutil.which(tool)
    require(exe, f"Install Mango's {tool} on PATH for HBS packages")
    result = subprocess.run([exe, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if result.returncode:
        raise ValueError(f"{tool} failed: {result.stdout[-1200:].decode(errors='replace').strip()}")


def check_payload_paths(names):
    for name in names:
        require(not any(p.casefold() in (".git", ".zippy", MANIFEST) for p in Path(name).parts),
                f"Reserved path: {name}")


def pack_hbs(root, names, output, expected=None):
    require(output.suffix.lower() == ".hbs", "Use an .hbs output filename")
    require(not output.exists() and not output.is_symlink(), f"Already exists: {output}")
    require(names, "No data to export")
    require(not any(p in output.resolve().parents for p in (ROOT / ("games" if GROUPED else "data"), META)),
            "Write packages outside managed data and .zippy/")
    check_names(names)
    check_payload_paths(names)
    # Mango strips input directory prefixes. Build a single tree of just the
    # selected paths, using hard links when source and staging share a volume.
    with tempfile.TemporaryDirectory(dir=META) as folder, temporary(output) as tmp:
        tree = Path(folder)
        entries = {}
        stamps = {}
        for name in sorted(names):
            src = target(root, name)
            dst = tree / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(src, dst)
            except OSError:
                shutil.copyfile(src, dst)
            info = dst.stat()
            stamps[name] = (info.st_size, info.st_mtime_ns)
            value = digest(dst)
            if expected is not None:
                require(value == expected[name], f"Origin checksum mismatch: {name}")
            entries[name] = {"size": info.st_size, "sha256": value}
        save_index(tree, {"format": 1, "files": entries}, MANIFEST)
        mango("mango-compress", "--method", "zstd", "--level", "1", "--output", tmp, tree)
        mango("mango-decompress", "--verify", tmp)
        for name, stamp in stamps.items():
            info = (tree / name).stat()
            require((info.st_size, info.st_mtime_ns) == stamp, f"Changed during export: {name}")
        os.replace(tmp, output)
    print(f"Exported {len(entries)} files to {output} ({output.stat().st_size} bytes)")


def verify_hbs(tree):
    manifest = load(target(tree, MANIFEST))
    require(manifest["format"] == 1, "Unsupported index.zippy format")
    entries = manifest["files"]
    require(isinstance(entries, dict) and entries, "Empty or invalid index.zippy")
    hashes = validate({n: e["sha256"] for n, e in entries.items()})
    check_payload_paths(hashes)
    actual = set()
    for path in tree.rglob("*"):
        regular(path)
        if path.is_file():
            actual.add(path.relative_to(tree).as_posix())
    require(actual == {MANIFEST, *hashes}, "Unexpected or missing HBS files")
    for name, value in hashes.items():
        path = target(tree, name)
        require(entries[name]["size"] == path.stat().st_size, f"Wrong size: {name}")
        require(value == digest(path), f"Wrong checksum: {name}")
    return hashes


def unpack_hbs(args, state):
    require(args.package.suffix.lower() == ".hbs", "Expected an .hbs package")
    # Extract into private scratch space. Only verified assets cross into games/.
    with tempfile.TemporaryDirectory(dir=META) as folder:
        tree = Path(folder)
        mango("mango-decompress", args.package.resolve(strict=True), tree)
        hashes = subset(verify_hbs(tree), args.game)
        require(hashes, "No matching game data")
        check_names(sorted(set(paths_in(ROOT, args.game)) | set(state["files"]) |
                           set(state["staged"]) | set(hashes)))
        current = {}
        staged = {}
        for name, value in hashes.items():
            existing = checksum(target(ROOT, name))
            if existing is not None:
                current[name] = existing
            if args.action == "import":
                require(name not in state["staged"] or state["staged"][name] == value == existing,
                        f"Already staged: {name}. Unstage before importing.")
                base = state["files"].get(name)
                require(existing in (None, base, value) or args.force,
                        f"Local edits: {name}. Back up changes or use import --force.")
                if value != base:
                    staged[name] = value
        transfer(hashes, current, ROOT, lambda n: (tree / n).open("rb"), args.dry_run)
        if args.action == "import":
            if args.dry_run:
                for name in staged:
                    print("Would stage", name)
            else:
                state["staged"].update(staged)
                save_index(META, state)
                print(f"{len(staged)} package changes staged. Review with zippy status.")


def subset(hashes, game):
    if not game:
        return hashes
    return {n: h for n, h in hashes.items() if n.split("/")[1] == game}


def compare(expected, actual, label):
    for name in sorted(set(expected) | set(actual)):
        if expected.get(name) != actual.get(name):
            kind = "extra" if name not in expected else "missing" if name not in actual else "different"
            print(f"{label}: {kind} {name}")
    require(expected == actual, f"{label} data differs")
    count = len(expected)
    print(f"{label}: {count} {'file' if count == 1 else 'files'} verified")


def checksum(path):
    regular(path)
    return digest(path) if path.exists() else None


def load(path):
    regular(path)
    return json.loads(path.read_bytes())


def object_path(meta, value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value), "Invalid object ID")
    return target(meta, "objects/" + value)


def remember(meta, source, value):
    obj = object_path(meta, value)
    if obj.exists():
        require(digest(obj) == value, f"Corrupt history: {obj}")
    else:
        with source.open("rb") as src:
            install(src, obj, value, None)


def read_catalog(meta):
    data = load(target(meta, CATALOG))
    require(data["format"] == 1 and re.fullmatch("[0-9a-f]{32}", data["id"]), "Invalid store")
    validate(data["files"])
    check_names(data["history"])
    for values in data["history"].values():
        require(isinstance(values, list) and values and
                all(re.fullmatch("[0-9a-f]{64}", v) for v in values), "Invalid file history")
    return data


def init_store(store, meta):
    require(not (meta / CATALOG).exists(), "Already initialized")
    require(not (store / ".pending.json").exists() and not (store / ".data-lock").exists(),
            "Finish any legacy transfers before migration")
    old = target(store, INDEX)
    files = scan(store)
    if old.exists():
        compare(validate(load(old)), files, "Origin")
    history = {}
    previous = target(store, ".previous")
    if previous.is_dir():
        for name, value in scan(previous).items():
            remember(meta, previous/name, value)
            history[name] = [value]
    save_index(meta, dict(format=1, id=uuid.uuid4().hex, files=files, history=history))
    if old.exists():
        os.replace(old, meta / "legacy-SHA256.json")
    print(f"Indexed {len(files)} files in {store}")


def local_state():
    path = target(META, CATALOG)
    if not path.exists():
        return dict(origin=None, files={}, staged={}, synced=[])
    state = load(path)
    validate(state["files"])
    validate({n: v for n, v in state["staged"].items() if v is not None})
    check_names(state["staged"])
    return state


def relative(raw):
    # The shell may have expanded a wildcard already. Windows passes it through.
    path = Path(os.path.abspath(raw)).relative_to(ROOT)
    require(managed(path.parts),
            f"Expected a managed data path: {raw}")
    return path.as_posix()


def matches(patterns, names):
    selected = set()
    for raw in patterns:
        pattern = relative(raw)
        if pattern in names:
            found = {pattern}
        else:
            found = {name for name in names if name.startswith(pattern + "/")
                     or fnmatch.fnmatchcase(name, pattern)}
        require(found, f"No matching data: {raw}")
        selected.update(found)
    return sorted(selected)


def stage(state, action, patterns):
    base, staged = state["files"], state["staged"]
    known = set(base) | set(staged)
    if action == "add":
        known = set(paths_in(ROOT))
    elif action == "unstage":
        known = set(staged)
    for name in matches(patterns, known):
        if action == "unstage":
            staged.pop(name)
            continue
        value = checksum(target(ROOT, name))
        if action == "rm":
            require(value is None or value == base.get(name) or name not in base,
                    f"Local edits in {name}. Back them up before removal.")
            value = None
        else:
            require(value, f"Missing file: {name}")
        if value == base.get(name):
            staged.pop(name, None)
        else:
            staged[name] = value
    check_names(sorted(set(staged) | set(base)))
    save_index(META, state)
    print(f"{len(staged)} staged")


def status(state, game):
    local = scan(ROOT, game)
    base = subset(state["files"], game)
    staged = subset(state["staged"], game)
    dirty = 0
    for name in sorted(set(local) | set(base) | set(staged)):
        if name in staged:
            value = staged[name]
            kind = "remove" if value is None else "update" if name in base else "add"
            print("staged", kind, name)
            expected = value if value is not None else base[name]
        else:
            expected = base.get(name)
        if local.get(name) != expected and not (name in staged and staged[name] is None and name not in local):
            kind = "missing" if name not in local else "untracked" if expected is None else "modified"
            print(kind, name)
            dirty += 1
    print(f"{len(base)} tracked, {len(staged)} staged, {dirty} unstaged")


def update(files, changes):
    for name, value in changes.items():
        if value is None:
            files.pop(name, None)
        else:
            files[name] = value


def trash(name, old):
    path = target(ROOT, name)
    if checksum(path) == old:
        dest = target(META, "trash/" + uuid.uuid4().hex + "/" + name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, dest)
        print("Moved to", dest.relative_to(ROOT))


def push(store, meta, catalog, state, args):
    changes = subset(state["staged"], args.game).copy()
    if not changes:
        print("Nothing staged. Use zippy add or zippy rm.")
        return
    require(state["origin"] == catalog["id"], "Pull from this origin before pushing")
    files = catalog["files"]
    check_names(sorted(set(files) | set(changes)))
    planned = {}
    for name, value in changes.items():
        require("*" in state["synced"] or name.split("/")[1] in state["synced"],
                f"Pull this game before pushing: {name}")
        old = files.get(name)
        require(old in (state["files"].get(name), value), f"Remote conflict: {name}. Pull and review first.")
        require(checksum(target(store, name)) == old, f"Unexpected NAS contents: {name}")
        local = checksum(target(ROOT, name))
        require(local == value or (value is None and local == state["files"].get(name)),
                f"Changed after staging: {name}. Review and stage again.")
        if old != value:
            planned[name] = value
            print("remove" if value is None else "upload", name)
    if args.dry_run:
        return
    # Keep replaced bytes before starting any visible changes. A journal allows
    # recovery if the process stops between a file rename and the index rename.
    if planned:
        for name in planned:
            if name in files:
                remember(meta, store/name, files[name])
        save_index(meta, planned, PENDING)
        for name, value in planned.items():
            dest = target(store, name)
            if value is None:
                require(checksum(dest) == files[name], f"Changed during removal: {name}")
                dest.unlink()
            else:
                with target(ROOT, name).open("rb") as src:
                    install(src, dest, value, files.get(name))
        finish(meta, catalog, planned)
    for name, value in changes.items():
        if value is None:
            trash(name, state["files"][name])
        del state["staged"][name]
    update(state["files"], changes)
    save_index(META, state)
    print(f"Pushed {len(planned)} changes")


def finish(meta, catalog, changes):
    for name, value in changes.items():
        old = catalog["files"].get(name)
        if old and old != value:
            catalog["history"].setdefault(name, []).append(old)
    update(catalog["files"], changes)
    save_index(meta, catalog)
    (meta / PENDING).unlink()


def recover(store, meta, catalog):
    planned = load(target(meta, PENDING))
    check_names(planned)
    validate({n: v for n, v in planned.items() if v is not None})
    applied = {}
    for name, value in planned.items():
        actual = checksum(target(store, name))
        old = catalog["files"].get(name)
        require(actual in (old, value), f"Unexpected change: {name}")
        if actual != old:
            if old:
                require(checksum(object_path(meta, old)) == old, f"Missing prior copy: {name}")
            applied[name] = value
    finish(meta, catalog, applied)
    print("Index recovered. Re-run push from the original client to finish.")


def pull(store, meta, catalog, state, args):
    game = args.game
    require(not subset(state["staged"], game), "Unstage or push pending changes before pulling")
    if state["origin"] not in (None, catalog["id"]):
        require(args.force and not game and not args.previous and not args.paths,
                "Different origin. Review the configuration before a full pull --force.")
        state = dict(origin=None, files={}, staged={}, synced=[])
    base = subset(state["files"], game)
    files = subset(catalog["files"], game)
    local = scan(ROOT, game)
    history = subset(catalog["history"], game)
    if args.previous:
        files = {n: values[-args.previous] for n, values in history.items() if len(values) >= args.previous}
        require(files, "No matching previous copies")
    if args.paths:
        names = matches(args.paths, set(files) if args.previous else set(base) | set(files))
        files = {n: files[n] for n in names if n in files}
        base = {n: base[n] for n in names if n in base}
    removed = {} if args.previous else {n: None for n in base.keys() - files.keys()}
    for name in set(files) | set(removed):
        if name in local and local[name] not in (base.get(name), files.get(name)):
            require(args.force, f"Local edits: {name}. Back up changes or use pull --force.")
    # A full pull also checks the origin snapshot. Narrow pulls only read
    # selected files. Push never hashes unrelated payloads on the share.
    if not args.previous and not args.paths:
        compare(files, scan(store, game), "Origin")

    def source(name):
        return (object_path(meta, files[name]) if args.previous else target(store, name)).open("rb")

    transfer(files, local, ROOT, source, args.dry_run)
    if args.dry_run:
        for name in removed:
            print("Would move to trash", name)
        return
    if args.previous:
        return
    for name in removed:
        trash(name, base[name])
    state["origin"] = catalog["id"]
    if not args.paths:
        state["synced"] = sorted(set(state["synced"]) | {game or "*"})
    update(state["files"], removed)
    update(state["files"], files)
    save_index(META, state)


def optimize(store, meta, catalog, args):
    compare(catalog["files"], scan(store), "Origin")
    history = catalog["history"]
    keep = {} if args.action == "optimize-harder" else {n: v[-1:] for n, v in history.items()}
    protected = {h for values in keep.values() for h in values}
    for value in protected:
        require(checksum(object_path(meta, value)) == value, f"Damaged history: {value}")
    garbage = []
    objects = target(meta, "objects")
    if objects.exists():
        for path in objects.iterdir():
            if path.name not in protected and re.fullmatch("[0-9a-f]{64}", path.name):
                require(checksum(path) == path.name, f"Unrecognized object: {path}")
                garbage.append(path)
    count = sum(map(len, history.values())) - len(keep)
    size = sum(p.stat().st_size for p in garbage)
    print(f"Prune {count} versions, {len(garbage)} objects, {size} bytes")
    if args.dry_run or not (count or garbage):
        return
    if not args.yes:
        require(sys.stdin.isatty() and input("Permanently prune these versions? [y/N] ").lower() == "y",
                "Cancelled. Use --yes for unattended pruning.")
    # Drop references first. A retry can collect any leftover objects safely.
    catalog["history"] = keep
    save_index(meta, catalog)
    for path in garbage:
        path.unlink()


def configure(args):
    config = configparser.ConfigParser(interpolation=None)
    location = args.store or os.getenv("ZIPPY_ORIGIN") or (GROUPED and os.getenv("RETROGAMES_DATA"))
    if args.action == "config":
        location = args.path
    elif not location and CONFIG.is_file():
        config.read(CONFIG, encoding="utf-8")
        location = config.get("remote", "origin")
    elif not location and (ROOT / ".tools-data").is_file():
        location = (ROOT / ".tools-data").read_text(encoding="utf-8").strip()
    require(location, "Run zippy config PATH or set ZIPPY_ORIGIN")
    store = Path(location).expanduser().resolve(strict=True)
    require(store.is_dir() and ROOT != store and ROOT not in store.parents and store not in ROOT.parents,
            "The store must be a separate directory outside the checkout")
    if args.action == "config":
        with temporary(CONFIG) as temp:
            temp.write_text(f"[remote]\norigin = {store}\n", encoding="utf-8")
            os.replace(temp, CONFIG)
        print(f"Origin: {store}")
    return store


def arguments():
    parser = argparse.ArgumentParser(prog="zippy", description=__doc__)
    parser.add_argument("--version", action="version", version=f"Zippy {VERSION}")
    parser.add_argument("--store", type=Path, help="Override the configured store")
    commands = parser.add_subparsers(title="commands", metavar="command", dest="action", required=True)
    commands.add_parser("list", help="List global backup targets")
    backup = commands.add_parser("backup", help="Download a configured SFTP site")
    backup.add_argument("name")
    backup.add_argument("--verify", action="store_true", help="Read every remote file")
    backup.add_argument("--dry-run", action="store_true")
    commands.add_parser("config", help="Remember an origin for this checkout").add_argument("path", type=Path)
    commands.add_parser("init", help="Initialize or upgrade the origin")
    commands.add_parser("recover", help="Reconcile an interrupted push")
    for action, help_text in (("add", "Stage files or directories for upload"),
                              ("rm", "Stage tracked files for removal"),
                              ("unstage", "Cancel staged operations")):
        commands.add_parser(action, help=help_text).add_argument("paths", nargs="+")
    for action in ("optimize", "optimize-harder"):
        p = commands.add_parser(action, help="Keep one previous copy" if action == "optimize" else "Keep current files only")
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--yes", action="store_true")
    export = commands.add_parser("export", help="Package selected working files in HBS")
    export.add_argument("paths", nargs="+", help="Files, directories or wildcards")
    export.add_argument("package", type=Path, help="Output .hbs file")
    for action, description in {
        "status": "Show local data changes",
        "pull": "Fetch tracked data from the origin",
        "push": "Publish staged changes",
        "verify": "Compare local and origin files with the index",
        "archive": "Package origin data as HBS",
        "restore": "Restore HBS locally without staging",
        "import": "Verify, install and stage an HBS contribution",
    }.items():
        p = commands.add_parser(action, help=description)
        if action in ("archive", "restore", "import"):
            p.add_argument("package", type=Path)
        if action == "import":
            p.add_argument("--force", action="store_true", help="Overwrite unstaged edits")
        p.set_defaults(game=None)
        if GROUPED:
            p.add_argument("--game", choices=sorted(d.name for d in (ROOT / "games").iterdir() if d.is_dir()))
        if action in ("pull", "push", "restore", "import"):
            p.add_argument("--dry-run", action="store_true")
        if action == "pull":
            p.add_argument("paths", nargs="*")
            p.add_argument("--force", action="store_true", help="Overwrite unstaged edits")
            versions = p.add_mutually_exclusive_group()
            versions.add_argument("--previous", action="store_const", const=1)
            versions.add_argument("--back", type=int, dest="previous", help="Number of revisions back")
    return parser.parse_args()


def run(args):
    action = args.action
    state = local_state()
    if action in ("add", "rm", "unstage"):
        return stage(state, action, args.paths)
    if action == "status":
        return status(state, args.game)
    if action == "export":
        return pack_hbs(ROOT, matches(args.paths, set(paths_in(ROOT))), args.package)
    if action in ("import", "restore"):
        if action == "restore":
            require(not subset(state["staged"], args.game), "Unstage or push before restoring")
        return unpack_hbs(args, state)
    store = configure(args)
    if action == "config":
        return
    meta = target(store, ".zippy")
    if action == "init":
        meta.mkdir(exist_ok=True)
        with writer(meta):
            init_store(store, meta)
            catalog = read_catalog(meta)
            if not catalog["files"] and not state["origin"]:
                state.update(origin=catalog["id"], synced=["*"])
                save_index(META, state)
        return
    require((meta / CATALOG).is_file(), "No Zippy index. Check the mount or run zippy init.")
    writing = action in ("push", "recover", "optimize", "optimize-harder")
    with writer(meta) if writing else contextlib.nullcontext():
        if not writing:
            require(not (meta / "lock").exists(), "Origin busy")
        catalog = read_catalog(meta)
        if action == "recover":
            return recover(store, meta, catalog)
        require(not target(meta, PENDING).exists(), "Interrupted push. Run zippy recover.")
        if action == "push":
            return push(store, meta, catalog, state, args)
        if action == "pull":
            require(args.previous is None or args.previous > 0, "Use --back with a positive number")
            return pull(store, meta, catalog, state, args)
        if action.startswith("optimize"):
            return optimize(store, meta, catalog, args)
        remote = subset(catalog["files"], args.game)
        if action == "archive":
            require(store not in args.package.resolve().parents, "Write archives outside the origin")
            require(set(remote) == set(paths_in(store, args.game)), "Origin file list differs from index")
            return pack_hbs(store, remote, args.package, expected=remote)
        if action == "verify":
            compare(remote, scan(store, args.game), "Origin")
            compare(remote, scan(ROOT, args.game), "Local")


def main():
    if len(sys.argv) == 1:
        print(f"Zippy {VERSION}")
        print("Run 'zippy --help' to see available commands.")
        return

    try:
        args = arguments()
        if args.action in ("list", "backup"):
            from backup import dispatch
            return dispatch(args)
        require(ROOT != Path.home(), "Run project commands inside a checkout, outside your home root")
        require(args.action in ("config", "restore", "import") or args.store or
                META.is_dir() or (ROOT / ".git").exists() or GROUPED or (ROOT / "data").is_dir(),
                "Run inside a project or use zippy config PATH from its root")
        regular(META)
        META.mkdir(exist_ok=True)
        with writer(META):
            run(args)
    except (OSError, ValueError, KeyError, TypeError, configparser.Error) as exc:
        sys.exit(f"zippy: {exc}")


if __name__ == "__main__":
    main()
