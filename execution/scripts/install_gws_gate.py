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
exception is npm's own link gws, which is kept as gws.ateles-original. This is
asked at the start and again right before each change, also on the way back: what
someone else put there in the meantime stays.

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
NPM = f"install gws again with `npm install -g {PACKAGE}`"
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


class ChangedMeanwhile(OSError):
    """Something else wrote or removed this file while this script ran."""

    def __init__(self, path):
        super().__init__(f"{path.name} was changed or removed by something else while this script ran")
        self.name = path.name


def _fresh_gws(folder, *others):
    """Steps to a gws that works, from any state. First away with what is there: npm does not write over what is not its own."""
    there = [name for name in dict.fromkeys([*others, "gws"]) if is_there(folder / name)]
    return f"Move {' and '.join(there)} away, {NPM}" if there else NPM.capitalize()


def _afresh(folder, *others):
    return f"{_fresh_gws(folder, *others)}, then run this script again in the same way. After that, --check says whether the launcher is in place."


def _ours(path, known):
    return fingerprint(contents(path)) in known


def _write(destination, what, known):
    """Put this into place, but only where nothing stands or what this script wrote."""
    if is_there(destination) and not _ours(destination, known):
        raise ChangedMeanwhile(destination)
    put(destination, what)


def _outdated(copies):
    return [destination.name for source, destination in copies if source is None or contents(destination) != source]


def _problem(installed, answer, copies):
    """Why the launcher in place does not do its work, or None."""
    if not os.access(installed, os.X_OK):
        return "it cannot be started: the file is not executable"
    if _version(installed) != answer:
        return "gws --version does not give the same answer through it as without it"
    changed = _outdated(copies)
    return f"{' and '.join(changed)} changed while the launcher was tried" if changed else None


def _put_back(installed, original, copies, known):
    """Bring the folder back to the original gws alone. The record goes last, so that a stop on the way can be repaired.

    Returns the names of files that are not ours any more and were left alone.
    """
    if not _is_original(installed):  # else the launcher never got there, and there may be no kept original yet
        if is_there(installed) and not _ours(installed, known):
            raise ChangedMeanwhile(installed)
        if not _ours(original, known):
            raise ChangedMeanwhile(original)
        os.replace(original, installed)
    left = []
    for path in [original] + [destination for _, destination in copies[:-1]]:
        if _ours(path, known):
            path.unlink()
        elif is_there(path):
            left.append(path.name)
    record = installed.with_name(RECORD_NAME)
    if (read_record(installed.parent) or {None}) <= known:
        record.unlink()
    elif is_there(record):
        left.append(record.name)
    return left


def _way_back(installed, original, copies, known, uninstall=False):
    """Bring the folder back to the original gws alone. Returns whether nothing is left to do for a person, and what to say."""
    folder, done = installed.parent, False
    try:
        left = _put_back(installed, original, copies, known)
    except ChangedMeanwhile as exc:
        said = f"The original gws was not put back: {exc}. It is unknown whether a launcher guards Gmail calls now. {_afresh(folder, exc.name)}"
    except (OSError, KeyboardInterrupt) as exc:
        said = (f"Putting the original gws back stopped half way ({type(exc).__name__}: {exc}). It is unknown whether a launcher guards "
                "Gmail calls now. Repair the cause, then run this script again: with --uninstall to finish putting the original back, or "
                "without it to install the launcher. After that, --check says whether the launcher is in place.")
    else:
        works, names = _version(installed) is not None, " and ".join(left)
        done = works and not left
        said = f"The original gws is back {'and works' if works else 'but does not answer to --version'}. No launcher guards Gmail calls now."
        if left:
            said += f" {names} changed while this script ran and was left alone."
        if not works:
            said += " " + (f"{_fresh_gws(folder, *left)}. Then `gws --version` says whether it works." if uninstall else _afresh(folder, *left))
        elif left:
            said += f" Move {names} away before the next run."
    begun = stopped_write(folder)
    return done and not begun, said + (f" {begun} is left behind: delete it before the next run." if begun else "")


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
    npm_folder = "the folder where npm puts its commands"
    if not options.dir.is_absolute() or not options.dir.is_dir():
        return _fail(f"{options.dir} is not the full path of a folder. Give {npm_folder} with --dir. Nothing was changed.")
    begun = stopped_write(options.dir)  # asked before anything else about the folder, so that every mode names it in every state
    if begun and not os.path.lexists(begun):
        return _fail(f"It cannot be seen whether {begun} is there. Repair the access to the folder, then run this script again. Nothing was changed.")
    if begun:
        return _fail(f"{begun} is in the way. A run of this script that was stopped in the middle of a write leaves such a file; gws does not "
                     "use it. Look at it, delete it, then run this script again. Nothing was changed.")
    if not is_there(installed):
        return _fail(f"{options.dir} holds no gws. Nothing was changed. If it is not {npm_folder}, give that one with --dir. If it is: "
                     + _afresh(options.dir))
    # The launcher comes last: until it is in place, the command starts what it started before.
    sources = [LIBRARY / name for name in LIBRARY_NAMES] + [SOURCE]
    copies = [(contents(path), installed.with_name(path.name)) for path in sources[:-1]] + [(contents(SOURCE), installed)]
    present = _is_launcher(installed)
    program = original if present else installed
    link = contents(program)  # read before it is judged and tried: what comes later is not the original
    if not _is_original(program):
        return _fail((f"The launcher is installed at {installed}, but the original gws, {original}, is missing or cannot "
                      "be read." if present else f"{installed} is not the gws program that npm installs, or it cannot be read. This script works "
                      f"only with that one. If {options.dir} is not {npm_folder}, give that one with --dir. If it is:") + " " + _afresh(options.dir)
                     + " Nothing was changed.")
    known = read_record(options.dir)
    ours = [original] + [destination for _, destination in (copies if present else copies[:-1])]
    foreign = [path.name for path in ours if is_there(path) and fingerprint(contents(path)) not in (known or ())]
    if known is None:
        foreign.append(RECORD_NAME)
    if foreign:
        others = [name for name in foreign if name != "gws"]
        # Without the original that it starts, a launcher is of no use, so then both have to go.
        afresh = "gws" in foreign or (present and ORIGINAL_NAME in foreign)
        return _fail(f"{options.dir} holds files that are not as this script wrote them, or that cannot be read. Nothing was changed. "
                     + (_afresh(options.dir, *others) if afresh else f"Move {' and '.join(others)} away, then run this script again."))
    if not present and (options.check or (options.uninstall and not known)):
        return _fail(f"The launcher is not installed at {installed}: never installed, or replaced by an npm update. Nothing was changed."
                     + (" To install it, run this script without --check." if options.check else ""))
    if options.uninstall:
        done, said = _way_back(installed, original, copies, known, uninstall=True)
        if not done:
            return _fail(said)
        print(said)
        return 0
    answer = _version(program)
    if answer is None:
        return _fail(f"The original gws at {program} does not answer to --version. Nothing was changed. {_afresh(options.dir)}")
    missing = [str(path) for path, (source, _) in zip(sources, copies) if source is None]
    if missing:
        return _fail(f"This checkout is not complete: {' and '.join(missing)} cannot be read. Nothing was changed. "
                     "Use a complete checkout.")
    outdated = _outdated(copies)
    problem = f"it is not the one of this checkout ({', '.join(outdated)})" if outdated else _problem(installed, answer, copies)
    if options.check and problem:
        return _fail(f"The launcher at {installed} is not in order: {problem}. Run this script without --check.")
    if not problem:
        print(f"The launcher of this checkout is installed at {installed} and works.")
        return 0
    before = known
    known = before | {fingerprint(link), *(fingerprint(source) for source, _ in copies)}
    try:
        # Recorded before they are written: a stop at any point leaves only files that are known as ours.
        if read_record(options.dir) != before:
            raise ChangedMeanwhile(installed.with_name(RECORD_NAME))
        write_record(options.dir, known)
        if not present:
            _write(original, link, known)
        for source, destination in copies:
            _write(destination, source, known)
        problem = _problem(installed, answer, copies)
    except (OSError, KeyboardInterrupt) as exc:
        problem = f"the installation stopped ({type(exc).__name__}: {exc})"
    if problem:
        done, said = _way_back(installed, original, copies, known)
        return _fail(f"The launcher was not installed: {problem}. {said}" + (" Repair the cause, then run this script again." if done else ""))
    print(f"The launcher of this checkout is installed at {installed} and works.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as exc:
        print(f"This script stopped ({type(exc).__name__}: {exc}). It is unknown whether a launcher guards Gmail calls now: "
              "run it again with --check.", file=sys.stderr)
        sys.exit(1)
