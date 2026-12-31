"""Which files in a folder of others did the installer of the gws launcher write? And how it writes them.

The installer works beside programs of npm and of others. It may overwrite or
delete a file only if the record in that folder holds the fingerprint of the
file's present contents. No name and no neighbouring file counts as proof, and
what cannot be read is not ours.

A file is written under one temporary name and then moved into place, so its own
name always leads to a whole file. A failure removes the temporary file. A kill
cannot, and what it leaves is not judged here: `stopped_write` finds it, and
whoever runs the installer looks at it and deletes it.
"""
import hashlib
import os
import re
import stat

RECORD_NAME = "gws.ateles-installed"
RECORD_HEAD = "Written by execution/scripts/install_gws_gate.py. Fingerprints of the files that it put into this folder:"
TEMPORARY_NAME = ".gws-gate-part"


def is_there(path):
    """Whether anything stands at this path, also a link that leads nowhere. False only if it is certain that nothing does."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def contents(path):
    """Of a link its target as text, of a file its bytes; None for anything else and for what cannot be read."""
    try:
        kind = os.lstat(path).st_mode
        if stat.S_ISLNK(kind):
            return os.readlink(path)
        return path.read_bytes() if stat.S_ISREG(kind) else None
    except OSError:
        return None


def fingerprint(what):
    """The fingerprint of what `contents` returns; a link and a file never have the same one."""
    if what is None:
        return None
    return hashlib.sha256(b"link " + os.fsencode(what) if isinstance(what, str) else b"file " + what).hexdigest()


def _record_text(known):
    """The heading, the fingerprints in order, and a last line that closes them: the fingerprint of all lines above it."""
    lines = "\n".join([RECORD_HEAD, *sorted(known)]) + "\n"
    return (lines + "end " + hashlib.sha256(lines.encode()).hexdigest() + "\n").encode()


def read_record(folder):
    """The fingerprints in the record of this folder; an empty set without a record.

    None if there is, or may be, something under that name that cannot be read, or that is
    not, byte for byte, a record that `write_record` writes.
    """
    record = folder / RECORD_NAME
    if not is_there(record):
        return set()
    text = contents(record)
    if not isinstance(text, bytes):
        return None
    try:
        known = set(text.decode("ascii").splitlines()[1:-1])
    except ValueError:
        return None
    whole = known and all(re.fullmatch("[0-9a-f]{64}", line) for line in known) and text == _record_text(known)
    return known if whole else None


def write_record(folder, known):
    """Record these fingerprints. Done before the files are written, so that a stop at any point leaves none unrecorded."""
    known = set(known)  # once: the same mark twice is one line, and an iterator can be read only once
    if not known or not all(re.fullmatch("[0-9a-f]{64}", mark) for mark in known):
        raise ValueError("a record lists fingerprints, and at least one")
    put(folder / RECORD_NAME, _record_text(known), 0o600)


def put(destination, what, mode=0o755):
    """Put this text as a link, or these bytes as a file, into place in one step, or change nothing.

    Something that is already there under the temporary name is an error and stays as it is.
    """
    temporary = destination.with_name(TEMPORARY_NAME)
    if isinstance(what, str):
        os.symlink(what, temporary)
    else:
        handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        if not isinstance(what, str):
            with os.fdopen(handle, "wb") as stream:
                stream.write(what)
            os.chmod(temporary, mode)
        os.replace(temporary, destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def stopped_write(folder):
    """What stands under the temporary name in this folder, because a run was killed or because someone put it there; or None.

    A path that cannot be looked at is returned too: nobody knows that it is free.
    """
    temporary = folder / TEMPORARY_NAME
    return temporary if is_there(temporary) else None
