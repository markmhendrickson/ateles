"""One host-wide switch that pauses every Fly Machines API call from this host.

The pause record is a small JSON file at ONE fixed path,
``~/.config/ateles/fly-runner-pause.json`` under the account's home directory
(``PAUSE_FILE``). It depends on no ledger, environment or dotenv setting, so
``execution/scripts/fly_pause.py`` and the daemon always mean the same file;
only a test replaces ``PAUSE_FILE``, in-process. It holds an expiry time and a
short reason. While it is in force:

* ``FlyMachinesClient._call`` (the one place every Machines API request
  goes through) refuses before any request is built, so Apis's periodic
  settlement, the reaper, launches, polls, clean-up and the status probe all
  make no Fly call;
* new launches refuse up front, minting no token and reserving nothing.

A second, narrower record blocks named ROLES only (``fly-runner-role-block.json``,
see ``read_role_block``): a blocked role's launches refuse exactly as under the
pause, while every other role runs. It has no expiry: it holds until cleared.

Fail closed: a record that exists but cannot be read or parsed counts as
paused. An expired record is not a pause. Set, clear and show it with
``execution/scripts/fly_pause.py``.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import pwd
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path

PAUSE_FILE_NAME = "fly-runner-pause.json"
DEFAULT_PAUSE_SECONDS = 3600
MAX_PAUSE_SECONDS = 12 * 3600
MAX_REASON_CHARS = 200
CLEAR_COMMAND = "python3 execution/scripts/fly_pause.py clear"
# A record ``set_pause`` writes is a few hundred bytes; anything larger is
# not one, and is not read into memory.
MAX_RECORD_BYTES = 4096
# Clock slack allowed on top of ``MAX_PAUSE_SECONDS`` for a record's expiry.
UNTIL_SLACK_SECONDS = 300
UNKNOWN_TIME = "an unknown time"


def _account_home() -> Path:
    """The account's home directory from the password database, not ``HOME``,
    so a command and a daemon run as the same user resolve the same path."""
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        return Path.home()


# The one pause record on this host. Never read from the environment; a test
# replaces it in-process (monkeypatch) to keep off the account's real file.
PAUSE_FILE = _account_home() / ".config" / "ateles" / PAUSE_FILE_NAME


def pause_file() -> Path:
    """The path every reader and writer of the pause uses."""
    return Path(PAUSE_FILE)


def _render(ts: float) -> str:
    """UTC text for *ts*; never raises (an unrenderable time is named so)."""
    try:
        return _dt.datetime.fromtimestamp(float(ts), _dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except Exception:  # noqa: BLE001 - total by contract: a message must never raise
        return UNKNOWN_TIME


@dataclass(frozen=True)
class PauseState:
    """``paused`` is the only field a caller decides on. ``until`` is None
    for an unreadable record (its expiry is unknown)."""

    paused: bool
    until: float | None = None
    reason: str = ""
    unreadable: bool = False

    def message(self) -> str:
        """The refusal text. Never raises, whatever the fields hold."""
        try:
            reason = " ".join(str(self.reason).split())[:MAX_REASON_CHARS]
            if self.unreadable or self.until is None:
                return (
                    f"Fly paused: the pause record cannot be read ({reason}); "
                    f"treated as paused until it is cleared with `{CLEAR_COMMAND}`"
                )
            return f"Fly paused until {_render(self.until)}: {reason}"
        except Exception:  # noqa: BLE001 - total by contract
            return (
                "Fly paused: the pause record cannot be read; treated as paused "
                f"until it is cleared with `{CLEAR_COMMAND}`"
            )

    def summary(self) -> str:
        """The refusal text WITHOUT the operator's free-text reason, for every
        exception and result a caller may classify (a reason such as "usage
        limit window" must never read as a provider failure). The reason is
        in the record (``fly_pause.py show``) and the log. Never raises."""
        until = self.until_text()
        if until:
            return f"Fly paused until {until} (reason: `fly_pause.py show`)"
        return (
            "Fly paused: the pause record cannot be read; treated as paused "
            f"until it is cleared with `{CLEAR_COMMAND}`"
        )

    def until_text(self) -> str:
        """The pause's end as UTC text; "" when unknown. Never raises."""
        if self.unreadable or self.until is None:
            return ""
        text = _render(self.until)
        return "" if text == UNKNOWN_TIME else text


NOT_PAUSED = PauseState(paused=False)


def _unreadable(why: str) -> PauseState:
    return PauseState(True, None, why, unreadable=True)


def _read_record(path: Path) -> bytes | PauseState | None:
    """The record's bytes; None when there is no record; an unreadable
    ``PauseState`` for anything at the path that is not a small regular file
    (a directory, a symlink, dangling or not, a FIFO, an oversized file)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return _unreadable(type(exc).__name__)
    if not stat.S_ISREG(st.st_mode):
        return _unreadable("not a regular file")
    if st.st_size > MAX_RECORD_BYTES:
        return _unreadable("record too large")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None  # removed between the two looks: cleared
    except (OSError, ValueError) as exc:
        return _unreadable(type(exc).__name__)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return _unreadable("not a regular file")
        raw = os.read(fd, MAX_RECORD_BYTES + 1)
    except (OSError, ValueError) as exc:
        return _unreadable(type(exc).__name__)
    finally:
        os.close(fd)
    if len(raw) > MAX_RECORD_BYTES:
        return _unreadable("record too large")
    return raw


def _parse(raw: bytes, now: float) -> PauseState:
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
        until = data["until"]
        reason = data["reason"]
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            raise ValueError("until is not a number")
        until = float(until)  # an over-long integer raises OverflowError
        if until != until or until in (float("inf"), float("-inf")):
            raise ValueError("until is not finite")
        if not isinstance(reason, str):
            raise ValueError("reason is not text")
        reason = " ".join(reason.split())
        reason.encode("utf-8")  # a lone surrogate cannot be shown
        if not reason or len(reason) > MAX_REASON_CHARS:
            raise ValueError("reason is empty or too long")
    except Exception as exc:  # noqa: BLE001 - any invalid record is a pause
        return _unreadable(f"malformed record: {type(exc).__name__}")
    if until <= now:
        return NOT_PAUSED
    if (
        until > now + MAX_PAUSE_SECONDS + UNTIL_SLACK_SECONDS
        or _render(until) == UNKNOWN_TIME
    ):
        # No record set_pause writes ends this late; its expiry is not trusted.
        return _unreadable("malformed record: until is beyond the 12-hour limit")
    return PauseState(True, until, reason)


def read_pause(path: Path, now: float | None = None) -> PauseState:
    """The pause in force at *path*. No file: not paused. An expired record:
    not paused. Anything else that is not a valid, current record (a file
    that cannot be read, decoded or parsed, wrong types, an expiry that is
    past the 12-hour limit or cannot be shown, a directory, a symlink, an
    oversized file): paused, unreadable (fail closed). Never raises."""
    try:
        now = time.time() if now is None else float(now)
        raw = _read_record(Path(path))
        if raw is None or isinstance(raw, PauseState):
            return NOT_PAUSED if raw is None else raw
        return _parse(raw, now)
    except Exception as exc:  # noqa: BLE001 - fail closed, never raise
        return _unreadable(type(exc).__name__)


def set_pause(path: Path, *, seconds: float = DEFAULT_PAUSE_SECONDS, reason: str,
              now: float | None = None) -> PauseState:  # fmt: skip
    """Write the pause record atomically. Refuses a duration that is not
    positive or is over ``MAX_PAUSE_SECONDS``, and an empty reason."""
    now = time.time() if now is None else now
    if not (0 < seconds <= MAX_PAUSE_SECONDS):
        raise ValueError(
            f"pause duration must be over 0 and at most {MAX_PAUSE_SECONDS}s "
            f"(12 hours); got {seconds:g}s"
        )
    reason = " ".join(reason.split())
    if not reason:
        raise ValueError("a pause needs a short reason")
    if len(reason) > MAX_REASON_CHARS:
        raise ValueError(f"reason is over {MAX_REASON_CHARS} characters")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    until = now + seconds
    record = {
        "until": until,
        "until_utc": _render(until),
        "reason": reason,
        "set_at": now,
    }
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    state = read_pause(path, now)
    if not state.paused or state.unreadable:
        raise OSError(f"pause record at {path} did not read back as a pause")
    return state


def clear_pause(path: Path) -> bool:
    """Remove the pause record (a symlink there is removed, not followed).
    True when one was removed. Raises ``OSError`` when something is at the
    path that cannot be removed, such as a directory."""
    try:
        Path(path).unlink()
    except FileNotFoundError:
        return False
    return True


# ── Role block ───────────────────────────────────────────────────────────────

ROLE_BLOCK_FILE_NAME = "fly-runner-role-block.json"
ROLE_BLOCK_FILE = _account_home() / ".config" / "ateles" / ROLE_BLOCK_FILE_NAME
MAX_BLOCKED_ROLES = 32
ROLE_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
ROLE_BLOCK_SHOW_COMMAND = "python3 execution/scripts/fly_role_block.py show"
ROLE_BLOCK_CLEAR_COMMAND = "python3 execution/scripts/fly_role_block.py clear --all"


def role_block_file() -> Path:
    """The path every reader and writer of the role block uses."""
    return Path(ROLE_BLOCK_FILE)


@dataclass(frozen=True)
class RoleBlockState(PauseState):
    """A launch refusal for one blocked role. It is a ``PauseState`` so every
    caller that already treats "Fly paused" as "nothing ran, never run it
    locally" treats a role block the same way. ``role`` is "*" when the record
    cannot be read (every role is then blocked, fail closed)."""

    role: str = ""

    def message(self) -> str:
        try:
            reason = " ".join(str(self.reason).split())[:MAX_REASON_CHARS]
            if self.unreadable:
                return (
                    f"Fly role block: the record cannot be read ({reason}); every role is "
                    f"treated as blocked until it is cleared with `{ROLE_BLOCK_CLEAR_COMMAND}`"
                )
            return f"Fly blocked for role {self.role}: {reason}"
        except Exception:  # noqa: BLE001 - total by contract
            return "Fly role block: the record cannot be read; every role is treated as blocked"

    def summary(self) -> str:
        """The refusal text without the operator's free-text reason."""
        if self.unreadable:
            return (
                "Fly role block: the record cannot be read; every role is treated as "
                f"blocked until it is cleared with `{ROLE_BLOCK_CLEAR_COMMAND}`"
            )
        return f"Fly blocked for role {self.role} (reason: `{ROLE_BLOCK_SHOW_COMMAND}`)"

    def until_text(self) -> str:
        return ""  # a role block has no end time


@dataclass(frozen=True)
class RoleBlock:
    """The record's content. ``unreadable`` blocks every role."""

    roles: frozenset[str] = frozenset()
    reason: str = ""
    unreadable: bool = False
    detail: str = ""


def _role_unreadable(why: str) -> RoleBlock:
    return RoleBlock(unreadable=True, detail=why)


def _parse_role_block(raw: bytes) -> RoleBlock:
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
        roles = data["roles"]
        reason = data["reason"]
        if not isinstance(roles, list) or not roles or len(roles) > MAX_BLOCKED_ROLES:
            raise ValueError("roles is not a short non-empty list")
        for role in roles:
            if not isinstance(role, str) or not ROLE_NAME.match(role):
                raise ValueError("a role name is not valid")
        if not isinstance(reason, str):
            raise ValueError("reason is not text")
        reason = " ".join(reason.split())
        reason.encode("utf-8")  # a lone surrogate cannot be shown
        if not reason or len(reason) > MAX_REASON_CHARS:
            raise ValueError("reason is empty or too long")
    except Exception as exc:  # noqa: BLE001 - any invalid record blocks every role
        return _role_unreadable(f"malformed record: {type(exc).__name__}")
    return RoleBlock(roles=frozenset(roles), reason=reason)


def read_role_block(path: Path) -> RoleBlock:
    """The role block at *path*. No file: nothing blocked. Anything that is not
    a small, valid regular file: unreadable, which blocks every role (fail
    closed). Never raises."""
    try:
        raw = _read_record(Path(path))
        if raw is None:
            return RoleBlock()
        if isinstance(raw, PauseState):
            return _role_unreadable(raw.reason)
        return _parse_role_block(raw)
    except Exception as exc:  # noqa: BLE001 - fail closed, never raise
        return _role_unreadable(type(exc).__name__)


def role_block_state(path: Path, role: str) -> PauseState:
    """``NOT_PAUSED`` unless *role* is blocked at *path*; then a ``RoleBlockState``."""
    block = read_role_block(path)
    if block.unreadable:
        return RoleBlockState(True, None, block.detail or "unreadable", True, "*")
    if str(role) in block.roles:
        return RoleBlockState(True, None, block.reason, False, str(role))
    return NOT_PAUSED


def block_roles(
    path: Path, roles: list[str], *, reason: str, now: float | None = None
) -> RoleBlock:
    """Add *roles* to the block (keeping any already there) and read it back.
    An unreadable existing record is replaced. Refuses a name that is not a
    role name, an empty list and an empty or over-long reason."""
    now = time.time() if now is None else now
    roles = [str(r) for r in roles]
    if not roles:
        raise ValueError("name at least one role")
    for role in roles:
        if not ROLE_NAME.match(role):
            raise ValueError(f"not a role name: {role!r}")
    reason = " ".join(reason.split())
    if not reason:
        raise ValueError("a role block needs a short reason")
    if len(reason) > MAX_REASON_CHARS:
        raise ValueError(f"reason is over {MAX_REASON_CHARS} characters")
    path = Path(path)
    existing = read_role_block(path)
    merged = sorted(
        set(roles) | (set() if existing.unreadable else set(existing.roles))
    )
    if len(merged) > MAX_BLOCKED_ROLES:
        raise ValueError(f"more than {MAX_BLOCKED_ROLES} roles")
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "roles": merged,
        "reason": reason,
        "set_at": now,
        "set_at_utc": _render(now),
    }
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    block = read_role_block(path)
    if block.unreadable or not set(roles) <= set(block.roles):
        raise OSError(f"role block at {path} did not read back with {roles}")
    return block


def unblock_roles(path: Path, roles: list[str] | None = None) -> bool:
    """Remove *roles* from the block, or the whole record when *roles* is None
    or leaves none. True when anything changed. Raises ``OSError`` when the
    record cannot be removed or rewritten."""
    path = Path(path)
    existing = read_role_block(path)
    if roles is None or existing.unreadable:
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True
    left = sorted(set(existing.roles) - {str(r) for r in roles})
    if left == sorted(existing.roles):
        return False
    if not left:
        path.unlink()
        return True
    record = {"roles": left, "reason": existing.reason, "set_at": time.time()}
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return True
