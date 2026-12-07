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
see ``read_role_block``): while a role is blocked its Fly-bound work does not run
anywhere, while every other role runs. It has no expiry: it holds until cleared.
``launch_halt(role)`` is the one answer to "may this role launch?": the pause if
in force, else the role's block. Every point that decides a launch or a local
fallback asks it. Reaping, settlement and running jobs ask the pause only.

Fail closed: a record that exists but cannot be read or parsed counts as
paused. An expired record is not a pause. Set, clear and show it with
``execution/scripts/fly_pause.py``.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import fcntl
import json
import os
import pwd
import re
import stat
import time
from dataclasses import dataclass, field, replace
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

    # True only on ``RoleBlockState`` (a class attribute, not a field).
    is_role_block = False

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


def _read_record(
    path: Path, max_bytes: int = MAX_RECORD_BYTES
) -> bytes | PauseState | None:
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
    if st.st_size > max_bytes:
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
        raw = os.read(fd, max_bytes + 1)
    except (OSError, ValueError) as exc:
        return _unreadable(type(exc).__name__)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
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
# Room for a reason per role; a record over this is not one a writer made.
MAX_ROLE_BLOCK_BYTES = 64 * 1024
# How long a writer waits for another writer before refusing.
ROLE_BLOCK_LOCK_SECONDS = 10.0
# Matched with ``fullmatch``: ``$`` alone would accept a trailing newline.
ROLE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")
ROLE_BLOCK_COMMAND = "python3 execution/scripts/fly_role_block.py"
ROLE_BLOCK_SHOW_COMMAND = f"{ROLE_BLOCK_COMMAND} show"
ROLE_BLOCK_CLEAR_COMMAND = f"{ROLE_BLOCK_COMMAND} clear --all"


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

    is_role_block = True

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
    """The record's content. ``unreadable`` blocks every role. ``reasons`` and
    ``since`` are per role; ``reason`` is the latest one written. ``replaced``
    is set by ``block_roles`` only: roles that were already blocked."""

    roles: frozenset[str] = frozenset()
    reason: str = ""
    unreadable: bool = False
    detail: str = ""
    reasons: dict[str, str] = field(default_factory=dict)
    since: dict[str, str] = field(default_factory=dict)
    replaced: frozenset[str] = frozenset()

    def reason_for(self, role: str) -> str:
        return self.reasons.get(role, self.reason)


@dataclass(frozen=True)
class RoleUnblock:
    """What ``unblock_roles`` did. ``was_unreadable``: an unreadable record was
    removed whole, so the roles it named are unknown."""

    changed: bool
    removed: tuple[str, ...] = ()
    not_blocked: tuple[str, ...] = ()
    remaining: tuple[str, ...] = ()
    reasons: dict[str, str] = field(default_factory=dict)
    was_unreadable: bool = False


class RoleBlockUnreadable(ValueError):
    """A writer was asked to change a record it cannot read."""


def _role_unreadable(why: str) -> RoleBlock:
    return RoleBlock(unreadable=True, detail=why)


def _clean_reason(reason: object) -> str:
    if not isinstance(reason, str):
        raise ValueError("reason is not text")
    reason = " ".join(reason.split())
    reason.encode("utf-8")  # a lone surrogate cannot be shown
    if not reason or len(reason) > MAX_REASON_CHARS:
        raise ValueError("reason is empty or too long")
    return reason


def _parse_role_block(raw: bytes) -> RoleBlock:
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
        roles = data["roles"]
        if not isinstance(roles, list) or not roles or len(roles) > MAX_BLOCKED_ROLES:
            raise ValueError("roles is not a short non-empty list")
        for role in roles:
            if not isinstance(role, str) or not ROLE_NAME.fullmatch(role):
                raise ValueError("a role name is not valid")
        reason = _clean_reason(data["reason"])
        reasons = data.get("reasons", {})
        since = data.get("since", {})
        if not isinstance(reasons, dict) or not isinstance(since, dict):
            raise ValueError("reasons or since is not an object")
        reasons = {r: _clean_reason(v) for r, v in reasons.items() if r in roles}
        since = {r: v[:32] for r, v in since.items()
                 if r in roles and isinstance(v, str) and v.isprintable()}  # fmt: skip
    except Exception as exc:  # noqa: BLE001 - any invalid record blocks every role
        return _role_unreadable(f"malformed record: {type(exc).__name__}")
    return RoleBlock(
        roles=frozenset(roles), reason=reason, reasons=reasons, since=since
    )


def read_role_block(path: Path) -> RoleBlock:
    """The role block at *path*. No file: nothing blocked. Anything that is not
    a small, valid regular file: unreadable, which blocks every role (fail
    closed). Never raises."""
    try:
        raw = _read_record(Path(path), MAX_ROLE_BLOCK_BYTES)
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
        return RoleBlockState(True, None, block.reason_for(str(role)), False, str(role))
    return NOT_PAUSED


def launch_halt(role: str) -> PauseState:
    """May *role* launch Fly-bound work now? ``NOT_PAUSED`` if so; else the
    host-wide pause, else the role's block (a ``RoleBlockState``).

    The one reader for every launch and local-fallback decision. Never raises.
    """
    state = read_pause(pause_file())
    if state.paused:
        return state
    return role_block_state(role_block_file(), role)


# ── Role names ───────────────────────────────────────────────────────────────


def _skills_dirs() -> list[Path]:
    """Where a role's ``SKILL.md`` may live: this checkout, and the one
    ``ATELES_REPO_PATH`` names (where ``dispatch_role.py`` looks)."""
    dirs = [Path(__file__).resolve().parents[3] / ".claude" / "skills"]
    other = os.environ.get("ATELES_REPO_PATH", "")
    if other:
        dirs.append(Path(other) / ".claude" / "skills")
    return dirs


def lens_agent(name: str) -> str:
    """The agent that runs lens *name*, or "" when *name* is no lens."""
    try:
        import review_panel  # noqa: PLC0415 - daemon module beside this one

        return next((x.agent for x in review_panel.LENSES if x.lens == name), "")
    except Exception:  # noqa: BLE001 - a hint only; the refusal stands without it
        return ""


def role_name_problem(name: str) -> str:
    """Why *name* cannot be blocked, or "". Launches pass the agent's role name,
    so any other name would report success and hold nothing."""
    well_formed = bool(ROLE_NAME.fullmatch(name))
    if well_formed and any((d / name / "SKILL.md").is_file() for d in _skills_dirs()):
        return ""
    agent = lens_agent(name.strip().lower())
    if agent:
        return f"{name!r} is a lens, not a role; use `--role {agent}`"
    if not well_formed:
        return f"not a role name: {name!r}"
    return (f"no agent is named {name!r} (no .claude/skills/{name}/SKILL.md); "
            "--role takes the agent role name, such as pavo")  # fmt: skip


# ── Role block writers ───────────────────────────────────────────────────────


@contextlib.contextmanager
def _role_block_lock(path: Path):
    """One writer at a time, held across read, write and read-back. Readers do
    not take it: the record is replaced atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path.with_name(path.name + ".lock"), flags, 0o600)
    try:
        deadline = time.monotonic() + ROLE_BLOCK_LOCK_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise OSError(
                        f"another writer holds the role block lock for {path}"
                    ) from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)  # releases the lock


def _refuse_unreadable(block: RoleBlock) -> None:
    if block.unreadable:
        raise RoleBlockUnreadable(
            f"the role block record cannot be read ({block.detail}), so every role is "
            f"blocked; only `{ROLE_BLOCK_CLEAR_COMMAND}` lifts it"
        )


def _write_role_block(path: Path, roles: list[str], reason: str,
                      reasons: dict[str, str], since: dict[str, str]) -> None:  # fmt: skip
    record = {
        "roles": roles,
        "reason": reason,
        "reasons": {r: reasons[r] for r in roles if r in reasons},
        "since": {r: since[r] for r in roles if r in since},
    }
    text = json.dumps(record, indent=2) + "\n"
    if len(text.encode("utf-8")) > MAX_ROLE_BLOCK_BYTES:
        raise ValueError("the role block record would be too large")
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def block_roles(
    path: Path, roles: list[str], *, reason: str, now: float | None = None
) -> RoleBlock:
    """Add *roles* to the block (keeping any already there) and read it back.
    Refuses (``ValueError``) a name no agent has, an empty list, an empty or
    over-long reason, and an existing record that cannot be read."""
    now = time.time() if now is None else now
    roles = [str(r) for r in roles]
    if not roles:
        raise ValueError("name at least one role")
    for role in roles:
        problem = role_name_problem(role)
        if problem:
            raise ValueError(problem)
    reason = " ".join(reason.split())
    if not reason:
        raise ValueError("a role block needs a short reason")
    if len(reason) > MAX_REASON_CHARS:
        raise ValueError(f"reason is over {MAX_REASON_CHARS} characters")
    path = Path(path)
    with _role_block_lock(path):
        existing = read_role_block(path)
        _refuse_unreadable(existing)
        merged = sorted(set(roles) | existing.roles)
        if len(merged) > MAX_BLOCKED_ROLES:
            raise ValueError(f"more than {MAX_BLOCKED_ROLES} roles")
        reasons = {r: existing.reason_for(r) for r in existing.roles}
        reasons.update(dict.fromkeys(roles, reason))
        since = {**dict.fromkeys(roles, _render(now)), **existing.since}
        _write_role_block(path, merged, reason, reasons, since)
        block = read_role_block(path)
        if (block.unreadable or block.roles != frozenset(merged)
                or any(block.reason_for(r) != reason for r in roles)):  # fmt: skip
            raise OSError(f"role block at {path} did not read back with {roles}")
        return replace(block, replaced=frozenset(roles) & existing.roles)


def unblock_roles(path: Path, roles: list[str] | None = None) -> RoleUnblock:
    """Remove *roles* from the block, or the whole record when *roles* is None,
    and read the result back. Naming roles on a record that cannot be read is
    refused (``RoleBlockUnreadable``): only ``roles=None`` lifts it. Raises
    ``OSError`` when the record cannot be removed or rewritten."""
    path = Path(path)
    with _role_block_lock(path):
        existing = read_role_block(path)
        reasons = {r: existing.reason_for(r) for r in existing.roles}
        if roles is None:
            try:
                path.unlink()
            except FileNotFoundError:
                return RoleUnblock(False)
            _read_back_roles(path, frozenset())
            return RoleUnblock(True, removed=tuple(sorted(existing.roles)),
                               reasons=reasons, was_unreadable=existing.unreadable)  # fmt: skip
        _refuse_unreadable(existing)
        named = {str(r) for r in roles}
        removed = tuple(sorted(named & existing.roles))
        left = sorted(existing.roles - named)
        result = RoleUnblock(bool(removed), removed=removed,
                             not_blocked=tuple(sorted(named - existing.roles)),
                             remaining=tuple(left), reasons=reasons)  # fmt: skip
        if not removed:
            return result
        if left:
            _write_role_block(path, left, existing.reason, reasons, existing.since)
        else:
            path.unlink()
        _read_back_roles(path, frozenset(left))
        return result


def _read_back_roles(path: Path, expected: frozenset[str]) -> None:
    block = read_role_block(path)
    if block.unreadable or block.roles != expected:
        raise OSError(f"role block at {path} did not read back as {sorted(expected)}")
