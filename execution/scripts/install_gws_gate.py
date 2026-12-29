#!/usr/bin/env python3
"""Install, check, or remove the local gws launcher without running gws."""
import argparse
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).with_name("gws_gate.py")
LIBRARY = Path(__file__).resolve().parents[2] / "lib" / "gmail_gate.py"
ORIGINAL_NAME = "gws.ateles-original"
LIBRARY_NAME = "gmail_gate.py"


def _launcher(path):
    try:
        return path.is_file() and not path.is_symlink() and b"guarded Gmail calls consume" in path.read_bytes()[:300]
    except OSError:
        return False


def _original(path):
    if path.is_symlink():
        return "node_modules" in os.readlink(path) and path.resolve().is_file()
    try:
        with path.open("rb") as stream:
            head = stream.read(256)
        return path.is_file() and (head.startswith(b"#!/usr/bin/env node") or
                                   (head.startswith(b"#!/bin/sh") and b"node" in head))
    except OSError:
        return False


def _copy_atomic(source, destination):
    descriptor, temporary = tempfile.mkstemp(prefix=".gws-gate-", dir=str(destination.parent))
    os.close(descriptor)
    try:
        if source.is_symlink():
            os.unlink(temporary)
            os.symlink(os.readlink(source), temporary)
        else:
            shutil.copy2(source, temporary)
            os.chmod(temporary, os.stat(temporary).st_mode | stat.S_IXUSR)
        os.replace(temporary, destination)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--uninstall", action="store_true")
    options = parser.parse_args(argv)
    found = shutil.which("gws")
    if not found:
        print("gws is not on PATH", file=sys.stderr)
        return 1
    installed = Path(found)
    original = installed.with_name(ORIGINAL_NAME)
    library = installed.with_name(LIBRARY_NAME)
    if options.check:
        if _launcher(installed) and _original(original) and library.is_file():
            print("gws gate installed")
            return 0
        print("gws gate is absent or was replaced by an npm update", file=sys.stderr)
        return 1
    if options.uninstall:
        if not (_launcher(installed) and _original(original)):
            print("gws gate is not installed", file=sys.stderr)
            return 1
        os.replace(original, installed)
        library.unlink(missing_ok=True)
        return 0
    if _launcher(installed):
        if _original(original) and library.is_file():
            return 0
        print("installed launcher has no recognized original", file=sys.stderr)
        return 1
    if not _original(installed):
        print("unrecognized gws installation; no change made", file=sys.stderr)
        return 1
    # Stage beside gws while the original still runs. Only the final replace
    # switches the command name; an interruption before that is recoverable.
    _copy_atomic(installed, original)
    _copy_atomic(LIBRARY, library)
    _copy_atomic(SOURCE, installed)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as exc:
        print(f"gws gate installation failed: {exc}", file=sys.stderr)
        sys.exit(1)
