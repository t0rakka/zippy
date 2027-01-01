"""Install the standalone Zippy command for the current user."""
import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import venv
import zipfile

HOME = Path.home()
WINDOWS = os.name == "nt"
APP = (Path(os.environ["LOCALAPPDATA"]) / "Zippy" if WINDOWS
       else HOME / ".local/share/zippy")
BIN = APP / "bin" if WINDOWS else HOME / ".local/bin"
SOURCE = Path(__file__).resolve().parent


def add_path():
    if not WINDOWS and os.path.normcase(str(BIN)) in os.path.normcase(os.environ.get("PATH", "")).split(os.pathsep):
        return
    if WINDOWS:
        import winreg
        import ctypes
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            try:
                current, kind = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                current, kind = "", winreg.REG_EXPAND_SZ
            if str(BIN).casefold() not in os.path.expandvars(current).casefold().split(";"):
                winreg.SetValueEx(key, "Path", 0, kind, str(BIN) + ";" + current)
        ctypes.windll.user32.SendMessageTimeoutW(0xffff, 0x1a, 0, "Environment", 2, 2000, None)
    else:
        shell = Path(os.environ.get("SHELL", "sh")).name
        line = 'export PATH="$HOME/.local/bin:$PATH"'
        if shell == "fish":
            profile = HOME / ".config/fish/config.fish"
            line = 'fish_add_path "$HOME/.local/bin"'
        elif shell == "zsh":
            profile = Path(os.environ.get("ZDOTDIR") or HOME) / ".zshrc"
        elif shell == "bash":
            profile = HOME / (".bash_profile" if sys.platform == "darwin" else ".bashrc")
        else:
            profile = HOME / ".profile"
        profile.parent.mkdir(parents=True, exist_ok=True)
        if not profile.exists() or line not in profile.read_text(encoding="utf-8").splitlines():
            with profile.open("a", encoding="utf-8") as f:
                f.write("\n# Zippy user commands\n" + line + "\n")
            print("Updated", profile)
    print("Open a new terminal to use zippy.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sftp", action="store_true", help="Install Paramiko in a private environment")
    parser.add_argument("--no-path", action="store_true", help="Leave shell settings unchanged")
    args = parser.parse_args()
    if sys.version_info < (3, 9):
        sys.exit("Python 3.9 or newer required")
    launcher = BIN / ("zippy.cmd" if WINDOWS else "zippy")
    if launcher.exists():
        previous = launcher.read_bytes()
        if (b"Zippy standalone" not in previous and b"Locate this checkout's data tool" not in previous
                and b'py -3 "%~dp0zippy"' not in previous):
            sys.exit(f"Unrecognized command at {launcher}. Move it aside before installing.")
    APP.mkdir(parents=True, exist_ok=True)
    BIN.mkdir(parents=True, exist_ok=True)
    env = APP / "venv"
    python = env / ("Scripts/python.exe" if WINDOWS else "bin/python")
    if args.sftp:
        venv.create(env, with_pip=True)
        subprocess.run([python, "-m", "pip", "install", "paramiko>=3.3"], check=True)
    if not python.is_file():
        python = Path(sys.executable)
    archive = APP / "zippy.pyz"
    with tempfile.TemporaryDirectory(dir=APP) as tmp:
        package = Path(tmp) / archive.name
        with zipfile.ZipFile(package, "w") as out:
            out.writestr("__main__.py", "from data import main\nmain()\n")
            for name in ("data.py", "backup.py"):
                out.write(SOURCE / name, name)
        subprocess.run([python, package, "--help"], check=True, stdout=subprocess.DEVNULL)
        os.replace(package, archive)
    if WINDOWS:
        script = f'@echo off\nrem Zippy standalone\n"{python}" "{archive}" %*\n'
    else:
        script = '#!/bin/sh\n# Zippy standalone\nexec ' + shlex.join([str(python), str(archive)]) + ' "$@"\n'
    with tempfile.TemporaryDirectory(dir=BIN) as tmp:
        command = Path(tmp) / launcher.name
        command.write_text(script, encoding="utf-8")
        command.chmod(0o755)
        os.replace(command, launcher)
    print("Installed", launcher)
    if not args.no_path:
        add_path()
    for tool in ("mango-compress", "mango-decompress"):
        print(tool, shutil.which(tool) or "missing (optional for HBS)")
    result = subprocess.run([python, "-c", "import paramiko"], stderr=subprocess.DEVNULL)
    print("SFTP:", "available" if not result.returncode else "optional, rerun with --sftp")


if __name__ == "__main__":
    main()
