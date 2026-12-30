"""The daily report's run records and the private folder that holds them.

One record per day, with two states:

- reserved: `started_at` is a time with a zone and `delivery_marker` a path;
  `ended_at`, `exit_code` and `delivered` are null. `reserve` creates it before
  the report command starts and refuses a day that has a record.
- finished: `ended_at` is a time with a zone and `exit_code` a whole number;
  `delivered` is true, false, or null when that is not known. Only `finish`
  makes it, and only from the very record that the same run reserved.

Other values are refused before anything is written. The order of the two times
is left to the reader: a clock that was set back must not cost the outcome.

Both functions return only when the file and its folder entry are on the disk,
so a host crash cannot lose a reservation and let the command run twice on one
day. A disk that cannot promise that is an error. A crash after `reserve` leaves
the reserved record, and the day stays closed.
"""

import fcntl
import json
import os
import stat
from datetime import datetime
from pathlib import Path

STATE_SETTING = "ATELES_DAILY_REPORT_STATE_DIR"


class UntrustedStateFolder(ValueError):
    """The configured folder cannot hold delivery evidence; the text says why."""


class RecordError(ValueError):
    """The day's record is not the one that this run reserved, cannot be read, or would get a wrong value."""


def _sync(descriptor: int) -> None:
    """Write through to the disk itself. On macOS fsync stops at the drive's cache; F_FULLFSYNC does not."""
    if hasattr(fcntl, "F_FULLFSYNC"):
        fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)
    else:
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


def _read(path: Path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("not a regular file")
            with open(descriptor, encoding="utf-8", closefd=False) as handle:
                return json.load(handle)
        finally:
            os.close(descriptor)
    except (OSError, ValueError, RecursionError) as exc:
        raise RecordError("the day's record is missing or cannot be read") from exc


def _is_time(value) -> bool:
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except (TypeError, ValueError):
        return False


def _is_reserved(record) -> bool:
    return (isinstance(record, dict)
            and set(record) == {"started_at", "ended_at", "exit_code", "delivery_marker", "delivered"}
            and _is_time(record["started_at"])
            and isinstance(record["delivery_marker"], str) and os.path.isabs(record["delivery_marker"])
            and all(record[field] is None for field in ("ended_at", "exit_code", "delivered")))


def reserve(path: Path, started_at: str, delivery_marker: str) -> dict:
    """Create the day's reserved record and return it. FileExistsError: the day has a record already."""
    record = {"started_at": started_at, "ended_at": None, "exit_code": None,
              "delivery_marker": delivery_marker, "delivered": None}
    if not _is_reserved(record):
        raise RecordError("a reserved record needs a start time with a zone and an absolute marker path")
    _write_new(path, record)
    _sync_folder(path.parent)
    return record


def finish(path: Path, reserved: dict, *, ended_at: str, exit_code: int, delivered: bool | None) -> dict:
    """Replace the record that `reserve` returned with the finished one and return that.

    If it fails, the record before or the complete new one stands, never a part.
    """
    if not _is_time(ended_at) or type(exit_code) is not int or not (delivered is None or isinstance(delivered, bool)):
        raise RecordError("a finished record needs an end time with a zone, an exit code, and true, false or null")
    if not _is_reserved(reserved) or _read(path) != reserved:
        raise RecordError("the day's record is not the one that this run reserved")
    record = {**reserved, "ended_at": ended_at, "exit_code": exit_code, "delivered": delivered}
    temporary = path.with_suffix(".json.tmp")
    temporary.unlink(missing_ok=True)
    _write_new(temporary, record)
    os.replace(temporary, path)
    _sync_folder(path.parent)
    return record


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
    if create:
        # Every time, not only for a new folder: an earlier run may have made it and failed here.
        for path in (folder, *folder.parents):
            if path.stat().st_uid == os.geteuid():
                _sync_folder(path.parent)
    return folder
