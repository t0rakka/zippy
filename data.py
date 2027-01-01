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

VERSION = "0.3.1"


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


def legacy_roots(names):
    roots = set()
    for name in names:
        parts = name.split("/")
        if len(parts) >= 4 and parts[0] == "games" and parts[2] == "data":
            roots.add("/".join(parts[:3]))
        else:
            require(len(parts) >= 2 and parts[0] == "data", f"Invalid legacy asset: {name}")
            roots.add("data")
    return sorted(roots)


def inside(name, roots):
    return any(name.startswith(root + "/") for root in roots)


def containing_folder(name, roots):
    return next((r for r in roots if name == r or name.startswith(r + "/")), None)


def check_roots(roots, files=()):
    check_names(roots)  # Also rejects nested and case-aliased roots.
    for name in files:
        require(inside(name, roots), f"Outside registered folders: {name}")


def scoped(roots, game):
    return {r for r in roots if not game or r.startswith(f"games/{game}/")}


def working_roots(state):
    return set(state["roots"]) | set(state["staged_roots"])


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
            check_payload_paths([name])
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


def paths_in(root, roots, game=None):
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
    check_roots(roots)
    for name in sorted(scoped(roots, game)):
        folder = target(root, name)
        if folder.exists():
            require(folder.is_dir(), f"Expected a directory: {name}")
            paths.extend(walk(folder))
    check_names(paths)
    return paths


def scan(root, roots, game=None):
    return {name: digest(root / name) for name in paths_in(root, roots, game)}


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


def pack_hbs(root, names, output, roots, expected=None):
    require(output.suffix.lower() == ".hbs", "Use an .hbs output filename")
    require(not output.exists() and not output.is_symlink(), f"Already exists: {output}")
    require(names or (expected is not None and roots), "No data to export")
    require(not any(p in output.resolve().parents for p in [META, *(ROOT / r for r in roots)]),
            "Write packages outside managed data and .zippy/")
    check_names(names)
    check_roots(roots, names)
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
        selected = sorted(r for r in roots if expected is not None or any(inside(n, [r]) for n in names))
        save_index(tree, {"format": 2, "roots": selected, "files": entries}, MANIFEST)
        mango("mango-compress", "--method", "zstd", "--level", "1", "--output", tmp, tree)
        mango("mango-decompress", "--verify", tmp)
        for name, stamp in stamps.items():
            info = (tree / name).stat()
            require((info.st_size, info.st_mtime_ns) == stamp, f"Changed during export: {name}")
        os.replace(tmp, output)
    print(f"Exported {len(entries)} files to {output} ({output.stat().st_size} bytes)")


def verify_hbs(tree):
    manifest = load(target(tree, MANIFEST))
    require(manifest["format"] in (1, 2), "Unsupported index.zippy format")
    entries = manifest["files"]
    require(isinstance(entries, dict) and (entries or manifest.get("roots")), "Empty or invalid index.zippy")
    hashes = validate({n: e["sha256"] for n, e in entries.items()})
    roots = legacy_roots(hashes) if manifest["format"] == 1 else manifest["roots"]
    require(isinstance(roots, list), "Invalid package folders")
    check_roots(roots, hashes)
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
    return hashes, roots


def unpack_hbs(args, state):
    require(args.package.suffix.lower() == ".hbs", "Expected an .hbs package")
    # Extract into private scratch space before installing verified assets.
    with tempfile.TemporaryDirectory(dir=META) as folder:
        tree = Path(folder)
        mango("mango-decompress", args.package.resolve(strict=True), tree)
        hashes, roots = verify_hbs(tree)
        hashes = subset(hashes, args.game)
        roots = scoped(roots, args.game)
        known = working_roots(state)
        check_roots(known | roots)
        require(not any(state["staged_roots"].get(r) is False for r in roots),
                "Unstage folder removals before importing")
        if state["origin"]:
            require(roots <= known, "Register new package folders with zippy add first")
        require(roots, "No matching folders")
        check_names(sorted(set(paths_in(ROOT, known | roots, args.game)) | set(state["files"]) |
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
        if not args.dry_run:
            for folder in roots:
                target(ROOT, folder).mkdir(parents=True, exist_ok=True)
        if not args.dry_run and not state["origin"]:
            state["roots"] = sorted(set(state["roots"]) | (roots - known))
            save_index(META, state)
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
    return {n: h for n, h in hashes.items() if n.startswith(f"games/{game}/")}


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
    require(data["format"] in (1, 2) and re.fullmatch("[0-9a-f]{32}", data["id"]), "Invalid store")
    validate(data["files"])
    if data["format"] == 1:
        data["roots"] = legacy_roots(data["files"].keys() | data["history"].keys())
    require(isinstance(data["roots"], list), "Invalid folders")
    check_roots(data["roots"], data["files"])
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
    files = validate(load(old)) if old.exists() else {}
    roots = legacy_roots(files)
    if old.exists():
        compare(files, scan(store, roots), "Origin")
    history = {}
    previous = target(store, ".previous")
    if previous.is_dir():
        for name, value in scan(previous, roots).items():
            remember(meta, previous/name, value)
            history[name] = [value]
    save_index(meta, dict(format=2, roots=roots, id=uuid.uuid4().hex, files=files, history=history))
    if old.exists():
        os.replace(old, meta / "legacy-SHA256.json")
    print(f"Indexed {len(files)} files in {store}")


def empty_state():
    return dict(origin=None, files={}, staged={}, synced=[], roots=[], staged_roots={}, cached=[])


def local_state():
    path = target(META, CATALOG)
    if not path.exists():
        return empty_state()
    state = load(path)
    validate(state["files"])
    validate({n: v for n, v in state["staged"].items() if v is not None})
    check_names(state["staged"])
    if "roots" not in state:
        state.update(roots=legacy_roots(state["files"].keys() | state["staged"].keys()),
                     staged_roots={}, cached=[])
    check_roots(state["roots"], state["files"])
    check_roots(working_roots(state), state["staged"])
    require(all(type(v) is bool and v != (r in state["roots"])
                for r, v in state["staged_roots"].items()), "Invalid staged folders")
    require(all(n in state["staged"] and state["staged"][n] is None
                for n in state["cached"]), "Invalid untrack entries")
    return state


def relative(raw):
    # The shell may have expanded a wildcard already. Windows passes it through.
    path = Path(os.path.abspath(raw)).relative_to(ROOT)
    require(path.parts, "Specify a subdirectory, not the checkout root")
    check_payload_paths([path.as_posix()])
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
    keep_local = action == "untrack"
    base, staged = state["files"], state["staged"]
    folders = state["staged_roots"]
    keep = set(state["cached"])
    listings = {}
    for raw in patterns:
        path = relative(raw)
        roots = working_roots(state)
        folder = containing_folder(path, roots)
        if action == "add":
            if folder is None:
                check_roots([*roots, path])
                require(target(ROOT, path).is_dir(), f"Add the containing directory first: {path}")
                folders[path] = True
                roots.add(path)
                folder = path
            require(folders.get(folder) is not False, "Unstage the folder removal first")
            if folder not in listings:
                listings[folder] = set(paths_in(ROOT, [folder]))
            known = listings[folder]
        else:
            known = set(staged) if action == "unstage" else set(base) | set(staged)
            if path in roots:
                if action in ("rm", "untrack") and path in state["roots"]:
                    folders[path] = False
                else:
                    folders.pop(path, None)
        if path in roots:
            selected = sorted(n for n in known if inside(n, [path]))
        else:
            require(inside(path, roots), f"Specify a path inside a registered folder: {path}")
            selected = matches([raw], known)
        for name in selected:
            keep.discard(name)
            if action == "unstage":
                require(folders.get(folder) is not False,
                        "Unstage the whole folder removal first")
                staged.pop(name)
                continue
            value = checksum(target(ROOT, name))
            if action in ("rm", "untrack"):
                require(keep_local or value is None or value == base.get(name) or name not in base,
                        f"Local edits in {name}. Back them up before removal.")
                value = None
                if keep_local and name in base:
                    keep.add(name)
            else:
                require(value, f"Missing file: {name}")
            if value == base.get(name):
                staged.pop(name, None)
            else:
                staged[name] = value
    state["cached"] = sorted(keep)
    check_names(sorted(set(staged) | set(base)))
    save_index(META, state)
    print(f"{len(staged)} staged")


def supports_color(stream):
    return (stream.isatty() and not os.getenv("NO_COLOR") and os.getenv("TERM") != "dumb"
            and (os.name != "nt" or bool(os.getenv("WT_SESSION") or os.getenv("TERM"))))


def status(state, game):
    local = scan(ROOT, working_roots(state), game)
    base = subset(state["files"], game)
    staged = subset(state["staged"], game)
    keep = set(state["cached"])
    ready = {"remove": [], "untrack": [], "update": [], "add": []}
    pending = {"missing": [], "modified": [], "untracked": []}
    folders = subset(state["staged_roots"], game)
    for name, add in sorted(folders.items()):
        kind = "add" if add else "remove"
        if not add and any(n.startswith(name + "/") for n in keep):
            kind = "untrack"
        ready[kind].append(name + "/")
    for name in sorted(set(local) | set(base) | set(staged)):
        expected = base.get(name)
        if name in staged:
            value = staged[name]
            if value is None:
                kind = "untrack" if name in keep else "remove"
            else:
                kind = "update" if name in base else "add"
            ready[kind].append(name)
            if value is None and (name not in local or name in keep):
                continue  # An already deleted file matches its staged removal.
            if value is not None:
                expected = value
        if local.get(name) != expected:
            kind = "missing" if name not in local else "untracked" if expected is None else "modified"
            pending[kind].append(name)

    colors = {"add": 92, "untracked": 92, "remove": 91, "untrack": 91, "missing": 91,
              "update": 94, "modified": 94}
    color = supports_color(sys.stdout)
    width = max(map(len, (*ready, *pending)))
    for title, groups in (("Staged", ready), ("Unstaged", pending)):
        if not any(groups.values()):
            continue
        print(title)
        for kind, names in groups.items():
            label = f"\033[{colors[kind]}m{kind}\033[0m" if color else kind
            padding = " " * (width - len(kind))
            for name in names:
                print(f"  {label}{padding}  {name}")
        print()
    dirty = sum(map(len, pending.values()))
    suffix = f", {len(folders)} folder changes" if folders else ""
    print(f"{len(base)} tracked, {len(staged)} staged, {dirty} unstaged{suffix}")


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
    folders = subset(state["staged_roots"], args.game).copy()
    if not changes and not folders:
        print("Nothing staged. Use zippy add, zippy rm or zippy untrack.")
        return
    require(state["origin"] == catalog["id"], "Pull from this origin before pushing")
    files = catalog["files"]
    roots = set(catalog["roots"])
    for name in (*changes, *folders):
        require("*" in state["synced"] or any(name.startswith(f"games/{g}/") for g in state["synced"]),
                f"Pull before pushing: {name}")
    for folder, add in folders.items():
        if add:
            roots.add(folder)
            require(set(paths_in(store, [folder])) == {n for n in files if inside(n, [folder])},
                    f"Unexpected NAS contents: {folder}")
        else:
            require(all(changes.get(n, False) is None for n in files if inside(n, [folder])),
                    f"Remote conflict: {folder}. Pull and review first.")
            roots.discard(folder)
        print("register" if add else "unregister", folder + "/")
    for name in changes:
        if changes[name] is not None:
            require(containing_folder(name, roots) == containing_folder(name, working_roots(state)),
                    f"Remote folder changed: {name}. Pull and review first.")
    future = files.copy()
    update(future, changes)
    check_roots(roots, future)
    check_names(sorted(set(files) | set(changes)))
    planned = {}
    for name, value in changes.items():
        old = files.get(name)
        require(old in (state["files"].get(name), value), f"Remote conflict: {name}. Pull and review first.")
        require(checksum(target(store, name)) == old, f"Unexpected NAS contents: {name}")
        local = checksum(target(ROOT, name))
        require(name in state["cached"] or local == value or (value is None and local == state["files"].get(name)),
                f"Changed after staging: {name}. Review and stage again.")
        if old != value:
            planned[name] = value
            operation = "untrack" if name in state["cached"] else "remove"
            print(operation if value is None else "upload", name)
    if args.dry_run:
        return
    # Keep replaced bytes before starting any visible changes. A journal allows
    # recovery if the process stops between a file rename and the index rename.
    if planned or folders:
        for name in planned:
            if name in files:
                remember(meta, store/name, files[name])
        save_index(meta, dict(changes=planned, roots=sorted(roots)), PENDING)
        for name, value in planned.items():
            dest = target(store, name)
            if value is None:
                require(checksum(dest) == files[name], f"Changed during removal: {name}")
                dest.unlink()
            else:
                with target(ROOT, name).open("rb") as src:
                    install(src, dest, value, files.get(name))
        finish(meta, catalog, planned, roots)
    for name, value in changes.items():
        if value is None and name not in state["cached"]:
            trash(name, state["files"][name])
        del state["staged"][name]
    state["cached"] = sorted(set(state["cached"]) - changes.keys())
    local_roots = set(state["roots"])
    for folder, add in folders.items():
        if add:
            local_roots.add(folder)
        else:
            local_roots.discard(folder)
        del state["staged_roots"][folder]
    state["roots"] = sorted(local_roots)
    update(state["files"], changes)
    save_index(META, state)
    print(f"Pushed {len(planned)} changes")


def finish(meta, catalog, changes, roots):
    for name, value in changes.items():
        old = catalog["files"].get(name)
        if old and old != value:
            catalog["history"].setdefault(name, []).append(old)
    update(catalog["files"], changes)
    check_roots(roots, catalog["files"])
    catalog.update(format=2, roots=sorted(roots))
    save_index(meta, catalog)
    (meta / PENDING).unlink()


def recover(store, meta, catalog):
    planned = load(target(meta, PENDING))
    roots = set(catalog["roots"])
    if "roots" in planned:
        roots = set(planned["roots"])
        planned = planned["changes"]
    check_roots(roots)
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
    # Keep a partly removed folder registered until its last file is gone.
    for folder in catalog["roots"]:
        if any(inside(n, [folder]) and n not in applied for n in catalog["files"]):
            roots.add(folder)
    finish(meta, catalog, applied, roots)
    print("Index recovered. Re-run push from the original client to finish.")


def pull(store, meta, catalog, state, args):
    game = args.game
    require(not subset(state["staged"], game) and not subset(state["staged_roots"], game), "Unstage or push pending changes before pulling")
    if state["origin"] not in (None, catalog["id"]):
        require(args.force and not game and not args.previous and not args.paths,
                "Different origin. Review the configuration before a full pull --force.")
        state = empty_state()
    base = subset(state["files"], game)
    files = subset(catalog["files"], game)
    old_roots = set(state["roots"])
    incoming = scoped(catalog["roots"], game)
    history = subset(catalog["history"], game)
    if args.previous:
        files = {n: values[-args.previous] for n, values in history.items() if len(values) >= args.previous}
        require(files, "No matching previous copies")
    if args.paths:
        names = matches(args.paths, set(files) if args.previous else set(base) | set(files))
        files = {n: files[n] for n in names if n in files}
        base = {n: base[n] for n in names if n in base}
        incoming = {r for r in incoming if any(inside(n, [r]) for n in files)}
    if args.previous:
        local = {n: h for n in files if (h := checksum(target(ROOT, n))) is not None}
    else:
        local = scan(ROOT, old_roots | incoming, game)
    removed = {} if args.previous else {n: None for n in base.keys() - files.keys()}
    for name in set(files) | set(removed):
        if name in local and local[name] not in (base.get(name), files.get(name)):
            require(args.force, f"Local edits: {name}. Back up changes or use pull --force.")
    # A full pull also checks the origin snapshot. Narrow pulls only read
    # selected files. Push never hashes unrelated payloads on the share.
    if not args.previous and not args.paths:
        compare(files, scan(store, catalog["roots"], game), "Origin")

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
    if not args.paths:
        old_roots -= scoped(old_roots, game)
        for folder in incoming:
            target(ROOT, folder).mkdir(parents=True, exist_ok=True)
    state["roots"] = sorted(old_roots | incoming)
    state["origin"] = catalog["id"]
    if not args.paths:
        state["synced"] = sorted(set(state["synced"]) | {game or "*"})
    update(state["files"], removed)
    update(state["files"], files)
    save_index(META, state)


def optimize(store, meta, catalog, args):
    compare(catalog["files"], scan(store, catalog["roots"]), "Origin")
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
    for action, help_text in (("add", "Register folders and stage files for upload"),
                              ("rm", "Stage removal from the origin and local checkout"),
                              ("untrack", "Stage removal from the origin and keep local files"),
                              ("unstage", "Cancel staged operations")):
        p = commands.add_parser(action, help=help_text)
        p.add_argument("paths", nargs="+")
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
    if action in ("add", "rm", "untrack", "unstage"):
        return stage(state, action, args.paths)
    if action == "status":
        return status(state, args.game)
    if action == "export":
        roots = working_roots(state)
        return pack_hbs(ROOT, matches(args.paths, set(paths_in(ROOT, roots))), args.package, roots)
    if action in ("import", "restore"):
        if action == "restore":
            require(not subset(state["staged"], args.game) and not subset(state["staged_roots"], args.game), "Unstage or push before restoring")
        return unpack_hbs(args, state)
    store = configure(args)
    if action == "config":
        return
    meta = target(store, ".zippy")
    if action == "init":
        meta.mkdir(exist_ok=True)
        with writer(meta):
            if (meta / CATALOG).exists():
                catalog = read_catalog(meta)
                require(catalog["format"] == 1 and not (meta / PENDING).exists(),
                        "Already initialized or interrupted push")
                compare(catalog["files"], scan(store, catalog["roots"]), "Origin")
                catalog["format"] = 2
                save_index(meta, catalog)
                print(f"Registered {len(catalog['roots'])} folders")
                return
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
            require(set(remote) == set(paths_in(store, catalog["roots"], args.game)), "Origin file list differs from index")
            return pack_hbs(store, remote, args.package, scoped(catalog["roots"], args.game), expected=remote)
        if action == "verify":
            require(scoped(state["roots"], args.game) == scoped(catalog["roots"], args.game),
                    "Registered folders differ. Pull to synchronize.")
            compare(remote, scan(store, catalog["roots"], args.game), "Origin")
            compare(remote, scan(ROOT, catalog["roots"], args.game), "Local")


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
