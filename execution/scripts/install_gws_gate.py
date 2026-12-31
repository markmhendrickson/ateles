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

A file is written under a temporary name and then moved into place. What a kill
leaves under such a name is recognized by the next run and removed: the name holds
a fingerprint that is in the record, or the file is the beginning of a record.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().with_name("gws_gate.py")
LIBRARY = Path(__file__).resolve().parents[2] / "lib"
LIBRARY_NAMES = ("gmail_calls.py", "gmail_approval.py", "gmail_call_check.py")
ORIGINAL_NAME = "gws.ateles-original"
RECORD_NAME = "gws.ateles-installed"
RECORD_HEAD = "Written by execution/scripts/install_gws_gate.py. Fingerprints of the files that it put into this folder:"
TEMPORARY = ".gws-gate-"  # followed by the fingerprint of what is being written, or by "record"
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


def _contents(path):
    """Of a link its target as text, of a file its bytes; None for anything else and for what cannot be read."""
    try:
        return os.readlink(path) if path.is_symlink() else path.read_bytes()
    except OSError:
        return None


def _fingerprint(contents):
    if contents is None:
        return None
    return hashlib.sha256(b"link " + os.fsencode(contents) if isinstance(contents, str) else b"file " + contents).hexdigest()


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
    whole = known and all(re.fullmatch("[0-9a-f]{64}", line) for line in known) and contents == _record_text(known)
    return known if whole else None


def _is_begun_record(path):
    """Whether this is what a kill leaves of a record that is being written: the beginning of a record, or all of it.

    So a closing line counts only as far as it is right, and only after a fingerprint. One that is cut off is filled up
    to a possible one.
    """
    contents = _contents(path)
    try:
        lines = contents.decode("ascii").splitlines()[1:] if isinstance(contents, bytes) else None
    except ValueError:
        lines = None
    if lines is None:
        return False
    known = {line for line in lines if re.fullmatch("[0-9a-f]{64}", line)}
    cut = {line.ljust(64, "f") for line in lines if re.fullmatch("[0-9a-f]{1,63}", line)} or {"f" * 64}
    return any(_record_text(marks).startswith(contents) for marks in (known, known | cut) if marks)


def _leftovers(folder, known):
    """What a killed run left under a temporary name of ours. A file can be half written; a link is there whole or not at all."""
    begun = folder / (TEMPORARY + "record")
    named = [(mark, folder / (TEMPORARY + mark)) for mark in sorted(known)]
    return [begun] * _is_begun_record(begun) + [
        path for mark, path in named if (_fingerprint(_contents(path)) == mark if path.is_symlink() else path.is_file())]


def _write(destination, contents, mark, mode=0o755):
    """Put this text as a link, or these bytes as a file, into place in one step. Whoever calls removes what a failure leaves."""
    temporary = destination.with_name(TEMPORARY + mark)
    if isinstance(contents, str):
        os.symlink(contents, temporary)
    else:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(contents)
        os.chmod(temporary, mode)
    os.replace(temporary, destination)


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
        if _fingerprint(_contents(path)) in known:
            path.unlink()
    for path in _leftovers(installed.parent, known):
        path.unlink()
    record.unlink(missing_ok=True)


def _stopped_on_the_way_back(*where):
    """Bring the folder back to the original gws alone. Returns None, or what to say if that did not work to the end."""
    try:
        _put_back(*where)
    except (OSError, KeyboardInterrupt) as exc:
        return (f"Putting the original gws back stopped half way ({type(exc).__name__}: {exc}). It is unknown whether a launcher guards "
                "Gmail calls now. Repair the cause, then run this script again: with --uninstall to finish putting the original back, or "
                "without it to install the launcher. After that, --check says whether the launcher is in place.")
    return None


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
    sources = [LIBRARY / name for name in LIBRARY_NAMES] + [SOURCE]
    copies = [(_contents(path), installed.with_name(path.name)) for path in sources[:-1]] + [(_contents(SOURCE), installed)]
    present = _is_launcher(installed)
    program = original if present else installed
    if not _is_original(program):
        return _fail((f"The launcher is installed at {installed}, but the original gws beside it is missing. Install gws again with npm, "
                      "then run this script again." if present else f"{installed} is not the gws program that npm installs.")
                     + " Nothing was changed.")
    record = installed.with_name(RECORD_NAME)
    begun = installed.with_name(TEMPORARY + "record")
    if not present and (options.check or (options.uninstall and not os.path.lexists(record) and not os.path.lexists(begun))):
        return _fail(f"The launcher is not installed at {installed}: never installed, or replaced by an npm update. Nothing was changed.")
    known = _read_record(record)
    ours = [original] + [destination for _, destination in (copies if present else copies[:-1])]
    foreign = [path.name for path in ours if os.path.lexists(path) and _fingerprint(_contents(path)) not in (known or ())]
    wanted = {_fingerprint(contents) for contents in [_contents(program), *(contents for contents, _ in copies)] if contents is not None}
    leftovers = _leftovers(options.dir, known or ())
    foreign += [path.name for path in [begun] + [begun.with_name(f"{TEMPORARY}{mark}") for mark in wanted]
                if os.path.lexists(path) and path not in leftovers]
    if known is None:
        foreign.append(RECORD_NAME)
    if foreign:
        return _fail(f"{options.dir} holds {' and '.join(foreign)}, but not as this script wrote it: put there or changed by someone else. "
                     "Move it away first; if it is gws itself, then install gws again with npm. Nothing was changed.")
    if options.uninstall:
        stopped = _stopped_on_the_way_back(installed, original, copies, record, known)
        if stopped:
            return _fail(stopped)
        print(f"The original gws is back at {installed}.")
        return 0
    answer = _version(program)
    if answer is None:
        return _fail(f"The original gws at {program} does not answer to --version. Repair it first. Nothing was changed.")
    outdated = [destination.name for contents, destination in copies if contents is None or _contents(destination) != contents]
    behind = ", ".join(path.name for path in leftovers)
    problem = (f"it is not the one of this checkout ({', '.join(outdated)})" if outdated
               else f"a run that was stopped left {behind} behind" if leftovers else _problem(installed, answer))
    if options.check and problem:
        return _fail(f"The launcher at {installed} is not in order: {problem}. Run this script without --check.")
    if not problem:
        print(f"The launcher of this checkout is installed at {installed} and works.")
        return 0
    missing = [str(path) for path, (contents, _) in zip(sources, copies) if contents is None]
    if missing:
        return _fail(f"This checkout is not complete: {' and '.join(missing)} cannot be read. Nothing was changed.")
    known |= wanted
    try:
        for path in leftovers:
            path.unlink()
        # Recorded before they are written: a stop at any point leaves only files that are known as ours.
        _write(record, _record_text(known), "record", 0o600)
        if not present:
            _write(original, _contents(installed), _fingerprint(_contents(installed)))
        for contents, destination in copies:
            _write(destination, contents, _fingerprint(contents))
        problem = _problem(installed, answer)
    except (OSError, KeyboardInterrupt) as exc:
        problem = f"the installation stopped ({type(exc).__name__}: {exc})"
    if problem:
        stopped = _stopped_on_the_way_back(installed, original, copies, record, known)
        if stopped:
            return _fail(f"The launcher was not installed: {problem}. {stopped}")
        state = "is back and works" if _version(installed) == answer else "is back but does not answer: install gws again with npm"
        return _fail(f"The launcher was not installed: {problem}. The original gws {state}. No launcher guards Gmail calls now.")
    print(f"The launcher of this checkout is installed at {installed} and works.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as exc:
        print(f"This script stopped ({type(exc).__name__}: {exc}). It is unknown whether a launcher guards Gmail calls now: "
              "run it again with --check.", file=sys.stderr)
        sys.exit(1)
