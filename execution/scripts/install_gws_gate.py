#!/usr/bin/env python3
"""Install, update, check, or remove the launcher in front of gws, in the one folder that --dir names.

The folder is never searched for: a wrong guess would replace a program that
every session uses. The launcher and its modules are copied next to gws, so
a change in this checkout reaches the command only when this script runs again.

An installation counts only when the launcher can be started and `gws --version`
gives the same answer through it as without it. Otherwise the original is put
back at once.

A file is overwritten or deleted only if gws.ateles-installed holds the
fingerprint of its present contents, because this script wrote them. Anything
else under one of our names is someone else's: then nothing is changed. The one
exception is npm's own link gws, which is kept as gws.ateles-original.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().with_name("gws_gate.py")
LIBRARY = Path(__file__).resolve().parents[2] / "lib"
LIBRARY_NAMES = ("gmail_calls.py", "gmail_approval.py", "gmail_call_check.py")
ORIGINAL_NAME = "gws.ateles-original"
RECORD_NAME = "gws.ateles-installed"
RECORD_HEAD = "Written by execution/scripts/install_gws_gate.py. Fingerprints of the files that it put into this folder:"
PACKAGE = "@googleworkspace/cli"
MARK = b"Installed in place of gws: asks whether a call may run"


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


def _fingerprint(path):
    """Of a link the target, of a file the contents; None for anything else and for what cannot be read."""
    try:
        contents = b"link " + os.fsencode(os.readlink(path)) if path.is_symlink() else b"file " + path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(contents).hexdigest()


def _record_text(known):
    """The heading, the fingerprints in order, and a last line that closes them: the fingerprint of all lines above it."""
    lines = "\n".join([RECORD_HEAD, *sorted(known)]) + "\n"
    return (lines + "end " + hashlib.sha256(lines.encode()).hexdigest() + "\n").encode()


def _read_record(record):
    """The fingerprints; an empty set without a record; None if the file is not, byte for byte, one that this script writes."""
    if not os.path.lexists(record):
        return set()
    try:
        contents = b"" if record.is_symlink() else record.read_bytes()
        known = set(contents.decode("ascii").splitlines()[1:-1])
    except (OSError, ValueError):
        return None
    whole = all(re.fullmatch("[0-9a-f]{64}", line) for line in known) and contents == _record_text(known)
    return known if whole else None


def _write_record(record, known):
    descriptor, temporary = tempfile.mkstemp(prefix=".gws-gate-", dir=str(record.parent))
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(_record_text(known))
        os.replace(temporary, record)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def _copy_atomic(source, destination):
    descriptor, temporary = tempfile.mkstemp(prefix=".gws-gate-", dir=str(destination.parent))
    os.close(descriptor)
    try:
        if source.is_symlink():
            os.unlink(temporary)
            os.symlink(os.readlink(source), temporary)
        else:
            shutil.copyfile(source, temporary)
            os.chmod(temporary, 0o755)
        os.replace(temporary, destination)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def _is_current(source, destination):
    try:
        return not destination.is_symlink() and destination.read_bytes() == source.read_bytes()
    except OSError:
        return False


def _version(program):
    """What this very file answers to --version, a call that reads nothing and changes nothing; None if it does not run."""
    try:
        result = subprocess.run([str(program), "--version"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _problem(installed, answer):
    """Why the launcher in place does not do its work, or None."""
    if not os.access(installed, os.X_OK):
        return "it cannot be started: the file is not executable"
    if _version(installed) != answer:
        return "gws --version does not give the same answer through it as without it"
    return None


def _put_back(installed, original, copies, record, known):
    """Bring the folder back to the original gws alone. The record goes last, so that a stop on the way can be repaired."""
    if not _is_original(installed):  # else the launcher never got there, and there may be no kept original yet
        os.replace(original, installed)
    for path in [original] + [destination for _, destination in copies[:-1]]:
        if _fingerprint(path) in known:
            path.unlink()
    record.unlink(missing_ok=True)


def _fail(message):
    print(message, file=sys.stderr)
    return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", required=True, type=Path, help="the folder that holds the gws command, as a full path")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit code 0 only if the launcher of this checkout is in place and works")
    mode.add_argument("--uninstall", action="store_true", help="put the original gws back")
    options = parser.parse_args(argv)
    installed = options.dir / "gws"
    original = installed.with_name(ORIGINAL_NAME)
    if not options.dir.is_absolute() or not os.path.lexists(installed):
        return _fail(f"{options.dir} is not the full path of a folder that holds gws. Nothing was changed.")
    # The launcher comes last: until it is in place, the command starts what it started before.
    copies = [(LIBRARY / name, installed.with_name(name)) for name in LIBRARY_NAMES] + [(SOURCE, installed)]
    present = _is_launcher(installed)
    program = original if present else installed
    if not _is_original(program):
        return _fail((f"The launcher is installed at {installed}, but the original gws beside it is missing. Install gws again with npm, "
                      "then run this script again." if present else f"{installed} is not the gws program that npm installs.")
                     + " Nothing was changed.")
    record = installed.with_name(RECORD_NAME)
    if not present and (options.check or (options.uninstall and not os.path.lexists(record))):
        return _fail(f"The launcher is not installed at {installed}: never installed, or replaced by an npm update. Nothing was changed.")
    known = _read_record(record)
    ours = [original] + [destination for _, destination in (copies if present else copies[:-1])]
    foreign = [path.name for path in ours if os.path.lexists(path) and _fingerprint(path) not in (known or ())]
    if known is None:
        foreign.append(RECORD_NAME)
    if foreign:
        return _fail(f"{options.dir} holds {' and '.join(foreign)}, but not as this script wrote it: put there or changed by someone else. "
                     "Move it away first; if it is gws itself, then install gws again with npm. Nothing was changed.")
    if options.uninstall:
        _put_back(installed, original, copies, record, known)
        print(f"The original gws is back at {installed}.")
        return 0
    answer = _version(program)
    if answer is None:
        return _fail(f"The original gws at {program} does not answer to --version. Repair it first. Nothing was changed.")
    if options.check:
        outdated = [destination.name for source, destination in copies if not _is_current(source, destination)]
        problem = f"it is not the one of this checkout ({', '.join(outdated)})" if outdated else _problem(installed, answer)
        if problem:
            return _fail(f"The launcher at {installed} is not in order: {problem}. Run this script without --check.")
        print(f"The launcher of this checkout is installed at {installed} and works.")
        return 0
    try:
        # Recorded before they are written: a stop at any point leaves only files that are known as ours.
        known |= {_fingerprint(source) for source, _ in copies} | {_fingerprint(program)}
        _write_record(record, known)
        if not present:
            _copy_atomic(installed, original)
        for source, destination in copies:
            _copy_atomic(source, destination)
        problem = _problem(installed, answer)
    except (OSError, KeyboardInterrupt) as exc:
        problem = f"the installation stopped ({type(exc).__name__}: {exc})"
    if problem:
        _put_back(installed, original, copies, record, known)
        state = "is back and works" if _version(installed) == answer else "is back but does not answer: install gws again with npm"
        return _fail(f"The launcher was not installed: {problem}. The original gws {state}. No launcher guards Gmail calls now.")
    print(f"The launcher of this checkout is installed at {installed} and works.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as exc:
        print(f"The launcher could not be installed, checked or removed: {exc}", file=sys.stderr)
        sys.exit(1)
