#!/usr/bin/env python3
"""Name every obstacle to using the local gws launcher, and what to do about it.

It only looks at files: it changes none of them and starts no program. Whether gws
answers is asked by the installer, which can put things back if it does not.
"""
import json
import os
import shlex
import stat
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


def _package(program):
    """The folder of npm's package that this program is in, or None."""
    return next((parent for parent in program.parents if parent.parts[-3:] == ("node_modules", *PACKAGE.split("/"))), None)


def _program_of(package):
    """The program that this package names as its gws, or None if its package.json is missing or damaged, or is that of another package."""
    try:
        data = json.loads((package / "package.json").read_text(encoding="utf-8"))
        return (package / data["bin"]["gws"]).resolve() if data["name"] == PACKAGE else None
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return None


def _is_original(path):
    """Whether this is npm's link to the program that the installed package itself names as its gws."""
    try:
        program = path.resolve(strict=True)
        package = _package(program)
        return path.is_symlink() and package is not None and _program_of(package) == program
    except (OSError, RuntimeError):
        return False


def _mode(path, follow=True):
    try:
        return path.stat() if follow else path.lstat()
    except OSError:
        return None


def _package_folders(program):
    """The folders from this program up to node_modules. None for a program that is not inside one."""
    parents = list(program.parents)
    names = [parent.name for parent in parents]
    return parents[:names.index("node_modules") + 1] if "node_modules" in names else []


def look(folder):
    """Return every independently observed problem in repair order."""
    folder = Path(folder)
    found = []
    moved = set()

    def add(kind, name, step):
        found.append(Entry(kind, name, step))

    def move(*names):
        if ORIGINAL in names and _is_launcher(folder / "gws"):
            names = (*names, "gws")
        if "gws" in names and is_there(folder / ORIGINAL):
            names = (*names, ORIGINAL)
        fresh = list(dict.fromkeys(name for name in names if name not in moved and is_there(folder / name)))
        moved.update(fresh)
        if fresh:
            return "move away " + ", ".join(fresh)
        return "use the move away step above" if any(name in moved for name in names) else "nothing to move away"

    def look_at_program(name):
        """The program that the link of this name leads to, and its folders up to node_modules: who may write there can replace it.

        The launcher will start this program. Here it is not started.
        """
        info = _mode(folder / name)
        if info is None:
            add("original access", name, "look at the program it leads to, then " + move(name))
            return
        program = (folder / name).resolve()
        if info.st_uid != os.getuid():
            add("original owner", name, move(name) + f"; its program belongs to user {info.st_uid}")
        elif info.st_mode & 0o022:
            add("original mode", name, f"chmod go-w {shlex.quote(str(program))}")
        if not info.st_mode & 0o111:
            add("original executable", name, f"chmod +x {shlex.quote(str(program))}")
        for parent in _package_folders(program):
            info = _mode(parent)
            if info is None or info.st_uid != os.getuid():
                add("package folder", str(parent), move(name) + "; this folder cannot be looked at or belongs to another user")
            elif info.st_mode & 0o022:
                add("package folder", str(parent), f"chmod go-w {shlex.quote(str(parent))}")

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
        add("folder mode", str(folder), f"chmod go-w {shlex.quote(str(folder))}")

    leftover = stopped_write(folder)
    if leftover is not None:
        add("stopped write", leftover.name, f"look at {leftover.name}, then delete it")

    record_path = folder / RECORD_NAME
    record_present = is_there(record_path)
    record = read_record(folder)
    launcher_path = folder / "gws"
    original_path = folder / ORIGINAL
    launcher = _is_launcher(launcher_path)
    original = _is_original(original_path)
    npm_link = _is_original(launcher_path)
    copied = [name for name in (*COPIES, ORIGINAL, *(("gws",) if launcher else ())) if is_there(folder / name)]
    if copied and not record_present or record_present and record is None:
        add("record", RECORD_NAME, move(RECORD_NAME, *copied) +
            f"; this record is {'damaged' if record_present else 'missing'}, so nothing shows whose copied files they are")
        for name in COPIES:
            if not is_there(folder / name):
                add("copied file", name, "check again after the steps above")

    if record is not None:
        for name in (ORIGINAL, *COPIES, *(("gws",) if launcher else ())):
            path = folder / name
            if name in COPIES and record_present and not is_there(path):
                add("copied file", name, "check again after the steps above")
            if is_there(path) and fingerprint(contents(path)) not in record:
                add("fingerprint", name, move(name))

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
            add("file mode", name, "use the move away step above" if name in moved else f"chmod go-w {shlex.quote(str(path))}")
        if name == ORIGINAL and stat.S_ISLNK(link_info.st_mode):
            look_at_program(name)
        if name == "gws" and launcher and not (link_info.st_mode & 0o111):
            add("launcher executable", name, "use the move away step above" if name in moved else f"chmod +x {shlex.quote(str(path))}")

    # The npm link is the original while the launcher is absent.
    if npm_link:
        link_info = _mode(launcher_path, follow=False)
        if link_info is None:
            add("file access", "gws", "look at this path, then " + move("gws"))
        elif link_info.st_uid != os.getuid():
            add("file owner", "gws", move("gws") + f"; it belongs to user {link_info.st_uid}")
        look_at_program("gws")

    needs_npm = not is_there(launcher_path) or not (launcher or npm_link) or (launcher and not original)

    if launcher and original:
        different = [name for source, name in zip(SOURCES[1:], COPIES) if contents(folder / name) != contents(ROOT / source)]
        for name in different:
            if not any(item.kind == "copied file" and item.name == name for item in found):
                add("copied file", name, "check again after the steps above")
        if contents(launcher_path) != contents(ROOT / SOURCES[0]):
            add("launcher version", "gws", "check again after the steps above")
    elif npm_link:
        add("not installed", "gws", "not installed: check again after the steps above")
    if launcher and not is_there(original_path):
        add("original", ORIGINAL, "it is missing; the npm installation below brings the program back, and the installer this link")
    elif launcher and not original:
        add("original", ORIGINAL, move(ORIGINAL) + "; it does not lead to the program that npm's package names")
    # Last before npm: the steps above may concern files in this folder.
    packages = {_package(path.resolve()) for path in (original_path, launcher_path) if path.is_symlink()} - {None}
    for package in sorted(packages):
        if is_there(package) and _program_of(package) is None:
            add("package", str(package / "package.json"), f"move the folder {shlex.quote(str(package))} away; this file is missing, damaged or of another package")
    if needs_npm or "gws" in moved or not is_there(launcher_path):
        # npm cannot replace a foreign original. This entry follows every move.
        preparation = move("gws")
        add("npm installation", "gws", (f"{preparation}, then " if preparation.startswith("move away ") else "") +
            f"npm install -g {PACKAGE}, then run this check again, which looks at the new program")
    elif all(item.kind in {"not installed", "copied file", "launcher version"} for item in found):
        found = [item._replace(step=f"not installed: run {INSTALLER}" if item.kind == "not installed" else
                               f"run {INSTALLER}") for item in found]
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
