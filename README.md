<p align="center">
  <img src="zippylfs.jpg" width="224" height="224" alt="Zippy, a squirrel guarding a database">
</p>

# ZippyLFS - Large File Storage for Game Assets and Other Binary Files

Keep large working files on a mounted share and source code in Git.
Zippy synchronizes plain files with SHA-256 checksums, explicit staging
and prunable per-file history. It can also download independent SFTP backups.

[Requirements](#requirements) · [Install](#install) · [Projects](#projects) · [Website backups](#website-backups) ·
[Stage changes](#editing-assets) · [History](#history-and-pruning) ·
[HBS packages](#sharing-selected-edits) · [Maintenance](#archive-and-maintenance)

## Requirements

- **Python 3.9 or newer** runs Zippy. Mounted-share sync uses the standard library.
- **[Mango](https://github.com/t0rakka/mango)** supplies the required HBS tools.
  Install both `mango-compress` and `mango-decompress` on PATH. Export and
  archive use both tools to create and verify packages. Import and restore
  use `mango-decompress`.
- **SFTP backups** require Paramiko, SSH key authentication and a verified
  server host key. The `--sftp` installer uses venv and pip to install Paramiko.
  See [Website backups](#website-backups) for key setup.

### Mango tools for HBS

Follow the Mango build and install guide for
[Linux](https://github.com/t0rakka/mango/blob/main/docs/installation/setup-linux.md),
[Windows](https://github.com/t0rakka/mango/blob/main/docs/installation/setup-windows.md)
or [macOS](https://github.com/t0rakka/mango/blob/main/docs/installation/setup-macos.md).
Build Mango as a top-level project with `MANGO_BUILD_TOOLS=ON` and
`MANGO_INSTALL=ON`. Add the installation's `bin` directory to PATH.
Check that the terminal you use for Zippy can find both tools.

| Platform | Check the installation |
| --- | --- |
| Linux and macOS | `command -v mango-compress mango-decompress` |
| Windows PowerShell | `Get-Command mango-compress, mango-decompress` |

## Install

Open a terminal in the Zippy source directory. Use Python 3.9 or newer
from a permanent installation. The standard library covers mounted storage.
No administrator privileges or system package manager are required.

| Platform | Install or update | Include SFTP backups |
| --- | --- | --- |
| Linux or macOS | `python3 install.py` | `python3 install.py --sftp` |
| Windows PowerShell or Command Prompt | `py -3 install.py` | `py -3 install.py --sftp` |

On Windows, substitute `python` for `py -3` if needed. Install
[Python](https://www.python.org/downloads/) first if the command is missing.
The installer copies the program and prints its location and optional
dependency checks. Rerun after changing Zippy or upgrading Python.
The checkout can be moved after installation.

* Linux and macOS use `~/.local/bin/zippy` and `~/.local/share/zippy/`.
  If needed, the installer adds the bin directory to the startup file for
  zsh, bash, fish or a login shell. Use `--no-path` to manage PATH yourself.
* Windows uses `%LOCALAPPDATA%\Zippy\bin\zippy.cmd` and updates the user PATH.
  Reopen your terminal. Check `where.exe zippy` for older launchers.
* For SFTP, the installer uses Python's venv and pip to install Paramiko
  privately. This step requires internet access. If your Python distribution
  packages venv separately, install its venv support first.

Run `zippy --help` and `zippy list` in a new terminal. An empty list means
no global backup targets are configured. Project origins never appear here.

## Projects

Run setup from the project root. Later commands look up the nearest
`.zippy/` or Git checkout from your working directory. Arguments such as
`data/` are relative to the directory you run the command in.
Keep `.zippy/` and managed files out of Git.

Zippy 0.3 registers directories explicitly. The checkout and origin each
store the folder list in `.zippy/index.json`. A pull learns the list from
the origin. No per-folder files or Git configuration are needed.

Run `zippy add textures/` to register a folder and stage its current files.
Later, `status` reports new files anywhere below it. Stage them individually
or add the directory again. Missing files need explicit removal. Adding a
subdirectory of an existing registration simply stages its contents.
Use `zippy unstage textures/` to cancel pending changes for that tree.

| Command | Effect on the next push |
| --- | --- |
| `zippy rm textures/sky.png` | Retire one file and keep the folder registered, even if empty. |
| `zippy rm textures/` | Unregister the folder and retire its tracked files. |
| `zippy untrack textures/` | Retire the same files on the origin and keep the working copies on this client. |

Other clients receive removals on pull. Untracked files stay in place.
Use `zippy untrack textures/sky.png` to keep just that file locally.
After the push, it appears as untracked while its folder remains registered.
Adding the whole folder again will stage it for upload.

Upgrade all clients before switching an existing origin to format 2.
For an old format 1 origin run `zippy init` once to infer folders from
indexed paths and history, then `zippy pull` on each checkout. Review
empty or previously untracked directories and add them explicitly if needed.

For a new project with files in `data/`, create a separate empty directory
on the mounted share first. From the project root run the following.

```sh
zippy config /mnt/zippy/my-project
zippy init
zippy add data/
zippy status
zippy push --dry-run
zippy push
```

For an existing store use `zippy config PATH`, then `zippy pull` and
`zippy verify`. Skip init. Plain `push` covers the entire staging area.
In a grouped project, `push --game dallas-quest` limits it to one game.
The remaining examples use Retro Games.

## Website backups

Install with `--sftp`. Copy [config.example](config.example) to
`~/.zippy/config` (Windows `%USERPROFILE%\.zippy\config`) or add the
sections to an existing file. Replace the example settings with your own.

```ini
[storage]
root = /mnt/zippy

[backup example.org]
host = example.org
port = 22
user = backupuser
remote = public_html
workers = 4
prefetch = 16
```

Zippy scans directories in parallel, then reuses the same SFTP channels
for downloads and the final scan. Each worker uses one channel on a
shared SSH connection. Set `workers` from 1 to 8 (default 1). If the
server refuses more channels, Zippy continues with the ones it opened.
Set `prefetch` from 0 to 64 (default 0) to limit outstanding 32 KiB reads
per file. Zero disables prefetch. Prefetch requires Paramiko 3.3 or later.
The meter shows aggregate speed in yellow and transferred and total MiB
in light green. The file counter tracks completed downloads. Set
`NO_COLOR=1` for plain text.

Mount the share and set `root` to an existing absolute directory.
Before the first backup, configure SSH for each target.

1. **On the server**, authorize your workstation's **public SSH key** for
   the SFTP account named by `user`. Use the hosting provider's SSH key
   settings or add the contents of the `.pub` file to that account's
   `~/.ssh/authorized_keys`. The account needs read access to the remote tree.
2. **On the workstation**, keep the matching private key local. Zippy uses
   the SSH agent or default keys. For a different key location, set `key`
   to the absolute path of the private key in the backup section.
3. **Verify the server's host key** against the fingerprint supplied by the
   host before accepting it into `~/.ssh/known_hosts`. Use the configured
   hostname and port. For the example, connect with
   `sftp -P 22 backupuser@example.org` and check the fingerprint before accepting.

```sh
zippy list
zippy backup example.org --dry-run
zippy backup example.org
zippy backup example.org --verify
```

Each `[backup NAME]` defines one download-only target. Run these commands
from anywhere. The example stores live files under
`/mnt/zippy/example.org/public_html/`, alongside `/mnt/zippy/retrogames-data/`.
Use a dedicated destination and keep it free of manual edits.

The initial scan counts files as they are discovered. Local checks, file
comparisons and remote rechecks show percentage bars based on file count.
In a terminal, the download meter shows
the percentage complete, transferred and total MiB, speed, file count and
current filename. The first reading uses MB/s at 1 MB/s or higher. To avoid
flicker, the meter then switches to KB/s below 0.9 MB/s and back to MB/s
above 1.1 MB/s. The live reading
averages roughly three seconds and the final reading averages the entire
download. At 100% the download is complete. Wait for the remote recheck
and local updates to finish before disconnecting the share. Redirecting
standard error disables the meter.

A normal pass compares remote size and modification time against the last
inventory. Use `--verify` to read every file and catch same-size changes
with unchanged timestamps or damage to the local copy. Transfers are
staged and rehashed before replacement. Allow space for the changed files.
A dry run still downloads candidate files into temporary storage and may
create the target and metadata directories. It leaves the mirror and
catalog unchanged. Remote symlinks and nonportable names stop the run.

An unchanged backup finishes after one scan and the local metadata check.
Zippy rechecks the remote inventory before applying changes and during
`--verify`. Missing local files are downloaded again. Only existing files
being replaced or removed count toward the history step. Each file
is replaced atomically. After an interruption check for a stale lock and
rerun with `--verify`. Missing remote files are retired from the mirror.
Previous manifests live in `.zippy/history/`. To recover a file, look up
its SHA-256 in a prior manifest and copy `.zippy/objects/<sha256>` to a
separate recovery directory. Project pruning commands do not prune these backups.

## Get game data

### From an existing NAS

Mount the share first. Zippy calls the shared data folder the **origin**.
Choose the command for your machine and replace the example path with the
folder containing `.zippy/` and `games/`. The origin must be outside the
checkout. It can also be a local directory.

| Platform | Configure once per checkout |
| --- | --- |
| Linux | `zippy config /mnt/nas/retrogames-data` |
| Windows | `zippy config "\\nas\games\retrogames-data"` or `zippy config "Z:\retrogames-data"` |
| macOS | `zippy config "/Volumes/Games/retrogames-data"` |

Download the files and compare their SHA-256 checksums with the origin.

```sh
zippy pull
zippy verify
```

For just one game, run `zippy pull --game commando` followed by
`zippy verify --game commando`. A new checkout must pull the game or the
whole store before pushing to an existing origin. Run `init` only when
[creating a store](#archive-and-maintenance).

The origin is saved in the editable local file `.zippy/config`.

```ini
[remote]
origin = /mnt/nas/retrogames-data
```

Use an absolute path in this file. For a one-off override use
`zippy --store /path/to/retrogames-data verify`. The command-line path
takes precedence over `ZIPPY_ORIGIN`, then the legacy `RETROGAMES_DATA` for game collections, which
takes precedence over the config file. Git ignores `.zippy/` and each
game's `data/` directory.

### From an offline HBS package

Put the supplied package next to the repository directory. Adjust the path
if you stored it elsewhere. No NAS configuration is needed.

```sh
zippy restore ../retrogames-data.hbs --dry-run
zippy restore ../retrogames-data.hbs
```

Restore checks the package against its embedded manifest and writes files
to their original paths. **Matching local files can be overwritten.** Back
up any edits before restoring. To send changes back without NAS access,
[export the edited files](#sharing-selected-edits).

## Editing assets

Pull before working. Edit files in the local data directory, then stage
your changes with `add`. You can give it a file, a wildcard or a directory
to include recursively. Only staged changes go to the origin.

For example, start with `zippy pull --game commando`. After editing the
artwork, review and upload just that game's changes.

```sh
zippy add games/commando/data/art/
zippy status --game commando
zippy push --game commando --dry-run
zippy push --game commando
```

`add` records SHA-256 checksums. If you edit a staged file again, add it
again. A missing file by itself never stages a removal. For an intentional
deletion, review the staged path before pushing.

```sh
zippy rm games/commando/data/bad_image.jpg
zippy status --game commando
zippy push --game commando --dry-run
```

Confirm with `zippy push --game commando` or cancel with
`zippy unstage games/commando/data/bad_image.jpg` before pushing.
The file stays on disk until push. A successful deletion moves the matching
working copy to local `.zippy/trash/`. Other clients do the same on pull for
previously tracked, unchanged copies. Untracked files stay local.

Use `--game commando` on status, push, pull, verify, archive or restore to
limit the operation to one game. Status is offline. Verify reads the actual
share and working files and reports missing, modified and extra files.

### When two workstations edit the same file

Zippy rejects stale changes to the same path and checks all staged paths
before uploading. If another client changed a file, save your edits outside
the data tree, unstage the path and pull the new copy. Compare the two
binaries and stage your chosen version. Use `pull --force` only to discard
unstaged local edits. Changing the origin to a different store also requires
an explicit full pull with `--force`. There is no force push.

## History and pruning

The share contains the current `games/<game>/data/` trees, a SHA-256 catalog
at `.zippy/index.json` and previous bytes under `.zippy/objects/`. Files
with identical old contents share one stored object. Each path has its own
revision list. A deletion keeps the last live version recoverable.

To inspect an older asset, pick **one** of these commands. Start with a
clean working copy.

```sh
zippy pull --previous games/commando/data/art/title.jpg
```

For two revisions back, use `zippy pull --back 2 games/commando/data/art/title.jpg`.

Historical pulls only change the working copy. To make the restored file
current on the NAS, review it, run `zippy add games/commando/data/art/title.jpg`
and then `zippy push --game commando`.
Without a path, historical pulls act on every matching file with enough
history. Pruning applies to the whole store, including deleted paths.

| Command | Retention |
| --- | --- |
| `zippy optimize` | Current files and the most recent prior version per path |
| `zippy optimize-harder` | Current files only. Deleted files become unrecoverable through Zippy. |

Preview either with `--dry-run`. Pruning asks for confirmation unless given
`--yes`. Keep independent NAS backups. Anyone with direct write access to
the share can bypass the tool, so use NAS permissions to control access.

## Sharing selected edits

| Command | Reads from | Writes to |
| --- | --- | --- |
| `export` | Selected local files | New HBS package |
| `import` | HBS package | Local data and staging area |
| `archive` | Current origin files | New HBS package |
| `restore` | HBS package | Local data only |

Export directly from the working tree without staging or connecting to the
NAS. The last argument is the output filename. Pick a directory recursively,
a wildcard or several individual files.

```sh
zippy export games/dallas-quest/data/ ../dallas.hbs
zippy export games/commando/data/art/*.png ../artwork.hbs
```

HBS packages use Zstandard level 1. Each contains the selected assets at
their repository-relative paths and one root `index.zippy` manifest listing
registered folders, file sizes and SHA-256 checksums. No manifest goes into a game's data tree.

On the receiving checkout, pull the latest origin data before importing.
Use packages from a trusted source. Register any new folders before importing into a synchronized checkout. Import extracts into scratch space and
checks the entire package before installing and staging changed files.

```sh
zippy import ../dallas.hbs --dry-run
zippy import ../dallas.hbs
zippy status
zippy push --game dallas-quest
```

Review all staged changes for the game before pushing. Import never pushes
or deletes files omitted from the package. Conflicting staged paths must be
unstaged first. Use `--force` only if you mean to replace unstaged local edits.
Use `--game NAME` to take one game from a multi-game package. Packages carry
no origin history, so review contributions even when the local copy is clean.

## Archive and maintenance

```sh
zippy archive ../retrogames-data.hbs
zippy restore ../retrogames-data.hbs --dry-run
zippy restore ../retrogames-data.hbs
```

Zippy uses HBS for all packages. Archive reads current files from the
origin and includes the `index.zippy` manifest. It excludes history, Arcade
and local settings. Choose a new filename for each export. Restore verifies all
entries before replacing matching local files. It works offline and leaves
the origin and staging state alone. Use trusted archives and distribute only
assets you have permission to share.

### Create or move a store

For the first setup, create an empty directory outside your checkout.
From a checkout with the assets already present and no previous origin,
initialize the store once. This example seeds one game.

```sh
zippy config /mnt/nas/retrogames-data
zippy init
zippy add games/commando/data/
zippy push --game commando --dry-run
zippy push --game commando
zippy verify --game commando
```

To move a store, copy the entire directory including `.zippy/` while idle.
Update the configured path and verify it.

### Interrupted transfers

Every replacement uses a verified sibling temporary file and an atomic
rename. A batch can be interrupted between files. If a process crashes,
first confirm no writer is running before removing any abandoned empty
`.zippy/lock/` directory on that client or share. If the share contains
`.zippy/pending.json`, run `zippy recover` to reconcile completed operations
against the old and planned checksums. Retry push from the original client
to finish. Unexpected bytes stop recovery.


### Troubleshooting

| Symptom | Check |
| --- | --- |
| Shell cannot find Zippy | Open a new terminal and check PATH. Use `command -v zippy` or `where.exe zippy`. |
| Wrong checkout | Run from the project root and check the local `.zippy/config`. |
| Missing origin index | Check the mount and `.zippy/config`. The configured directory should contain `.zippy/index.json`. |
| Missing Mango tools | Check the [Mango installation](#mango-tools-for-hbs) in the same terminal. |
| Files appear untracked after restore | Restore works offline. Run `zippy pull` against the matching origin to establish the synchronized state. |

Run `python3 -m unittest` or `py -3 -m unittest` from the Zippy source
directory. Tests use disposable projects and simulated SFTP files. HBS
tests are skipped if the Mango tools are missing.
