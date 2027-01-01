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

A run that is killed in the middle of a write leaves a file under a temporary
name. This script does not judge it: every run, also --check and --uninstall,
first stops and names it, until someone has looked at it and deleted it.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gws_gate_files import RECORD_NAME, contents, fingerprint, is_there, put, read_record, stopped_write, write_record  # noqa: E402

SOURCE = Path(__file__).resolve().with_name("gws_gate.py")
LIBRARY = Path(__file__).resolve().parents[2] / "lib"
LIBRARY_NAMES = ("gmail_calls.py", "gmail_approval.py", "gmail_call_check.py")
ORIGINAL_NAME = "gws.ateles-original"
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
        if fingerprint(contents(path)) in known:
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
    if not options.dir.is_absolute() or not is_there(installed):
        return _fail(f"{options.dir} is not the full path of a folder that holds gws. Nothing was changed.")
    begun = stopped_write(options.dir)
    if begun:
        return _fail(f"{begun} is in the way. A run of this script that was stopped in the middle of a write leaves such a file; gws does not "
                     "use it. Look at it, delete it, then run this script again. Nothing was changed.")
    # The launcher comes last: until it is in place, the command starts what it started before.
    sources = [LIBRARY / name for name in LIBRARY_NAMES] + [SOURCE]
    copies = [(contents(path), installed.with_name(path.name)) for path in sources[:-1]] + [(contents(SOURCE), installed)]
    present = _is_launcher(installed)
    program = original if present else installed
    if not _is_original(program):
        return _fail((f"The launcher is installed at {installed}, but the original gws, {original}, is missing or cannot "
                      "be read. Install gws again with npm, then run this script again." if present
                      else f"{installed} is not the gws program that npm installs, or it cannot be read.")
                     + " Nothing was changed.")
    record = installed.with_name(RECORD_NAME)
    known = read_record(options.dir)
    ours = [original] + [destination for _, destination in (copies if present else copies[:-1])]
    foreign = [path.name for path in ours if is_there(path) and fingerprint(contents(path)) not in (known or ())]
    if known is None:
        foreign.append(RECORD_NAME)
    if foreign:
        return _fail(f"{options.dir} holds {' and '.join(foreign)}, but not as this script wrote it, or it cannot be read. "
                     "Move it away first; if it is gws itself, then install gws again with npm. Nothing was changed.")
    if not present and (options.check or (options.uninstall and not known)):
        return _fail(f"The launcher is not installed at {installed}: never installed, or replaced by an npm update. Nothing was changed.")
    if options.uninstall:
        stopped = _stopped_on_the_way_back(installed, original, copies, record, known)
        if stopped:
            return _fail(stopped)
        print(f"The original gws is back at {installed}.")
        return 0
    answer = _version(program)
    if answer is None:
        return _fail(f"The original gws at {program} does not answer to --version. Repair it first. Nothing was changed.")
    outdated = [destination.name for source, destination in copies if source is None or contents(destination) != source]
    problem = f"it is not the one of this checkout ({', '.join(outdated)})" if outdated else _problem(installed, answer)
    if options.check and problem:
        return _fail(f"The launcher at {installed} is not in order: {problem}. Run this script without --check.")
    if not problem:
        print(f"The launcher of this checkout is installed at {installed} and works.")
        return 0
    missing = [str(path) for path, (source, _) in zip(sources, copies) if source is None]
    if missing:
        return _fail(f"This checkout is not complete: {' and '.join(missing)} cannot be read. Nothing was changed.")
    link = contents(program)
    known |= {fingerprint(link), *(fingerprint(source) for source, _ in copies)}
    try:
        # Recorded before they are written: a stop at any point leaves only files that are known as ours.
        write_record(options.dir, known)
        if not present:
            put(original, link)
        for source, destination in copies:
            put(destination, source)
        problem = _problem(installed, answer)
    except (OSError, KeyboardInterrupt) as exc:
        problem = f"the installation stopped ({type(exc).__name__}: {exc})"
    if problem:
        stopped = _stopped_on_the_way_back(installed, original, copies, record, known)
        if stopped:
            return _fail(f"The launcher was not installed: {problem}. {stopped}")
        state = "is back and works" if _version(installed) == answer else "is back but does not answer: install gws again with npm"
        left = f" {stopped_write(options.dir)} is left behind: delete it before the next run." if stopped_write(options.dir) else ""
        return _fail(f"The launcher was not installed: {problem}. The original gws {state}. No launcher guards Gmail calls now.{left}")
    print(f"The launcher of this checkout is installed at {installed} and works.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as exc:
        print(f"This script stopped ({type(exc).__name__}: {exc}). It is unknown whether a launcher guards Gmail calls now: "
              "run it again with --check.", file=sys.stderr)
        sys.exit(1)
