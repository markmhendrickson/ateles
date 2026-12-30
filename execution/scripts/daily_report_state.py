"""The private folder that holds the daily report's run records and markers."""

import os
import stat
from pathlib import Path

STATE_SETTING = "ATELES_DAILY_REPORT_STATE_DIR"


class UntrustedStateFolder(ValueError):
    """The configured folder cannot hold delivery evidence; the text says why."""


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
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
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
