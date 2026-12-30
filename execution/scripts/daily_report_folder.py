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


def _entry(path: Path, create: bool):
    """What stands at this path itself, never what a link leads to. Made private if missing and asked for."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        if not create:
            raise
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass  # another run was first; what it made is checked like any other
    return os.lstat(path)


def _check(folder: Path, create: bool) -> None:
    """Check every folder from the top down, so that no name already checked can be replaced later.

    A folder of root or of this user, in a checked folder that others cannot
    change, stays where it is. In a shared folder such as /tmp the sticky bit
    keeps others from moving it. So nothing is followed, or made, below a name
    that another user could replace.
    """
    for path in (*reversed(folder.parents), folder):
        info = _entry(path, create)
        if stat.S_ISLNK(info.st_mode):
            raise UntrustedStateFolder(f"{STATE_SETTING} leads through a link; set the path that the link leads to")
        if not stat.S_ISDIR(info.st_mode):
            raise UntrustedStateFolder(f"{STATE_SETTING} is not a folder, or lies below something that is not one")
        if path == folder:
            if info.st_uid != os.geteuid() or info.st_mode & 0o777 != 0o700:
                raise UntrustedStateFolder(
                    f"{STATE_SETTING} is not private: it must belong to this user and have mode 700")
        elif info.st_uid not in (0, os.geteuid()) or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
            raise UntrustedStateFolder(f"{STATE_SETTING} lies in a folder that another user can change")
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(info, os.fstat(descriptor)):
            raise UntrustedStateFolder(f"{STATE_SETTING} was replaced while it was checked")
    finally:
        os.close(descriptor)


def state_folder(environ, create: bool = False) -> Path:
    """Return the folder, or raise UntrustedStateFolder with the reason.

    It belongs to this user, who can read, write and enter it, it is closed to
    everybody else, and no folder above it can be renamed or replaced by another
    user. A path through a link, and a folder that is missing, cannot be made or
    cannot be read, are refused in the same way. Only a failed write to the disk
    is an OSError.
    """
    value = environ.get(STATE_SETTING, "").strip()
    if not value:
        raise UntrustedStateFolder(f"{STATE_SETTING} is missing")
    try:
        folder = Path(value).expanduser()
    except RuntimeError as exc:
        raise UntrustedStateFolder(f"{STATE_SETTING} starts with a home folder that is not known") from exc
    if not folder.is_absolute():
        raise UntrustedStateFolder(f"{STATE_SETTING} is not an absolute path")
    folder = Path(os.path.normpath(folder))
    changed: list[int] = []  # the open folders in which a name may be new
    try:
        try:
            _check(folder, create)
            if create:
                # Every time, not only for a new folder: an earlier run may have made it and failed below.
                for path in (folder, *folder.parents):
                    if os.lstat(path).st_uid == os.geteuid():
                        changed.append(os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY))
        except UntrustedStateFolder:
            raise
        except FileNotFoundError as exc:
            raise UntrustedStateFolder(f"{STATE_SETTING} leads to a folder that does not exist") from exc
        except (OSError, ValueError) as exc:  # ValueError: a name that no folder can have
            raise UntrustedStateFolder(f"{STATE_SETTING} leads to a folder that cannot be made or read") from exc
        for descriptor in changed:
            write_through(descriptor)
    finally:
        for descriptor in changed:
            os.close(descriptor)
    return folder
