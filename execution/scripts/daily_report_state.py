"""The daily report's run records and the private folder that holds them.

One record per day. `reserve` creates it before the report command starts and
refuses a day that already has one; `finish` replaces it with the outcome. Both
return only when the file and its folder entry are on the disk, so a host crash
cannot lose a reservation and let the command run twice on one day. A crash
after `reserve` leaves the unfinished record, and the day stays closed.
"""

import fcntl
import json
import os
import stat
from pathlib import Path

STATE_SETTING = "ATELES_DAILY_REPORT_STATE_DIR"


class UntrustedStateFolder(ValueError):
    """The configured folder cannot hold delivery evidence; the text says why."""


def _sync(descriptor: int) -> None:
    """Write through to the disk. On macOS only F_FULLFSYNC does that, and not every volume has it."""
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(descriptor, full)
            return
        except OSError:
            pass
    os.fsync(descriptor)


def _sync_folder(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _sync(descriptor)
    finally:
        os.close(descriptor)


def _write_new(path: Path, record: dict) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(record, handle)
        handle.flush()
        _sync(handle.fileno())


def reserve(path: Path, record: dict) -> None:
    """Create the day's record. FileExistsError: the day has one already."""
    _write_new(path, record)
    _sync_folder(path.parent)


def finish(path: Path, record: dict) -> None:
    """Replace the day's record; if that fails, the reserved one or the new one stands, never a part."""
    temporary = path.with_suffix(".json.tmp")
    temporary.unlink(missing_ok=True)
    _write_new(temporary, record)
    os.replace(temporary, path)
    _sync_folder(path.parent)


def state_folder(environ, create: bool = False) -> Path:
    """Return the folder, or raise UntrustedStateFolder with the reason.

    What stands in this folder counts as evidence, so no other user may be able
    to write there: it belongs to this user and is closed to everybody else, and
    no folder above it can be renamed or replaced by another user.
    """
    value = environ.get(STATE_SETTING, "").strip()
    if not value:
        raise UntrustedStateFolder(f"{STATE_SETTING} is missing")
    folder = Path(value).expanduser()
    if not folder.is_absolute():
        raise UntrustedStateFolder(f"{STATE_SETTING} is not an absolute path")
    folder = folder.resolve()
    if create and not folder.exists():
        missing = [folder, *(parent for parent in folder.parents if not parent.exists())]
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in missing:
            _sync_folder(path.parent)
    info = folder.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise UntrustedStateFolder(f"{STATE_SETTING} is not a folder")
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise UntrustedStateFolder(f"{STATE_SETTING} is not private: it must belong to this user and have mode 700")
    for parent in folder.parents:
        info = parent.stat()
        open_to_others = info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
        if info.st_uid not in (0, os.geteuid()) or open_to_others:
            raise UntrustedStateFolder(f"{STATE_SETTING} lies in a folder that another user can change")
    return folder
