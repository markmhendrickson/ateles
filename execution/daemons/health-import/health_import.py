#!/usr/bin/env python3
"""Daily local import of Withings scale readings, workouts and sleep into Neotoma.

Run once a day by launchd from the deployment checkout. Each run:

1. Loads Withings credentials. The client id and secret, and the first refresh
   token, come from the environment the repo's secrets path materializes
   (``lib.daemon_runtime`` loads it in-process). If any is missing the run
   prints ``no credentials: waiting for consent`` at most once a day and exits
   0 without alerting.
2. Reads scale readings (measure groups), workouts and nights from the
   Withings Public API (read-only scopes). Each stream keeps its own
   watermark in the state file: scale in ``last_update`` (where the
   scale-only job kept it), workouts and sleep in ``stream_updates``. A
   stream with no watermark of its own (a new install, or the first run
   after upgrading from the scale-only job) reads a date window ending now;
   afterwards it asks for everything Withings updated since its own last
   success (minus an overlap), so a reading that syncs days late is still
   caught. A stream whose read fails keeps its watermark and is read again
   next run; the streams read whole are still stored and advance, and the
   run reports failed. The state file carries ``version``; an unknown
   version is refused. The summary-date watermark (the newest summary date
   already written) is kept for reporting and the scale first-run window.
   Every read fails closed. A Withings response whose body, record list,
   pagination indicator or next offset cannot be read fails that stream's
   read: it is never taken as an empty or final page, nothing from it is
   written and its watermark does not move. A measure group whose measures
   cannot be read, or a workout or night whose span or ``data`` container
   cannot be read, fails the whole run before anything is written or
   checkpointed.
3. Maps every reading through ``withings_mapping`` into the identity the
   one-off CSV import stored (``record_key`` for ``exercise_activity``,
   ``sleep_night`` and ``daily_health_summary``; the canonical name for
   ``body_measurement``), splits rows into batches of ``BATCH_SIZE``,
   and for each batch: asks Neotoma which identities already exist, stores
   only the rest under a stable per-batch idempotency key, then reads a sample
   back and checks the written values are present. A 2xx alone is never taken
   as a write, and an existence answer that cannot be validated is an error,
   never "none exist": the run stores nothing and fails.
4. Saves state after each batch, so a crash resumes at the next batch.
5. Checks the newest scale reading in Neotoma and alerts if it is older than
   ``STALE_DAYS``.

Alerts go through ``lib.notify.Notifier`` and name the job and the reason only:
a stale scale reading, a failed token refresh or token-store write, or two
failed runs in a row. Log lines carry counts and error type names only: never
a reading, a token or a raw exception message.

The refresh token rotates. A refreshed pair is written atomically to the token
file BEFORE it is used, and the previous pair is kept until the new one has
been used once; if that write fails the run stops. Tokens live only in
``<state dir>/withings_tokens.json`` (mode 0600).

State, token and fixture files are each read through ``load_json_object``,
which classifies the full path as absent, readable or unreadable. A path is
absent when every ancestor that exists is a real readable directory and the
rest is missing; that starts a fresh run or falls back to the seed refresh
token. Missing directories are created (mode 0700, one ``mkdir`` per level)
only at the first real write, never in a dry run. Any symlink, unsafe directory, file
that cannot be opened, or content that is not a JSON object refuses the run
with a named reason before any Withings or Neotoma call, and moves no
checkpoint. The state directory, the run-state file and the token file must
also be owned by the current user with no group or other permission bits;
otherwise the run refuses and alerts, naming the path and the mode (never the
content), before any stored token is used. The check runs on the opened
descriptors (``O_NOFOLLOW``, then ``fstat``), and every file the job writes
is created 0600 in a 0700 directory, so it never writes what it would refuse.
On macOS each of those descriptors must also carry no extended ACL (an ACL can
open a 0600 file to another account, and a new file inherits its directory's);
when the ACL cannot be checked the run refuses too. A new temp file's own
descriptor is checked before any content is written to it.

Timezone: the one-off import stored scale readings on the local wall clock with
no offset. The job resolves the operator's IANA timezone from the matching
``locale_profile`` at runtime. A missing, unreadable or invalid profile refuses
the run and alerts; it never silently maps keys in UTC.

Dry run (``--dry-run``) writes no health records and no run state; it may
rewrite the token file when the provider rotates it (a live read has to keep a
rotated refresh token, or the next run could not authenticate). That write is
the same atomic 0600 write as a normal run, and happens only when a refresh, or
the first use of a refreshed pair, happened.

At most ``MAX_CONCURRENCY`` Neotoma requests are in flight at once: the hosted
instance has crashed under bulk work.

Usage:
    health_import.py                       # import and write
    health_import.py --dry-run             # read the live API; no records or state written
    health_import.py --dry-run --fixture F # read an API-shaped JSON file
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))

import withings_mapping as wm  # noqa: E402

JOB = "health-import"
PLIST_LABEL = "com.ateles.health-import"
BATCH_SIZE = 50
MAX_CONCURRENCY = 2
STALE_DAYS = 5
READBACK_SAMPLE = 5
OVERLAP_DAYS = 2
INITIAL_LOOKBACK_DAYS = 30
MAX_PAGES = 50
HTTP_TIMEOUT = 30.0
TOKEN_SKEW_SECONDS = 120

STATE_DIR_ENV = "HEALTH_IMPORT_STATE_DIR"
LOCALE_PROFILE_KEY_ENV = "ATELES_LOCALE_PROFILE_KEY"
CLIENT_ID_ENV = "WITHINGS_CLIENT_ID"
CLIENT_SECRET_ENV = "WITHINGS_CLIENT_SECRET"  # gitleaks:allow — a variable name
REFRESH_SEED_ENV = "WITHINGS_REFRESH_TOKEN"  # gitleaks:allow — a variable name

WITHINGS_BASE = "https://wbsapi.withings.net"
TOKEN_URL = f"{WITHINGS_BASE}/v2/oauth2"
MEASURE_URL = f"{WITHINGS_BASE}/measure"
WORKOUTS_URL = f"{WITHINGS_BASE}/v2/measure"
SLEEP_URL = f"{WITHINGS_BASE}/v2/sleep"
SCALE_MEASTYPES = ",".join(str(t) for t in sorted(wm.MEASURE_TYPES))
SLEEP_DATA_FIELDS = ",".join(api for _, api, _ in wm.SLEEP_FIELDS)
WORKOUT_DATA_FIELDS = ",".join(wm.WORKOUT_FIELDS)

ALERT_STALE = f"{JOB}:stale-scale"
ALERT_REPEATED_FAILURE = f"{JOB}:repeated-failure"
ALERT_TOKEN = f"{JOB}:token-refresh"
ALERT_NO_TZ = f"{JOB}:no-timezone"
ALERT_STATE_WRITE = f"{JOB}:state-write"
ALERT_UNSAFE_STATE = f"{JOB}:unsafe-state"
STATE_WRITE_FAILED = "state write failed"

WAITING_LINE = f"{JOB}: no credentials: waiting for consent"
NO_TZ_LINE = f"{JOB}: no timezone setting: refusing to run"


# ── errors ───────────────────────────────────────────────────────────────────


class ImportFailure(RuntimeError):
    """The run failed. ``reason`` is a short fixed category, safe to log and alert."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class UnsafeStateFailure(ImportFailure):
    """A state directory or file is owned by another user or open to group/others."""


class TokenFailure(ImportFailure):
    """Token refresh, or writing the refreshed pair, failed."""


class WithingsError(RuntimeError):
    """A Withings call failed. ``status`` is Withings' own status code, or None."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


# ── small file helpers ───────────────────────────────────────────────────────


def default_state_dir() -> Path:
    override = os.environ.get(STATE_DIR_ENV, "").strip()
    return Path(override) if override else Path.home() / ".ateles-work" / JOB


def atomic_write_json(path: Path, document: Any) -> None:
    """Write JSON to ``path`` with mode 0600: temp file, fsync, rename. Raises OSError.

    A missing state directory is created 0700 and the temp file is created
    0600 with ``O_CREAT | O_EXCL``, so nothing the daemon writes is ever
    refused by its own loader. An existing directory that is not private to
    the current user is refused, never written into.
    """
    reason = _inspect_parents(path)
    if reason is not None or _inspect_final(path) is not None:
        raise OSError(reason or "unsafe destination")
    _create_missing_dirs(path.parent)
    reason = _inspect_parents(path)
    if reason is not None:
        raise OSError(reason)
    dir_fd, reason = _open_private_dir(path.parent)
    if dir_fd is None:
        # Absent right after creation is a refusal, never "unchecked".
        raise OSError(reason or "state directory missing")
    try:
        _write_in_private_dir(dir_fd, path.name, document)
    finally:
        os.close(dir_fd)


def _write_in_private_dir(dir_fd: int, name: str, document: Any) -> None:
    """Temp file, fsync, rename, all relative to the checked ``dir_fd``."""
    _refuse_unsafe_target(dir_fd, name)
    tmp = f".{name}.{secrets.token_hex(8)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600,
                 dir_fd=dir_fd)
    try:
        # The new file may inherit an ACL from its directory: check THIS
        # descriptor before a byte of content is written.
        try:
            reason = _private_violation(os.fstat(fd), Path(tmp), fd)
        except OSError:
            os.close(fd)
            raise
        if reason is not None:
            os.close(fd)
            raise OSError(reason)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(document, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        _refuse_unsafe_target(dir_fd, name)
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def _refuse_unsafe_target(dir_fd: int, name: str) -> None:
    """Raise OSError when ``name`` exists in ``dir_fd`` as anything but a regular file."""
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise OSError("unsafe destination")


_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def _private_violation(info: os.stat_result, path: Path, fd: int) -> str | None:
    """Refusal reason when the object open on ``fd`` is not private to us.

    ``info`` is the ``fstat`` of ``fd``. Refused when it is owned by another
    user, grants any group or other permission, or (on macOS) carries any
    extended ACL entry or its ACL cannot be checked. Names the path and the
    mode, never any content.
    """
    if info.st_uid != os.geteuid():
        return f"unsafe owner: {path} is owned by uid {info.st_uid}, not the current user"
    if info.st_mode & 0o077:
        return (
            f"unsafe permissions: {path} mode {stat.S_IMODE(info.st_mode):04o}"
            " is accessible to group or others"
        )
    acl = fd_extended_acl(fd)
    if acl is not None:
        return f"unsafe acl: {path} {acl}"
    return None


_ACL_TYPE_EXTENDED = 0x00000100  # <sys/acl.h> on macOS


def fd_extended_acl(fd: int) -> str | None:
    """``None`` when the object open on ``fd`` carries no extended ACL, else a reason.

    On macOS an ACL can grant another account access that the mode bits do
    not show, and a file created in a directory inherits the directory's
    ACL, so ANY extended ACL entry on a private path is itself the violation:
    entries are not interpreted. Uses ``acl_get_fd_np(fd, ACL_TYPE_EXTENDED)``
    from libc; a NULL result with ``ENOENT`` means no ACL. Any other error, a
    missing symbol or an unexpected result means the check could not run and
    is reported as a reason, so callers fail closed.

    On every other platform this returns ``None``: the job runs under macOS
    launchd, and POSIX.1e ACLs elsewhere are outside its deployment target.
    """
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        import errno as errno_mod

        libc = ctypes.CDLL(None, use_errno=True)
        get_fd = libc.acl_get_fd_np
        get_fd.restype = ctypes.c_void_p
        get_fd.argtypes = (ctypes.c_int, ctypes.c_int)
        free = libc.acl_free
        free.restype = ctypes.c_int
        free.argtypes = (ctypes.c_void_p,)
    except Exception:
        return "acl check unavailable"
    try:
        ctypes.set_errno(0)
        acl = get_fd(fd, _ACL_TYPE_EXTENDED)
        err = ctypes.get_errno()
    except Exception:
        return "acl check failed"
    if acl:
        free(acl)
        return "carries an extended acl"
    if err == errno_mod.ENOENT:
        return None
    return "acl check failed"


def _open_private_dir(directory: Path) -> tuple[int | None, str | None]:
    """Open ``directory`` without following a symlink and check it on the descriptor.

    Returns ``(None, None)`` when it does not exist, ``(fd, None)`` when it is
    a real directory private to the current user, else ``(None, reason)``.
    """
    try:
        fd = os.open(directory, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
    except FileNotFoundError:
        return None, None
    except PermissionError:
        return None, "permission denied"
    except OSError:
        return None, "not a real directory"
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None, "not inspectable"
    reason = "not a real directory" if not stat.S_ISDIR(info.st_mode) else None
    reason = reason or _private_violation(info, directory, fd)
    if reason is not None:
        os.close(fd)
        return None, reason
    return fd, None


# The three states a state, token or fixture path can be in. Only ABSENT may
# start a fresh run or fall back to a configured seed; every other present
# path that cannot be read as a JSON object refuses with a named reason.
ABSENT = "absent"
READABLE = "readable"
UNREADABLE = "unreadable"


@dataclass(frozen=True)
class JsonFile:
    """What :func:`load_json_object` found at a path."""

    status: str
    document: dict[str, Any] | None = None
    reason: str | None = None
    # True when a present state or token path is refused for its owner or
    # mode (it may be exposed to other local users), not for its content.
    unsafe: bool = False


def _unreadable(reason: str) -> JsonFile:
    return JsonFile(UNREADABLE, reason=reason)


def _create_missing_dirs(directory: Path) -> None:
    """Create each missing level of ``directory`` with mode 0700.

    Called only at the first real write. Each level is made with ``mkdir``,
    which never follows a symlink; a level that exists afterwards as anything
    but a real directory raises OSError.
    """
    absolute = Path(os.path.abspath(directory))
    for level in reversed((absolute, *absolute.parents)):
        try:
            info = os.lstat(level)
        except FileNotFoundError:
            try:
                os.mkdir(level, 0o700)
            except FileExistsError:
                pass
            info = os.lstat(level)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise OSError("not a real directory")


def _inspect_parents(path: Path) -> str | None:
    """Every EXISTING ancestor must be an inspectable, real, readable directory.

    Walking down from the root, the first ancestor that does not exist ends
    the check: the missing remainder is absent (a fresh run), not unsafe.
    """
    if ".." in path.parts:
        return "not inspectable"
    parent = Path(os.path.abspath(path)).parent
    for ancestor in reversed((parent, *parent.parents)):
        try:
            info = os.lstat(ancestor)
        except FileNotFoundError:
            return None
        except PermissionError:
            return "permission denied"
        except OSError:
            return "not inspectable"
        if stat.S_ISLNK(info.st_mode):
            return "symlink parent"
        if not stat.S_ISDIR(info.st_mode):
            return "not a directory"
        if not (info.st_mode & 0o444 and info.st_mode & 0o111) or not os.access(
            ancestor, os.R_OK | os.X_OK
        ):
            return "permission denied"
    return None


def _inspect_final(path: Path) -> str | None:
    """Return a refusal reason for a present unsafe file; absence is allowed."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return _inspect_parents(path)
    except PermissionError:
        return "permission denied"
    except OSError:
        return "not inspectable"
    if stat.S_ISLNK(info.st_mode):
        try:
            os.stat(path)
        except FileNotFoundError:
            return "dangling symlink"
        except OSError:
            return "symlink"
        return "symlink"
    if not stat.S_ISREG(info.st_mode):
        return "not a regular file"
    if not (info.st_mode & 0o444) or not os.access(path, os.R_OK):
        return "permission denied"
    return None


def prepare_state_dir(path: Path) -> None:
    """Validate the state directory without creating anything.

    A missing directory (or missing ancestors) is the normal first run; it is
    created at the first real write by :func:`atomic_write_json`.
    """
    reason = _inspect_parents(path)
    if reason is not None:
        raise ImportFailure(f"state directory {reason}")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError:
        raise ImportFailure("state directory not inspectable") from None
    else:
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ImportFailure("state directory not a real directory")
    fd, reason = _open_private_dir(path)
    if fd is None and reason is None:
        return  # gone since the lstat: absent, a fresh first run, nothing to read
    if fd is not None:
        os.close(fd)
    if reason is not None:
        failure = UnsafeStateFailure if reason.startswith("unsafe ") else ImportFailure
        raise failure(f"state directory {reason}")
    reason = _inspect_parents(path / "state.json")
    if reason is not None:
        raise ImportFailure(f"state directory {reason}")


def load_json_object(path: Path, *, private: bool = False) -> JsonFile:
    """Classify ``path`` as exactly one of ABSENT, READABLE or UNREADABLE.

    ABSENT only when every ancestor is a real readable directory and the
    final component is missing. READABLE when it is a regular file holding a
    JSON object. Everything else is UNREADABLE with a reason: a dangling
    symlink, a directory or other non-regular file, a permission or other OS
    error, undecodable or malformed content, or JSON that is not an object.
    Never raises; callers check the shape of a READABLE document themselves.

    ``private=True`` is for state and token files. The holding directory is
    opened without following a symlink and checked on its descriptor; when it
    does not exist the result is ABSENT and no file is opened at all. A file
    is only ever opened relative to that checked descriptor with
    ``O_NOFOLLOW``, and its type, owner and mode are checked on its own
    descriptor before a byte is read, so a swap between check and use cannot
    defeat it. Either one owned by
    another user, or granting any group or other permission, is UNREADABLE
    with ``unsafe=True`` and a reason naming the path and the mode, before
    the content is read. On macOS, either one carrying an extended ACL, or
    whose ACL cannot be checked, is refused the same way. The ``--fixture`` file is not a secret and is read
    without this check.
    """
    reason = _inspect_parents(path)
    if reason is not None:
        return _unreadable(reason)
    if not private:
        return _read_json_object(path)
    dir_fd, reason = _open_private_dir(path.parent)
    if reason is not None:
        return _unsafe(reason)
    if dir_fd is None:
        # No checked directory descriptor means ABSENT, never "unchecked": a
        # file that appears after this point is not opened by path.
        return JsonFile(ABSENT)
    try:
        return _read_private_json_object(path, dir_fd)
    finally:
        os.close(dir_fd)


def _unsafe(reason: str) -> JsonFile:
    return JsonFile(UNREADABLE, reason=reason, unsafe=reason.startswith("unsafe "))


def _read_json_object(path: Path) -> JsonFile:
    """Path-based read for the non-secret ``--fixture`` file only."""
    reason = _inspect_final(path)
    if reason is not None:
        return _unreadable(reason)
    try:
        os.lstat(path)
    except FileNotFoundError:
        reason = _inspect_parents(path)
        if reason is not None:
            return _unreadable(reason)
        return JsonFile(ABSENT)
    except OSError:
        return _unreadable("not inspectable")
    try:
        fd = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        return _unreadable(_inspect_parents(path) or "not openable")
    except PermissionError:
        return _unreadable("permission denied")
    except OSError:
        return _unreadable("not openable")
    return _parse_open_file(fd, path, private=False)


# O_NONBLOCK so a FIFO planted at the path cannot hang the run.
_READ_FLAGS = os.O_RDONLY | os.O_NONBLOCK | _O_NOFOLLOW


def _read_private_json_object(path: Path, dir_fd: int) -> JsonFile:
    """Read a state or token file ONLY relative to the checked ``dir_fd``.

    Every step (the presence check, the open, the type, owner and mode check)
    goes through ``dir_fd`` or the file's own descriptor, never through
    ``path``, so a directory or file swapped after the directory was checked
    cannot be read. ``path`` is used only to name the file in a reason.
    """
    name = path.name
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return JsonFile(ABSENT)
    except PermissionError:
        return _unreadable("permission denied")
    except OSError:
        return _unreadable("not inspectable")
    if stat.S_ISLNK(info.st_mode):
        try:
            os.stat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            return _unreadable("dangling symlink")
        except OSError:
            return _unreadable("symlink")
        return _unreadable("symlink")
    if not stat.S_ISREG(info.st_mode):
        return _unreadable("not a regular file")
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return _unreadable("not openable")
    except PermissionError:
        return _unreadable("permission denied")
    except OSError:
        # ELOOP: the name became a symlink after the stat above.
        return _unreadable("not openable")
    return _parse_open_file(fd, path, private=True)


def _parse_open_file(fd: int, path: Path, *, private: bool) -> JsonFile:
    """Check the open descriptor, then read and parse it. Always closes ``fd``.

    With ``private=True`` the owner and mode are checked on THIS descriptor,
    unconditionally, before a byte is read.
    """
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            return _unreadable("not a regular file")
        if private:
            reason = _private_violation(info, path, fd)
            if reason is not None:
                os.close(fd)
                return _unsafe(reason)
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
    except OSError:
        return _unreadable("read failed")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _unreadable("malformed")
    if not isinstance(document, dict):
        return _unreadable("not a JSON object")
    return JsonFile(READABLE, document=document)


def path_absent(path: Path) -> bool:
    """True only when nothing, not even a dangling symlink, exists at ``path``."""
    return load_json_object(path).status == ABSENT


def _is(value: Any, kind: type) -> bool:
    # bool is an int subclass; a boolean is never a valid count or timestamp.
    return isinstance(value, kind) and not (kind is int and isinstance(value, bool))


def _saved_date(value: Any, now: datetime, *, timestamp: bool = False) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        if timestamp:
            if not re.match(r"^\d{4}-\d{2}-\d{2}T", value):
                return None
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00")).date()
        else:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                return None
            parsed = date.fromisoformat(value)
    except ValueError:
        return None
    earliest = datetime.fromtimestamp(wm.EARLIEST_EPOCH, timezone.utc).date()
    return parsed if earliest <= parsed <= now.date() else None


# ── run state ────────────────────────────────────────────────────────────────


# The state file's layout version. A file with no ``version`` key was written
# by the scale-only job (version 1): its ``last_update`` is the scale stream's
# watermark and it holds none for workouts or sleep.
STATE_VERSION = 2
# Streams read from Withings, in fetch order, with the payload key each fills.
# ``scale`` keeps its watermark in ``last_update`` (readable by version 1, so a
# rollback keeps it); every other stream keeps its own in ``stream_updates``.
STREAMS = (("scale", "measuregrps"), ("workouts", "workouts"), ("sleep", "sleep"))
NEW_STREAMS = tuple(name for name, _ in STREAMS if name != "scale")
_V1_FIELDS = frozenset({"watermark", "done_batches", "consecutive_failures",
                        "waiting_notice_date", "last_update"})


@dataclass
class RunState:
    watermark: str | None = None  # newest summary date (YYYY-MM-DD) fully written
    done_batches: list[str] = field(default_factory=list)
    consecutive_failures: int = 0
    waiting_notice_date: str | None = None
    # Epoch second the last run that read and stored the SCALE stream started.
    # Later runs ask Withings for scale readings UPDATED since then (minus an
    # overlap), so a reading taken days ago but synced late is still caught.
    last_update: int | None = None
    # The same, per non-scale stream (``NEW_STREAMS``). A stream with no entry
    # has never completed: it is read over the first-run window, once.
    stream_updates: dict[str, int] = field(default_factory=dict)
    version: int = STATE_VERSION

    def updated_since(self, stream: str) -> int | None:
        """The stream's own watermark, or ``None`` if it never completed."""
        if stream == "scale":
            return self.last_update
        return self.stream_updates.get(stream)

    def mark_updated(self, stream: str, started: int) -> None:
        if stream == "scale":
            self.last_update = started
        else:
            self.stream_updates[stream] = started

    @classmethod
    def load(cls, path: Path, *, now: datetime | None = None) -> "RunState":
        """A fresh state only when the path is ABSENT. Raises ImportFailure,
        naming the reason, on anything else that is not a complete, well-typed
        state record, so an unreadable checkpoint is never taken as a new run.
        A version-1 file (no ``version``) loads with no non-scale watermark;
        an unknown version is refused, never read as an older layout.
        """
        found = load_json_object(path, private=True)
        if found.status == ABSENT:
            return cls()
        if found.unsafe:
            raise UnsafeStateFailure(f"state file {found.reason}")
        if found.status != READABLE or found.document is None:
            raise ImportFailure(f"state file {found.reason}")
        data = found.document
        now = now or datetime.now(timezone.utc)
        if "version" in data:
            version = data["version"]
            if not _is(version, int):
                raise ImportFailure("state file malformed")
            if version != STATE_VERSION:
                raise ImportFailure("state file version unknown")
            if "stream_updates" not in data:
                raise ImportFailure("state file malformed")
            streams = data["stream_updates"]
        else:
            # Version 1 never wrote stream_updates; one present without a
            # version was written by neither layout.
            if "stream_updates" in data:
                raise ImportFailure("state file malformed")
            streams = {}
        if not _V1_FIELDS <= set(data):
            raise ImportFailure("state file malformed")
        batches = data["done_batches"]
        failures = data["consecutive_failures"]
        watermark = data["watermark"]
        parsed_watermark = None
        if watermark is not None:
            parsed_watermark = _saved_date(watermark, now)
            if parsed_watermark is None:
                parsed_watermark = _saved_date(watermark, now, timestamp=True)
        notice = data["waiting_notice_date"]
        updated = data["last_update"]

        def epoch(value: Any) -> bool:
            return _is(value, int) and wm.EARLIEST_EPOCH <= value <= int(now.timestamp())

        if not (
            (watermark is None or parsed_watermark is not None)
            and isinstance(batches, list)
            and all(isinstance(b, str) and re.fullmatch(r"health-import-[0-9a-f]{32}", b)
                    for b in batches)
            and _is(failures, int)
            and failures >= 0
            and (notice is None or _saved_date(notice, now) is not None)
            and (updated is None or epoch(updated))
            and isinstance(streams, dict)
            and set(streams) <= set(NEW_STREAMS)
            and all(epoch(v) for v in streams.values())
        ):
            raise ImportFailure("state file malformed")
        return cls(
            watermark=parsed_watermark.isoformat() if parsed_watermark is not None else None,
            done_batches=list(batches),
            consecutive_failures=failures,
            waiting_notice_date=notice,
            last_update=updated,
            stream_updates=dict(streams),
        )

    def save(self, path: Path) -> None:
        # Always the current layout; ``last_update`` stays where version 1
        # reads it, so a rollback keeps the scale watermark.
        atomic_write_json(path, {**self.__dict__, "version": STATE_VERSION})


# ── Withings tokens ──────────────────────────────────────────────────────────


class TokenStore:
    """The rotating token pair, in one 0600 JSON file.

    Shape: ``{"current": pair, "previous": pair | null, "current_used": bool}``
    where a pair is ``{"access_token", "refresh_token", "expires_at"}``.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any] | None:
        """``None`` only when the path is ABSENT. A present path that is
        unreadable or not a well-formed token document raises TokenFailure
        naming the reason, so a configured seed token can never silently
        replace a stored pair.
        """
        found = load_json_object(self.path, private=True)
        if found.status == ABSENT:
            return None
        if found.status != READABLE or found.document is None:
            raise TokenFailure(f"token file {found.reason}")
        data = found.document
        if not (
            _is_token_pair(data.get("current"))
            and (data.get("previous") is None or _is_token_pair(data.get("previous")))
            and isinstance(data.get("current_used"), bool)
        ):
            raise TokenFailure("token file malformed")
        return data

    def save(self, document: dict[str, Any]) -> None:
        atomic_write_json(self.path, document)


def _is_token_pair(pair: Any) -> bool:
    return (
        isinstance(pair, dict)
        and isinstance(pair.get("access_token"), str)
        and isinstance(pair.get("refresh_token"), str)
        and _is(pair.get("expires_at"), int)
    )


Transport = Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]


def httpx_transport(url: str, params: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    """POST form params, return the decoded JSON. Errors carry no request content."""
    import httpx

    try:
        resp = httpx.post(url, data=params, headers=headers, timeout=HTTP_TIMEOUT)
    except httpx.HTTPError as exc:
        raise WithingsError(f"transport {type(exc).__name__}") from None
    if resp.status_code >= 400:
        raise WithingsError(f"HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        raise WithingsError("non-JSON response") from None
    if not isinstance(data, dict):
        raise WithingsError("unexpected response shape")
    return data


class WithingsClient:
    """Read-only Withings Public API client with rotating-token handling."""

    def __init__(
        self,
        transport: Transport,
        tokens: TokenStore,
        client_id: str,
        client_secret: str,
        *,
        clock: Callable[[], datetime],
        seed_refresh_token: str = "",
    ) -> None:
        self._transport = transport
        self._tokens = tokens
        self._client_id = client_id
        self._client_secret = client_secret
        self._clock = clock
        self._seed = seed_refresh_token
        self._doc: dict[str, Any] | None = None

    def _document(self) -> dict[str, Any]:
        if self._doc is None:
            doc = self._tokens.load()
            if doc is None:
                if not self._seed:
                    raise TokenFailure("no refresh token")
                doc = {
                    "current": {"access_token": "", "refresh_token": self._seed, "expires_at": 0},
                    "previous": None,
                    "current_used": False,
                }
            self._doc = doc
        return self._doc

    def _request_pair(self, refresh_token: str) -> dict[str, Any]:
        body = _withings_body(
            self._transport(
                TOKEN_URL,
                {
                    "action": "requesttoken",
                    "grant_type": "refresh_token",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "refresh_token": refresh_token,
                },
                {},
            )
        )
        access, refresh = body.get("access_token"), body.get("refresh_token")
        if not access or not refresh:
            raise WithingsError("token response incomplete")
        now = int(self._clock().timestamp())
        return {
            "access_token": str(access),
            "refresh_token": str(refresh),
            "expires_at": now + int(body.get("expires_in") or 0),
        }

    def _refresh(self) -> str:
        doc = self._document()
        candidates = [doc["current"]]
        # The previous pair is only a fallback while the current one has never
        # been used: once it has, the previous refresh token is spent.
        if not doc.get("current_used") and isinstance(doc.get("previous"), dict):
            candidates.append(doc["previous"])
        new_pair = None
        for pair in candidates:
            token = str(pair.get("refresh_token") or "")
            if not token:
                continue
            try:
                new_pair = self._request_pair(token)
                break
            except WithingsError:
                continue
        if new_pair is None:
            raise TokenFailure("token refresh failed")
        new_doc = {"current": new_pair, "previous": doc["current"], "current_used": False}
        # Persist BEFORE use: a pair we cannot store must never be used, since
        # its refresh token would be lost with this process.
        try:
            self._tokens.save(new_doc)
        except OSError:
            raise TokenFailure("token store write failed") from None
        self._doc = new_doc
        return new_pair["access_token"]

    def _access_token(self) -> str:
        cur = self._document()["current"]
        now = self._clock().timestamp()
        if cur.get("access_token") and float(cur.get("expires_at") or 0) > now + TOKEN_SKEW_SECONDS:
            return str(cur["access_token"])
        return self._refresh()

    def _mark_used(self) -> None:
        doc = self._document()
        if doc.get("current_used"):
            return
        new_doc = {"current": doc["current"], "previous": None, "current_used": True}
        try:
            self._tokens.save(new_doc)
            self._doc = new_doc
        except OSError:
            # Keeping the previous pair a while longer is harmless.
            print(f"{JOB}: warning: could not mark token pair used", file=sys.stderr)

    def call(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        for attempt in (0, 1):
            token = self._access_token()
            try:
                body = _withings_body(self._transport(url, params, {"Authorization": f"Bearer {token}"}))
            except WithingsError as exc:
                if exc.status == 401 and attempt == 0:
                    self._document()["current"]["expires_at"] = 0
                    continue
                raise
            self._mark_used()
            return body
        raise WithingsError("unauthorized")  # unreachable; keeps type checkers honest

    def _paged(
        self, url: str, params: dict[str, Any], key: str, *, more_kind: type = int
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        offset = 0
        for _ in range(MAX_PAGES):
            page = dict(params)
            if offset:
                page["offset"] = offset
            body = self.call(url, page)
            records = body.get(key)
            # A missing or malformed record list is unreadable, not empty: an
            # empty page reads as success and would let last_update move past
            # records that were never read.
            if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
                raise WithingsError("unreadable record list")
            # Likewise an absent or mistyped ``more`` is unknown, not "no more
            # pages": reading it as final would drop the pages after it.
            # Withings documents ``more`` as an integer flag on ``getmeas`` and
            # a boolean on ``getworkouts`` and ``getsummary``; only the
            # documented type is accepted (``bool`` is an ``int`` in Python,
            # so the integer case refuses it explicitly).
            more = body.get("more")
            if more_kind is bool:
                if not isinstance(more, bool):
                    raise WithingsError("unreadable pagination indicator")
            elif isinstance(more, bool) or not isinstance(more, int):
                raise WithingsError("unreadable pagination indicator")
            out.extend(records)
            if not more:
                return out
            # The next offset must be an integer past this one, or the read
            # cannot continue from where it is.
            next_offset = body.get("offset")
            if isinstance(next_offset, bool) or not isinstance(next_offset, int) or next_offset <= offset:
                raise WithingsError("unreadable pagination offset")
            offset = next_offset
        raise WithingsError("too many pages")

    def fetch(
        self, start: date, end: datetime, *, updated_since: int | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """Read scale measure groups, workouts and nights with one query shape.

        With ``updated_since`` (epoch seconds) Withings returns everything
        changed since then, whenever it was measured; otherwise the date window
        ``start``..``end`` is used (the first run). Any unreadable page of any
        of the three raises, so a run never maps a partial read.
        """
        return {
            key: self.fetch_stream(name, start, end, updated_since=updated_since)
            for name, key in STREAMS
        }

    def fetch_stream(
        self, stream: str, start: date, end: datetime, *, updated_since: int | None = None
    ) -> list[dict[str, Any]]:
        """Read one stream (``scale``, ``workouts`` or ``sleep``).

        Any unreadable page raises, so a stream is read whole or not at all.
        """
        if updated_since is not None:
            window: dict[str, Any] = {"lastupdate": updated_since}
            ymd: dict[str, Any] = {"lastupdate": updated_since}
        else:
            start_dt = datetime(start.year, start.month, start.day, tzinfo=timezone.utc)
            window = {"startdate": int(start_dt.timestamp()), "enddate": int(end.timestamp())}
            ymd = {"startdateymd": start.isoformat(), "enddateymd": end.date().isoformat()}
        if stream == "scale":
            return self._paged(
                MEASURE_URL,
                {"action": "getmeas", "meastypes": SCALE_MEASTYPES, "category": 1, **window},
                "measuregrps",
            )
        if stream == "workouts":
            return self._paged(
                WORKOUTS_URL,
                {"action": "getworkouts", "data_fields": WORKOUT_DATA_FIELDS, **ymd},
                "series",
                more_kind=bool,
            )
        if stream == "sleep":
            return self._paged(
                SLEEP_URL,
                {"action": "getsummary", "data_fields": SLEEP_DATA_FIELDS, **ymd},
                "series",
                more_kind=bool,
            )
        raise ValueError(f"unknown stream {stream}")


def _withings_body(response: dict[str, Any]) -> dict[str, Any]:
    status = response.get("status")
    # Only the integer 0 is success: ``False == 0`` in Python, so a boolean
    # status must be refused explicitly.
    if isinstance(status, bool) or not isinstance(status, int) or status != 0:
        code = status if isinstance(status, int) and not isinstance(status, bool) else None
        raise WithingsError(f"withings status {code}", status=code)
    body = response.get("body")
    if not isinstance(body, dict):
        raise WithingsError("unreadable body")
    return body


def rows_from_api(payload: dict[str, Any], tz: tzinfo) -> wm.ApiScaleMapping:
    # An absent or unreadable group list raises MappingError; a user objective
    # or an unknown measure type is skipped by the mapping, never stored. An
    # absent or unreadable workout or night list, record or data container
    # raises too: all three kinds map, or none do.
    mapped = wm.scale_from_api_groups(payload.get("measuregrps"), tz)
    mapped.rows.extend(wm.activities_from_api(payload.get("workouts"), tz))
    mapped.rows.extend(wm.sleeps_from_api(payload.get("sleep"), tz))
    return mapped


# ── Neotoma ──────────────────────────────────────────────────────────────────


class Neotoma(Protocol):
    """Rows are addressed by identity (``wm.identity``), not by ``record_key``."""

    def existing_keys(self, entity_type: str, keys: list[str]) -> set[str]: ...
    def store(self, rows: list[dict[str, Any]], idempotency_key: str) -> None: ...
    def read_back(self, entity_type: str, keys: list[str]) -> dict[str, dict[str, Any]]: ...
    def newest_scale_reading(self) -> str | None: ...


class BoundedNeotoma:
    """Wraps a Neotoma client so at most ``limit`` requests are ever in flight."""

    def __init__(self, inner: Neotoma, limit: int = MAX_CONCURRENCY) -> None:
        self._inner = inner
        self._sem = threading.BoundedSemaphore(limit)

    def existing_keys(self, entity_type: str, keys: list[str]) -> set[str]:
        with self._sem:
            return self._inner.existing_keys(entity_type, keys)

    def store(self, rows: list[dict[str, Any]], idempotency_key: str) -> None:
        with self._sem:
            self._inner.store(rows, idempotency_key)

    def read_back(self, entity_type: str, keys: list[str]) -> dict[str, dict[str, Any]]:
        with self._sem:
            return self._inner.read_back(entity_type, keys)

    def newest_scale_reading(self) -> str | None:
        with self._sem:
            return self._inner.newest_scale_reading()


class LiveNeotoma:
    """Prod Neotoma: writes through ``NeotomaWriter``, reads through ``/entities/query``.

    Every read is validated (:func:`parse_entities`). An answer that cannot be
    validated raises; it is never read as "nothing stored".
    """

    def __init__(
        self, *, writer: Any = None, bearer: str | None = None, post: Callable[..., Any] | None = None
    ) -> None:
        if writer is None:
            from lib.daemon_runtime.neotoma_signed import NeotomaWriter

            writer = NeotomaWriter("ateles", daemon=JOB)
        self._writer = writer
        self._base = writer.base_url
        if bearer is None:
            bearer = os.environ.get("NEOTOMA_BEARER_TOKEN") or ""
        self._bearer = bearer.strip()
        if not self._bearer:
            raise ImportFailure("neotoma credentials missing")
        self._post = post

    def _http_post(self, url: str, body: dict[str, Any]) -> Any:
        headers = {"Authorization": f"Bearer {self._bearer}"}
        if self._post is not None:
            return self._post(url, json=body, headers=headers, timeout=60.0)
        import httpx

        try:
            return httpx.post(url, json=body, headers=headers, timeout=60.0)
        except httpx.HTTPError as exc:
            raise ImportFailure(f"neotoma read {type(exc).__name__}") from None

    def _query(self, body: dict[str, Any], required: tuple[str, ...]) -> list[dict[str, Any]]:
        resp = self._http_post(f"{self._base}/entities/query", body)
        if resp.status_code >= 400:
            raise ImportFailure(f"neotoma read HTTP {resp.status_code}")
        try:
            document = resp.json()
        except ValueError:
            raise ImportFailure("neotoma read malformed") from None
        return parse_entities(document, required)

    def _by_identity(self, entity_type: str, keys: list[str]) -> dict[str, dict[str, Any]]:
        if entity_type == wm.BODY:
            # No record_key on this type: look rows up by measured_at, then
            # match on every field of the canonical name. Other kinds and
            # sources at the same instant come back too and simply don't match.
            stamps = sorted({k.rsplit("|", 1)[-1] for k in keys})
            filters = {"measured_at": {"op": "in", "value": stamps}}
            required: tuple[str, ...] = wm.BODY_IDENTITY_FIELDS
            limit = max(len(keys), 1) * 4
        else:
            filters = {"record_key": {"op": "in", "value": keys}}
            required = ("record_key",)
            limit = max(len(keys), 1)
        rows = self._query(
            {"entity_type": entity_type, "include_snapshots": True, "limit": limit, "snapshot_filters": filters},
            required,
        )
        if entity_type == wm.BODY and len(rows) >= limit:
            # A full page may have cut off the matching row: unknown, not absent.
            raise ImportFailure("neotoma read possibly truncated")
        return {wm.identity({**r, "entity_type": entity_type}): r for r in rows}

    def existing_keys(self, entity_type: str, keys: list[str]) -> set[str]:
        return set(self._by_identity(entity_type, keys)) & set(keys)

    def store(self, rows: list[dict[str, Any]], idempotency_key: str) -> None:
        from lib.daemon_runtime.neotoma_signed import NeotomaWriteError

        try:
            self._writer.store(rows, idempotency_key=idempotency_key)
        except NeotomaWriteError as exc:
            raise ImportFailure(f"neotoma write HTTP {exc.status}") from None

    def read_back(self, entity_type: str, keys: list[str]) -> dict[str, dict[str, Any]]:
        return self._by_identity(entity_type, keys)

    def newest_scale_reading(self) -> str | None:
        # Filtered in the query, before sort and limit: a newer record of
        # another kind or source must not stand in for the scale reading.
        rows = self._query(
            {
                "entity_type": wm.BODY,
                "include_snapshots": True,
                "limit": 1,
                "sort_by": "snapshot.measured_at",
                "sort_order": "desc",
                "snapshot_filters": {
                    "measurement_kind": {"op": "eq", "value": wm.SCALE_KIND},
                    "source": {"op": "eq", "value": wm.SOURCE},
                },
            },
            wm.BODY_IDENTITY_FIELDS,
        )
        if rows and (rows[0]["measurement_kind"] != wm.SCALE_KIND or rows[0]["source"] != wm.SOURCE):
            raise ImportFailure("neotoma read unfiltered")
        return str(rows[0]["measured_at"]) if rows else None


def parse_entities(document: Any, required: tuple[str, ...]) -> list[dict[str, Any]]:
    """The snapshots in a ``/entities/query`` answer, or ImportFailure.

    ``entities`` must be a list of objects, and every snapshot must carry each
    ``required`` identity field as a non-empty string. A valid empty list is
    the only answer that means nothing is stored.
    """
    if not isinstance(document, dict) or not isinstance(document.get("entities"), list):
        raise ImportFailure("neotoma read malformed")
    out: list[dict[str, Any]] = []
    for entity in document["entities"]:
        if not isinstance(entity, dict):
            raise ImportFailure("neotoma read malformed")
        snap = entity.get("snapshot") if "snapshot" in entity else entity
        if not isinstance(snap, dict):
            raise ImportFailure("neotoma read malformed")
        if any(not isinstance(snap.get(f), str) or not snap.get(f) for f in required):
            raise ImportFailure("neotoma read missing identity")
        out.append(snap)
    return out


# ── alerts ───────────────────────────────────────────────────────────────────


class Alerter(Protocol):
    def alert(self, reason: str, dedupe_key: str) -> None: ...
    def clear(self, dedupe_key: str) -> None: ...


class NotifierAlerter:
    """The repo's notifier path. Messages name the job and the reason, never data."""

    def __init__(self) -> None:
        self._notifier: Any = None

    def _get(self) -> Any:
        if self._notifier is None:
            from lib.notify import Notifier

            self._notifier = Notifier.from_neotoma()
        return self._notifier

    def alert(self, reason: str, dedupe_key: str) -> None:
        try:
            self._get().send(f"{JOB}: {reason}", priority="blocker", handler=JOB, dedupe_key=dedupe_key)
        except Exception as exc:  # noqa: BLE001 — an alert failure must not hide the run outcome
            print(f"{JOB}: ALERT NOT DELIVERED ({type(exc).__name__}): {reason}", file=sys.stderr)

    def clear(self, dedupe_key: str) -> None:
        try:
            self._get().clear_dedupe(dedupe_key)
        except Exception:  # noqa: BLE001
            pass


# ── batching and the run ─────────────────────────────────────────────────────


def batch_id(rows: Iterable[dict[str, Any]]) -> str:
    """Stable per-batch idempotency key: same rows, same key, whatever the run."""
    keys = sorted(f"{r['entity_type']}|{wm.identity(r)}" for r in rows)
    return f"{JOB}-" + hashlib.sha256("\n".join(keys).encode()).hexdigest()[:32]


def make_batches(rows: list[dict[str, Any]], size: int = BATCH_SIZE) -> list[list[dict[str, Any]]]:
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row["entity_type"], wm.identity(row))
        # Withings can split one scale reading across several measure groups
        # with the same timestamp; merge their fields rather than keep one.
        unique[key] = {**unique[key], **row} if key in unique else row
    ordered = sorted(unique.values(), key=lambda r: (wm.summary_date(r), r["entity_type"], wm.identity(r)))
    return [ordered[i : i + size] for i in range(0, len(ordered), size)]


def _same(expected: Any, actual: Any) -> bool:
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(float(expected) - float(actual)) < 1e-6
    return expected == actual


def _sample(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(rows) <= READBACK_SAMPLE:
        return rows
    step = (len(rows) - 1) / (READBACK_SAMPLE - 1)
    return [rows[round(i * step)] for i in range(READBACK_SAMPLE)]


def verify_read_back(neotoma: Neotoma, written: list[dict[str, Any]]) -> None:
    """Read a sample back and check every written field. Raises ImportFailure."""
    by_type: dict[str, list[dict[str, Any]]] = {}
    for row in _sample(written):
        by_type.setdefault(row["entity_type"], []).append(row)
    for entity_type, rows in by_type.items():
        found = neotoma.read_back(entity_type, [wm.identity(r) for r in rows])
        for row in rows:
            got = found.get(wm.identity(row))
            if got is None:
                raise ImportFailure("read-back missing row")
            for name, value in row.items():
                if name == "entity_type":
                    continue
                if not _same(value, got.get(name)):
                    raise ImportFailure("read-back value mismatch")


@dataclass
class Counts:
    read: int = 0
    written: int = 0
    skipped: int = 0
    objective_groups_skipped: int = 0
    unknown_measures_skipped: int = 0
    batches: int = 0
    readback: str = "not-run"

    def line(self, mode: str) -> str:
        return (
            f"{JOB}: mode={mode} rows_read={self.read} rows_written={self.written} "
            f"rows_skipped={self.skipped} objective_groups_skipped={self.objective_groups_skipped} "
            f"unknown_measures_skipped={self.unknown_measures_skipped} "
            f"batches={self.batches} readback={self.readback}"
        )


def write_batches(
    neotoma: Neotoma,
    batches: list[list[dict[str, Any]]],
    state: RunState,
    save_state: Callable[[], None],
    counts: Counts,
    *,
    dry_run: bool,
) -> None:
    lock = threading.Lock()
    done = set(state.done_batches)
    ids = [batch_id(b) for b in batches]
    finished = [i in done for i in ids]

    def advance_watermark() -> None:
        # Only across the contiguous run of finished batches, so a crash can
        # never leave the watermark past a batch that was not written.
        for i, ok in enumerate(finished):
            if not ok:
                break
            newest = max(wm.summary_date(r) for r in batches[i])
            if state.watermark is None or newest > state.watermark:
                state.watermark = newest

    def one(index: int) -> None:
        batch = batches[index]
        if finished[index]:
            with lock:
                counts.skipped += len(batch)
            return
        missing: list[dict[str, Any]] = []
        by_type: dict[str, list[dict[str, Any]]] = {}
        for row in batch:
            by_type.setdefault(row["entity_type"], []).append(row)
        for entity_type, rows in by_type.items():
            present = neotoma.existing_keys(entity_type, [wm.identity(r) for r in rows])
            missing.extend(r for r in rows if wm.identity(r) not in present)
        if not dry_run and missing:
            neotoma.store(missing, batch_id(missing))
            verify_read_back(neotoma, missing)
        with lock:
            counts.batches += 1
            counts.skipped += len(batch) - len(missing)
            if not dry_run:
                counts.written += len(missing)
                finished[index] = True
                state.done_batches.append(ids[index])
                advance_watermark()
                save_state()

    with ThreadPoolExecutor(max_workers=MAX_CONCURRENCY) as pool:
        futures = [pool.submit(one, i) for i in range(len(batches))]
        errors = []
        for fut in futures:
            try:
                fut.result()
            except Exception as exc:  # noqa: BLE001 — collected and re-raised below
                errors.append(exc)
    if errors:
        first = errors[0]
        raise first if isinstance(first, ImportFailure) else ImportFailure(f"batch error {type(first).__name__}")
    if not dry_run and counts.written:
        counts.readback = "ok"


def check_stale(neotoma: Neotoma, alerter: Alerter, now: datetime, tz: tzinfo) -> bool:
    """Alert when the newest scale reading is older than STALE_DAYS. True when stale."""
    newest = neotoma.newest_scale_reading()
    stale = True
    if newest:
        try:
            when = datetime.fromisoformat(newest.replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=tz)  # the stored scale clock is local, no offset
            stale = now - when > timedelta(days=STALE_DAYS)
        except ValueError:
            stale = True  # unreadable reads as stale: fail closed
    if stale:
        alerter.alert(f"newest scale reading in Neotoma is more than {STALE_DAYS} days old", ALERT_STALE)
    else:
        alerter.clear(ALERT_STALE)
    return stale


@dataclass
class Environment:
    """Everything a run touches from outside, injectable for tests."""

    state_dir: Path
    now: Callable[[], datetime]
    environ: dict[str, str]
    transport: Transport | None
    neotoma_factory: Callable[[], Neotoma] | None
    alerter: Alerter
    fixture: Path | None = None
    locale_profile: Callable[[], dict[str, Any] | None] | None = None


def _locale_timezone(env: Environment) -> tzinfo:
    """Use only the requested operator profile; a different profile is not a fallback."""
    try:
        profile = env.locale_profile() if env.locale_profile is not None else None
    except Exception:  # noqa: BLE001 — any unreadable profile blocks key construction
        raise wm.MappingError("locale profile unreadable") from None
    key = env.environ.get(LOCALE_PROFILE_KEY_ENV, "default")
    if not isinstance(profile, dict) or profile.get("profile_key") != key:
        raise wm.MappingError("locale profile missing")
    name = profile.get("timezone")
    return wm.zone(name if isinstance(name, str) else "")


def _window_start(state: RunState, now: datetime, stream: str = "scale") -> date:
    # ``watermark`` is a summary date, which only the scale stream produces. A
    # non-scale stream with no watermark of its own is new (first install, or
    # an upgrade from the scale-only job): it gets the first-run window.
    if stream == "scale" and state.watermark:
        return date.fromisoformat(state.watermark) - timedelta(days=OVERLAP_DAYS)
    return (now - timedelta(days=INITIAL_LOOKBACK_DAYS)).date()


def _unread_suffix(unread: list[str]) -> str:
    if not unread:
        return ""
    return f" result=failed reason=withings read failed streams={','.join(unread)}"


def run(env: Environment, *, dry_run: bool) -> int:
    state_path = env.state_dir / "state.json"

    def persist() -> bool:
        """Save the run state. A failed write is a run failure, alerted at once.

        Waiting for the repeated-failure count would not work: that count lives
        in the very file that could not be written, so it would never reach two.
        """
        try:
            state.save(state_path)
            return True
        except OSError:
            print(f"{JOB}: {STATE_WRITE_FAILED}", file=sys.stderr)
            env.alerter.alert(STATE_WRITE_FAILED, ALERT_STATE_WRITE)
            return False

    try:
        prepare_state_dir(env.state_dir)
        state = RunState.load(state_path, now=env.now())
    except UnsafeStateFailure as exc:
        print(f"{JOB}: {exc.reason}; refusing to run", file=sys.stderr)
        env.alerter.alert(exc.reason, ALERT_UNSAFE_STATE)
        return 1
    except ImportFailure as exc:
        print(f"{JOB}: state file unreadable ({exc.reason}); refusing to run", file=sys.stderr)
        env.alerter.alert("state file unreadable", ALERT_REPEATED_FAILURE)
        return 1
    now = env.now()
    mode = "dry-run" if dry_run else "write"

    fixture_found: JsonFile | None = None
    if env.fixture is not None:
        fixture_found = load_json_object(env.fixture)
        if fixture_found.status != READABLE or fixture_found.document is None:
            reason = f"fixture {fixture_found.reason or 'absent'}"
            print(Counts().line(mode) + f" result=failed reason={reason}")
            if fixture_found.status == UNREADABLE:
                env.alerter.alert(reason, ALERT_REPEATED_FAILURE)
            if not dry_run:
                state.consecutive_failures += 1
                if state.consecutive_failures == 2:
                    env.alerter.alert("run failed twice in a row", ALERT_REPEATED_FAILURE)
                persist()
            return 1

    client: WithingsClient | None = None
    if env.fixture is None:
        client_id = (env.environ.get(CLIENT_ID_ENV) or "").strip()
        secret = (env.environ.get(CLIENT_SECRET_ENV) or "").strip()
        seed = (env.environ.get(REFRESH_SEED_ENV) or "").strip()
        tokens = TokenStore(env.state_dir / "withings_tokens.json")
        # Inspect the token before the consent branch: unreadable existing
        # tokens are a failure even when client credentials are missing.
        try:
            stored_tokens = tokens.load()
        except TokenFailure as failure:
            print(f"{JOB}: mode={mode} result=failed reason={failure.reason}")
            env.alerter.alert(failure.reason, ALERT_TOKEN)
            if not dry_run:
                state.consecutive_failures += 1
                if state.consecutive_failures == 2:
                    env.alerter.alert("run failed twice in a row", ALERT_REPEATED_FAILURE)
                persist()
            return 1
        have_tokens = stored_tokens is not None or bool(seed)
        if not (client_id and secret and have_tokens) or env.transport is None:
            today = now.date().isoformat()
            if state.waiting_notice_date != today:
                print(WAITING_LINE)
                state.waiting_notice_date = today
                if not dry_run and not persist():
                    return 1
            return 0
        client = WithingsClient(
            env.transport, tokens, client_id, secret, clock=env.now, seed_refresh_token=seed
        )

    try:
        tz = _locale_timezone(env)
    except wm.MappingError:
        print(NO_TZ_LINE)
        env.alerter.alert("no timezone setting: refusing to run", ALERT_NO_TZ)
        if dry_run:
            return 1
        state.consecutive_failures += 1
        persist()
        return 1

    counts = Counts()
    fetched: list[str] = []  # streams read whole this run
    unread: list[str] = []  # streams whose read failed this run

    def save_state() -> None:
        try:
            state.save(state_path)
        except OSError:
            raise ImportFailure(STATE_WRITE_FAILED) from None

    try:
        if client is None:
            assert fixture_found is not None and fixture_found.document is not None
            payload = fixture_found.document
        else:
            # Each stream is read from its OWN watermark, so a stream the state
            # has never completed is read over its first-run window rather than
            # incrementally from another stream's watermark. A stream whose
            # read fails contributes nothing and keeps its watermark; the
            # others are still stored and advance.
            payload = {}
            for name, key in STREAMS:
                since = state.updated_since(name)
                try:
                    payload[key] = client.fetch_stream(
                        name,
                        _window_start(state, now, name),
                        now,
                        updated_since=since - OVERLAP_DAYS * 86400 if since is not None else None,
                    )
                    fetched.append(name)
                except WithingsError:
                    payload[key] = []
            if not fetched:
                raise ImportFailure("withings read failed")
            unread = [name for name, _ in STREAMS if name not in fetched]
        try:
            mapped = rows_from_api(payload, tz)
        except wm.MappingError:
            raise ImportFailure("mapping failed") from None
        rows = mapped.rows
        counts.read = len(rows)
        counts.objective_groups_skipped = mapped.skipped_groups["objective group"]
        counts.unknown_measures_skipped = mapped.skipped_measures
        batches = make_batches(rows)
        neotoma: Neotoma | None = None
        if env.neotoma_factory is not None:
            neotoma = BoundedNeotoma(env.neotoma_factory())
        if neotoma is None:
            if not dry_run:
                raise ImportFailure("neotoma unavailable")
            print(counts.line(mode) + " neotoma=not-checked" + _unread_suffix(unread))
            return 1 if unread else 0
        write_batches(neotoma, batches, state, save_state, counts, dry_run=dry_run)
        print(counts.line(mode) + _unread_suffix(unread))
        if dry_run:
            return 1 if unread else 0
        check_stale(neotoma, env.alerter, now, tz)
    except Exception as exc:  # noqa: BLE001 — every failure is counted; only its type is logged
        failure = exc if isinstance(exc, ImportFailure) else ImportFailure(f"unexpected {type(exc).__name__}")
        print(counts.line(mode) + f" result=failed reason={failure.reason}")
        if dry_run:
            return 1
        if isinstance(failure, TokenFailure):
            env.alerter.alert(failure.reason, ALERT_TOKEN)
        if failure.reason == STATE_WRITE_FAILED:
            env.alerter.alert(STATE_WRITE_FAILED, ALERT_STATE_WRITE)
        state.consecutive_failures += 1
        if state.consecutive_failures == 2:
            env.alerter.alert("run failed twice in a row", ALERT_REPEATED_FAILURE)
        persist()
        return 1

    state.done_batches = []  # all written; the Neotoma key check covers reruns
    # Only the streams read whole AND stored advance; a failed stream keeps
    # its watermark (or its absence) and is read again next run.
    for name in fetched:
        state.mark_updated(name, int(now.timestamp()))
    if unread:
        # The read streams are stored and checkpointed; the run still failed.
        state.consecutive_failures += 1
        if state.consecutive_failures == 2:
            env.alerter.alert("run failed twice in a row", ALERT_REPEATED_FAILURE)
        persist()
        return 1
    state.consecutive_failures = 0
    env.alerter.clear(ALERT_REPEATED_FAILURE)
    env.alerter.clear(ALERT_TOKEN)
    env.alerter.clear(ALERT_NO_TZ)
    if not persist():
        # The data is written, but the checkpoint is not: report the run failed.
        print(counts.line(mode) + f" result=failed reason={STATE_WRITE_FAILED}")
        return 1
    env.alerter.clear(ALERT_STATE_WRITE)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="write no health records and no run state; may rewrite the token file "
        "when the provider rotates it",
    )
    parser.add_argument("--fixture", type=Path, help="API-shaped JSON file to read instead of Withings")
    args = parser.parse_args(argv)
    if args.fixture and not args.dry_run:
        parser.error("--fixture is only allowed with --dry-run")

    repo_root = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(repo_root))
    if not args.dry_run:
        from lib.daemon_runtime.checkout_identity import enforce_deploy_checkout

        enforce_deploy_checkout(
            JOB,
            Path(__file__).resolve(),
            why="Daily health import writes Withings readings to Neotoma.",
            plist_label=PLIST_LABEL,
        )
    # Loads the materialized dotenv in-process (the repo's credential path).
    import lib.daemon_runtime  # noqa: F401,E402

    environ = dict(os.environ)
    sys.path.insert(0, str(repo_root / "execution" / "scripts"))
    import session_language  # noqa: E402 — locale resolver loads the operator profile

    env = Environment(
        state_dir=default_state_dir(),
        now=lambda: datetime.now(timezone.utc),
        environ=environ,
        transport=httpx_transport,
        neotoma_factory=(lambda: LiveNeotoma()) if environ.get("NEOTOMA_BEARER_TOKEN") else None,
        alerter=NotifierAlerter(),
        fixture=args.fixture,
        locale_profile=lambda: session_language._fetch_locale_profile(timeout=HTTP_TIMEOUT),
    )
    return run(env, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
