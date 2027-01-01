#!/usr/bin/env python3
"""Read every obstacle to using the local gws launcher."""
import json
import os
import stat
import subprocess
import sys
from collections import namedtuple
from pathlib import Path

sys.dont_write_bytecode = True
from gws_gate_files import RECORD_NAME, contents, fingerprint, is_there, read_record, stopped_write

ROOT = Path(__file__).resolve().parents[2]
SOURCES = (
    "execution/scripts/gws_gate.py",
    "lib/gmail_calls.py",
    "lib/gmail_approval.py",
    "lib/gmail_call_check.py",
)
COPIES = tuple(Path(source).name for source in SOURCES[1:])
ORIGINAL = "gws.ateles-original"
PACKAGE = "@googleworkspace/cli"
MARK = b"Installed in place of gws: asks whether a call may run"
INSTALLER = "the installer (execution/scripts/install_gws_gate.py)"
Entry = namedtuple("Entry", "kind name step")


def _is_launcher(path):
    try:
        return path.is_file() and not path.is_symlink() and MARK in path.read_bytes()[:300]
    except OSError:
        return False


def _is_original(path):
    """Whether this is npm's link to the program that the installed package itself names as its gws."""
    try:
        program = path.resolve(strict=True)
        folder = next(parent for parent in program.parents if parent.parts[-3:] == ("node_modules", *PACKAGE.split("/")))
        package = json.loads((folder / "package.json").read_text(encoding="utf-8"))
        return path.is_symlink() and package["name"] == PACKAGE and (folder / package["bin"]["gws"]).resolve() == program
    except (OSError, RuntimeError, StopIteration, ValueError, KeyError, TypeError):
        return False


def _version(program):
    """What this very file answers to --version, a call that reads nothing and changes nothing; None if it does not run."""
    try:
        result = subprocess.run([str(program), "--version"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _mode(path, follow=True):
    try:
        return path.stat() if follow else path.lstat()
    except OSError:
        return None


def look(folder):
    """Return every independently observed problem in repair order."""
    folder = Path(folder)
    found = []
    moved = set()

    def add(kind, name, step):
        found.append(Entry(kind, name, step))

    def move(*names):
        fresh = [name for name in names if name not in moved and is_there(folder / name)]
        moved.update(fresh)
        if fresh:
            return "move away " + ", ".join(fresh)
        return "use the move away step above" if any(name in moved for name in names) else "nothing to move away"

    if not folder.is_absolute() or not folder.is_dir():
        add("folder", str(folder), "give the folder where npm puts its commands")
        return found

    for source in SOURCES:
        if contents(ROOT / source) is None:
            add("checkout", source, "use a complete checkout")

    info = _mode(folder)
    if info is None:
        add("folder access", str(folder), "give a folder that can be looked at")
    elif info.st_uid != os.getuid():
        add("folder owner", str(folder), f"this folder belongs to user {info.st_uid}; use a folder owned by user {os.getuid()}")
    elif info.st_mode & 0o022:
        add("folder mode", str(folder), f"chmod go-w {folder}")

    leftover = stopped_write(folder)
    if leftover is not None:
        add("stopped write", leftover.name, f"look at {leftover.name}, then delete it")

    record_path = folder / RECORD_NAME
    record_present = is_there(record_path)
    record = read_record(folder)
    if record_present and record is None:
        copied = [name for name in ("gws", *COPIES) if is_there(folder / name)]
        add("record", RECORD_NAME, move(RECORD_NAME, *copied) +
            f"; nothing shows whose copied files they are; then npm install -g {PACKAGE}")

    launcher_path = folder / "gws"
    original_path = folder / ORIGINAL
    launcher = _is_launcher(launcher_path)
    original = _is_original(original_path)
    npm_link = _is_original(launcher_path)

    if record is not None:
        for name in (ORIGINAL, *COPIES, *(("gws",) if launcher else ())):
            path = folder / name
            if is_there(path) and fingerprint(contents(path)) not in record:
                step = move(name)
                if name == "gws" and not record_present:
                    step += f", then npm install -g {PACKAGE}"
                add("fingerprint", name, step)

    for name in (RECORD_NAME, *COPIES, ORIGINAL, *(("gws",) if launcher else ())):
        path = folder / name
        if not is_there(path):
            continue
        link_info = _mode(path, follow=False)
        if link_info is None:
            add("file access", name, "look at this path, then " + move(name))
            continue
        if link_info.st_uid != os.getuid():
            add("file owner", name, move(name) + f"; it belongs to user {link_info.st_uid}")
        elif not stat.S_ISLNK(link_info.st_mode) and link_info.st_mode & 0o022:
            add("file mode", name, "use the move away step above" if name in moved else f"chmod go-w {path}")
        if name == ORIGINAL and stat.S_ISLNK(link_info.st_mode):
            target_info = _mode(path)
            if target_info is None:
                add("original access", name, "look at the program it leads to, then " + move(name))
            elif target_info.st_uid != os.getuid():
                add("original owner", name, move(name) + f"; its program belongs to user {target_info.st_uid}")
            elif target_info.st_mode & 0o022:
                add("original mode", name, f"chmod go-w {path.resolve()}")
        if name == "gws" and launcher and not (link_info.st_mode & 0o111):
            add("launcher executable", name, "use the move away step above" if name in moved else f"chmod +x {path}")

    if not is_there(launcher_path) or not (launcher or npm_link) or (launcher and not original):
        reason = "gws.ateles-original is missing or not npm's link; " if not original and not npm_link else ""
        add("npm installation", "gws", reason + move("gws", ORIGINAL) + f", then npm install -g {PACKAGE}")

    if launcher and original:
        direct = _version(original_path)
        if direct is None:
            add("original version", ORIGINAL, move("gws", ORIGINAL) + f", then npm install -g {PACKAGE}")
        different = [name for source, name in zip(SOURCES[1:], COPIES) if contents(folder / name) != contents(ROOT / source)]
        for name in different:
            add("copied file", name, f"run {INSTALLER}")
        if contents(launcher_path) != contents(ROOT / SOURCES[0]) or (direct is not None and _version(launcher_path) != direct):
            add("launcher version", "gws", f"run {INSTALLER}")
    elif npm_link:
        add("not installed", "gws", f"not installed: run {INSTALLER}")
    return found


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", required=True, type=Path)
    args = parser.parse_args(argv)
    problems = look(args.dir)
    for problem in problems:
        print(f"{problem.kind}: {problem.name}; {problem.step}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
