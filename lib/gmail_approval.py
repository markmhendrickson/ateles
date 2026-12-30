"""The approval record behind the Gmail launcher: one approval gives one call, for at most ten minutes.

A session has one file, and whether its call was used stands in that file. It is
read and changed only while the lock is held, so an approval that was closed or
replaced can give no call afterwards.

The record is deliberately not a secret: it prevents a mistake, not a deliberate
bypass, and a process of the same user can write one. The ten minutes are read
from the system clock. This module uses only the Python 3.9 standard library.
"""
import fcntl
import hashlib
import json
import os
import secrets
import shutil
import stat
import time
from contextlib import contextmanager
from pathlib import Path

MAX_AGE = 600
CLOCK_STEP = 5  # a clock corrected by some seconds does not end or damage an approval
ANY_ACTION = "any action"  # for a command that does not show which call it makes, such as a script


class DamagedApprovalError(ValueError):
    """The approval record of this session cannot be trusted."""


class ApprovalOpen(ValueError):
    """No new approval for this session before ends_at, or before a close by hand."""

    def __init__(self, ends_at, damaged=False):
        self.ends_at = ends_at
        self.damaged = damaged
        super().__init__("the approval record of this session is damaged" if damaged
                         else "another approved command of this session is still running")


def state_dir():
    return Path.home() / ".local" / "state" / "ateles" / "gmail-gate"


def _is_id(value):
    return isinstance(value, str) and bool(value)


def _is_open(moment):
    """Whether what was written at this moment still stands in the way of a new approval."""
    return -CLOCK_STEP <= time.time() - moment <= MAX_AGE


def _gives_call(moment):
    """Within the ten minutes. A moment in the future gives no age, so it gives no call."""
    return 0 <= time.time() - moment <= MAX_AGE


def _usable(folder):
    return folder.is_dir() and not folder.is_symlink()


def _path(folder, session_id):
    return folder / ("approval-" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32])


@contextmanager
def _locked(folder):
    """Let one step run at a time; the lock ends with the process."""
    with open(folder / "lock", "a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _read(path, session_id):
    try:
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise DamagedApprovalError("wrong approval record type or mode")
        with path.open(encoding="utf-8") as stream:
            record = json.load(stream)
    except FileNotFoundError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise DamagedApprovalError("unreadable approval record") from exc
    if (not isinstance(record, dict) or type(record.get("time")) not in (int, float)
            or not 0 <= record["time"] <= time.time() + CLOCK_STEP
            or record.get("session_id") != session_id
            or not _is_id(record.get("tool_use_id"))
            or not isinstance(record.get("actions"), list) or not record["actions"]
            or not all(_is_id(action) for action in record["actions"])
            or not isinstance(record.get("used"), bool)):
        raise DamagedApprovalError("invalid approval record")
    return record


def _write(path, record):
    """Replace the record in one step, so that nobody reads half of it."""
    temporary = path.with_name("new-" + secrets.token_hex(16))
    descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(record, stream)
    os.replace(temporary, path)


def _remove(path):
    try:
        if stat.S_ISDIR(path.lstat().st_mode):
            shutil.rmtree(path)
        else:
            path.unlink()
    except FileNotFoundError:
        pass


def open_approval(session_id, tool_use_id, actions, folder=None):
    """Open the one approval of this session for one command, or raise ApprovalOpen.

    The actions name the calls that the command shows. A command that shows none
    needs ANY_ACTION in so many words; an empty list opens nothing.
    """
    if not _is_id(session_id) or not _is_id(tool_use_id):
        raise ValueError("an approval needs the ids of its session and its command")
    actions = list(actions)
    if not actions or not all(_is_id(action) for action in actions):
        raise ValueError("an approval names its actions in words")
    folder = Path(folder) if folder is not None else state_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not _usable(folder):
        raise OSError("approval folder is not a directory")
    os.chmod(folder, 0o700)
    path = _path(folder, session_id)
    with _locked(folder):
        try:
            started, damaged = _read(path, session_id)["time"], False
        except FileNotFoundError:
            started = None
        except DamagedApprovalError:
            started, damaged = path.lstat().st_mtime, True
        if started is not None:
            if _is_open(started):
                raise ApprovalOpen(started + MAX_AGE, damaged)
            _remove(path)
        _write(path, {"time": time.time(), "session_id": session_id, "tool_use_id": tool_use_id,
                      "actions": actions, "used": False})
    return path


def use_approval(action, session_id, approval_value, folder=None):
    """Take this session's right to one call of this kind. True exactly once."""
    folder = Path(folder) if folder is not None else state_dir()
    if approval_value != "1" or not _is_id(session_id) or not _is_id(action) or not _usable(folder):
        return False
    path = _path(folder, session_id)
    with _locked(folder):
        try:
            record = _read(path, session_id)
        except FileNotFoundError:
            return False
        if record["used"] or not _gives_call(record["time"]) or not {action, ANY_ACTION} & {*record["actions"]}:
            return False
        _write(path, {**record, "used": True})
        # Again, and last, so that no pause before it can stretch the limit.
        return _gives_call(record["time"])


def close_approval(session_id, tool_use_id, folder=None):
    """Close the approval of a command that ended, and remove old files.

    No tool_use_id (None) means a close by hand, which ends the session's
    approval in any state. A command that ends closes only its own approval;
    a damaged record names no owner, so it stays until then or MAX_AGE.
    """
    folder = Path(folder) if folder is not None else state_dir()
    if not _is_id(session_id) or not _usable(folder):
        return
    path = _path(folder, session_id)
    with _locked(folder):
        try:
            owner = _read(path, session_id)["tool_use_id"]
        except (FileNotFoundError, DamagedApprovalError):
            owner = None
        if tool_use_id is None or owner == tool_use_id:
            _remove(path)
        for old in (*folder.glob("approval-*"), *folder.glob("new-*")):
            try:
                if not _is_open(old.lstat().st_mtime):
                    _remove(old)
            except OSError:
                pass
