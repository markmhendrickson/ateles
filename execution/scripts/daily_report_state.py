"""The daily report's run records.

One record per day, with two states:

- reserved: `started_at` is a time with a zone and `delivery_marker` a path;
  `ended_at`, `exit_code` and `delivered` are null. `reserve` creates it before
  the report command starts and refuses a day that has a record.
- finished: `ended_at` is a time with a zone and `exit_code` a whole number;
  `delivered` is true, false, or null when that is not known. Only `finish`
  makes it, and only from the very record that the same run reserved.

Other values are refused before anything is written. The order of the two times
is left to the reader: a clock that was set back must not cost the outcome.

`reserve` and `finish` return only when the file and its folder entry are on the disk
and the file, read back, holds exactly the record. So a host crash cannot lose a
reservation and let the command run twice on one day. A disk that cannot promise
that is an error. A crash after `reserve` leaves the reserved record, and the day
stays closed.

A saved record is compared byte for byte with what this module writes, never by
its parsed values: a damaged file can still parse to the right ones.
`read` holds a reader to the same: it gives a record only as this module writes
it, from a file that no other user can have written.
"""

import json
import os
import stat
from datetime import datetime
from pathlib import Path

from execution.scripts import daily_report_folder as disk


FIELDS = {"started_at", "ended_at", "exit_code", "delivery_marker", "delivered"}
LARGEST = 65536  # bytes; a longer file is refused, a record is a few hundred


class RecordError(ValueError):
    """The day's record is not the one that this run reserved, cannot be read, or would get a wrong value."""


def _bytes(record: dict) -> bytes:
    return json.dumps(record, sort_keys=True).encode()


def _holds(path: Path, record: dict) -> bool:
    """Whether the file holds exactly this record."""
    expected = _bytes(record)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("not a regular file")
            with open(descriptor, "rb", closefd=False) as handle:
                return handle.read(len(expected) + 1) == expected
        finally:
            os.close(descriptor)
    except (OSError, ValueError) as exc:
        raise RecordError("the day's record is missing or cannot be read") from exc


def _confirm(path: Path, record: dict) -> None:
    if not _holds(path, record):
        raise RecordError("the record on the disk is not the one that was written")


def _write_new(path: Path, record: dict) -> None:
    with path.open("xb") as handle:
        handle.write(_bytes(record))
        handle.flush()
        disk.write_through(handle.fileno())
    _confirm(path, record)


def _is_time(value) -> bool:
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except (TypeError, ValueError):
        return False


def _is_outcome(ended_at, exit_code, delivered) -> bool:
    return _is_time(ended_at) and type(exit_code) is int and (delivered is None or isinstance(delivered, bool))


def _is_finished(record) -> bool:
    return (isinstance(record, dict) and set(record) == FIELDS
            and _is_outcome(record["ended_at"], record["exit_code"], record["delivered"])
            and _is_reserved({**record, "ended_at": None, "exit_code": None, "delivered": None}))


def _is_reserved(record) -> bool:
    return (isinstance(record, dict) and set(record) == FIELDS
            and _is_time(record["started_at"])
            and isinstance(record["delivery_marker"], str) and os.path.isabs(record["delivery_marker"])
            and all(record[field] is None for field in ("ended_at", "exit_code", "delivered")))


def read(path: Path) -> dict:
    """Return the day's record, reserved or finished. RecordError says why there is none that can be trusted."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        raise RecordError("there is no run record") from exc
    except OSError as exc:  # a link too: O_NOFOLLOW
        raise RecordError("the run record cannot be opened as a file of its own") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise RecordError("the run record is not a regular file")
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise RecordError("another user could have written the run record")
        with open(descriptor, "rb", closefd=False) as handle:
            content = handle.read(LARGEST + 1)
        if len(content) > LARGEST:
            raise RecordError("the run record is too long, so it is damaged")
        record = json.loads(content)
        if not (_is_reserved(record) or _is_finished(record)) or _bytes(record) != content:
            raise RecordError("the run record is damaged")
    except RecordError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise RecordError("the run record cannot be read") from exc
    finally:
        os.close(descriptor)
    return record


def reserve(path: Path, started_at: str, delivery_marker: str) -> dict:
    """Create the day's reserved record and return it. FileExistsError: the day has a record already.

    After any other error the command must not start. What was written stays and keeps the day closed.
    """
    record = {"started_at": started_at, "ended_at": None, "exit_code": None,
              "delivery_marker": delivery_marker, "delivered": None}
    if not _is_reserved(record):
        raise RecordError("a reserved record needs a start time with a zone and an absolute marker path")
    _write_new(path, record)
    disk.write_folder_through(path.parent)
    return record


def finish(path: Path, reserved: dict, *, ended_at: str, exit_code: int, delivered: bool | None) -> dict:
    """Replace the record that `reserve` returned with the finished one and return that.

    If it fails, the record before or the complete new one stands, never a part;
    which of the two is not known, so the reader looks at the file.
    """
    if not _is_outcome(ended_at, exit_code, delivered):
        raise RecordError("a finished record needs an end time with a zone, an exit code, and true, false or null")
    if not _is_reserved(reserved) or not _holds(path, reserved):
        raise RecordError("the day's record is not the one that this run reserved")
    record = {**reserved, "ended_at": ended_at, "exit_code": exit_code, "delivered": delivered}
    temporary = path.with_suffix(".json.tmp")
    temporary.unlink(missing_ok=True)
    _write_new(temporary, record)
    os.replace(temporary, path)
    disk.write_folder_through(path.parent)
    _confirm(path, record)
    return record
