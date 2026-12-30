"""The private folder that holds the daily report's evidence, and how a change in it reaches the disk.

What stands in the folder counts as evidence that a report ran and was delivered.
So no other user may be able to write there, and a folder made here is on the
disk itself before `state_folder` returns. A disk that cannot promise that is an
error, never a weaker promise.
"""

import fcntl
import os
import stat
from pathlib import Path

STATE_SETTING = "ATELES_DAILY_REPORT_STATE_DIR"


class UntrustedStateFolder(ValueError):
    """The configured folder cannot hold delivery evidence; the text says why."""


def write_through(descriptor: int) -> None:
    """Write through to the disk itself. On macOS fsync stops at the drive's cache; F_FULLFSYNC does not."""
    if hasattr(fcntl, "F_FULLFSYNC"):
        fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)
    else:
        os.fsync(descriptor)


def write_folder_through(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        write_through(descriptor)
    finally:
        os.close(descriptor)


def state_folder(environ, create: bool = False) -> Path:
    """Return the folder, or raise UntrustedStateFolder with the reason.

    It belongs to this user, who can read, write and enter it, it is closed to
    everybody else, and no folder above it can be renamed or replaced by another
    user.
    """
    value = environ.get(STATE_SETTING, "").strip()
    if not value:
        raise UntrustedStateFolder(f"{STATE_SETTING} is missing")
    folder = Path(value).expanduser()
    if not folder.is_absolute():
        raise UntrustedStateFolder(f"{STATE_SETTING} is not an absolute path")
    folder = folder.resolve()
    if create and not folder.exists():
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise UntrustedStateFolder(f"{STATE_SETTING} is not a folder")
    if info.st_uid != os.geteuid() or info.st_mode & 0o777 != 0o700:
        raise UntrustedStateFolder(f"{STATE_SETTING} is not private: it must belong to this user and have mode 700")
    for parent in folder.parents:
        info = parent.stat()
        open_to_others = info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
        if info.st_uid not in (0, os.geteuid()) or open_to_others:
            raise UntrustedStateFolder(f"{STATE_SETTING} lies in a folder that another user can change")
    if create:
        # Every time, not only for a new folder: an earlier run may have made it and failed here.
        for path in (folder, *folder.parents):
            if path.stat().st_uid == os.geteuid():
                write_folder_through(path.parent)
    return folder
