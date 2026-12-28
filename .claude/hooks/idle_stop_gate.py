#!/usr/bin/env python3
"""Stop an assigned lead or desk once when it still owns movable tasks."""

import json
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _session_integrity as si  # noqa: E402

read_hook_input = si.read_hook_input
neotoma_credentials = si.neotoma_credentials

GATED_LAST_WORDS = {"lead", "desk"}
EXEMPT_ROLE_WORDS = {("decisions", "desk"), ("swarm", "coordinator")}
# A task in WORKING always counts; one in READY counts from its due date on.
WORKING = ("in_progress",)
READY = ("open", "pending", "proposed", "ready", "requested", "scheduled", "todo")
# Every other state in use: held, waiting on someone, or finished. A test keeps this
# in step with TaskStatus. A state in none of the three lists refuses as unknown.
RESTING = (
    "approved", "awaiting_approval", "awaiting_input", "awaiting_review", "backlog",
    "blocked", "canceled", "cancelled", "complete", "completed", "declined", "deferred",
    "done", "executing", "failed", "finished", "in_review", "on_hold", "parked", "queued",
    "rejected", "replaced", "review", "routed", "superseded", "verified", "waiting",
)
_RECORD_ID = re.compile(r"ent_[0-9a-f]{24}\Z")
_LIMIT = 100  # A read takes about 1.5 seconds whatever its size: eight at most fit the limit.
_MAX_ROWS = 200
_MAX_BYTES = 4_000_000
_HOOK_SECONDS = 20
_REPEAT_SECONDS = 4 * 60 * 60
_YEARS_AHEAD = 3


def visible(value: str) -> str:
    """Text without invisible format characters, trimmed at both ends."""
    return "".join(c for c in value if unicodedata.category(c) != "Cf").strip()


def role_kind(role: str) -> str:
    """'paragraph', 'exempt', 'gated' or 'other' for the text of a role record."""
    text = visible(role)
    if len(text) > 60 or len(text.splitlines()) > 1:
        return "paragraph"
    words = tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))
    if words in EXEMPT_ROLE_WORDS:
        return "exempt"
    return "gated" if words and words[-1] in GATED_LAST_WORDS else "other"


def read_assigned_role(session_id: str) -> tuple[str, str | None] | None:
    """Return None only when this session has no role record."""
    path = si.state_path(session_id + "-role")
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            return None  # any other lookup error leaves the record unknown
        if path.stat().st_size > 4096:
            raise ValueError("role record oversized")
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError("role record is not an object")
        if record.get("session_id") != session_id:
            raise ValueError("role record session differs")
        role = record.get("role")
        identifier = record.get("record")
        if (not isinstance(role, str) or not visible(role) or len(role) > 600
                or not isinstance(identifier, str) or not _RECORD_ID.fullmatch(identifier)):
            raise ValueError("role record invalid")
        owner = record.get("task_owner")
        if owner is not None and (not isinstance(owner, str) or not owner.strip()
                                  or len(owner) > 200 or "\n" in owner or "\r" in owner):
            raise ValueError("task owner invalid")
        return visible(role), owner
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise ValueError("role record unreadable or invalid") from exc


def _within_limit(deadline: float, read):
    """What read() returns, or an error at the deadline whatever it still waits for.

    A socket timeout starts again with every byte and does not cover a name lookup, so
    the read runs in a daemon thread, which ends with the process.
    """
    outcome: list[tuple] = []

    def work() -> None:
        try:
            outcome.append((read(), None))
        except Exception as exc:  # noqa: BLE001 — handed to the caller below
            outcome.append((None, exc))

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(max(0, deadline - time.monotonic()))
    if not outcome:
        raise ValueError(f"{_HOOK_SECONDS}-second hook limit exceeded")
    value, error = outcome[0]
    if error is not None:
        raise error
    return value


def _read_json(request: urllib.request.Request) -> dict:
    opener = urllib.request.build_opener(si._NoRedirectHandler)
    with opener.open(request, timeout=5) as response:
        raw = response.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("4 MB response limit exceeded")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("unreadable response")
    return value


def _query(owner: str, base: str, bearer: str, filters: dict, limit: int,
           offset: int) -> tuple[list, int]:
    """One page of the owner's tasks and the total, or an error if either is unclear."""
    body = {
        "entity_type": "task", "include_snapshots": True,
        "limit": limit, "offset": offset, "sort_by": "entity_id",
        "snapshot_filters": {"assigned_to": {"op": "eq", "value": owner}, **filters},
    }
    data = _read_json(urllib.request.Request(
        base.rstrip("/") + "/entities/query", data=json.dumps(body).encode(),
        method="POST", headers={
            "Authorization": f"Bearer {bearer}", "Content-Type": "application/json",
        },
    ))
    page, total, at = data.get("entities"), data.get("total"), data.get("offset")
    if (not isinstance(page, list) or type(total) is not int or total < 0
            or type(at) is not int or at != offset
            or len(page) != max(0, min(limit, total - offset))):
        raise ValueError("task read incomplete")
    return page, total


def count_owned_tasks(owner: str, base: str, bearer: str,
                      states: tuple[str, ...] | None = None) -> int:
    filters = {} if states is None else {"status": {"op": "in", "value": list(states)}}
    return _query(owner, base, bearer, filters, 1, 0)[1]


def later_days(today: date) -> list[str]:
    """Every calendar day after today, up to the same day three years on."""
    try:
        last = today.replace(year=today.year + _YEARS_AHEAD)
    except ValueError:  # 29 February has no such day
        last = date(today.year + _YEARS_AHEAD, 2, 28)
    return [(today + timedelta(days=n)).isoformat() for n in range(1, (last - today).days + 1)]


def count_unreadable_later_dates(owner: str, base: str, bearer: str, today: str) -> int:
    """READY tasks whose due date sorts after today as text but is no calendar day ahead.

    The server compares text, so "soon" or "2026-9-1" would pass as a later date.
    """
    after, readable = (
        _query(owner, base, bearer,
               {"status": {"op": "in", "value": list(READY)}, "due_date": rule}, 1, 0)[1]
        for rule in ({"op": "gt", "value": today},
                     {"op": "in", "value": later_days(date.fromisoformat(today))})
    )
    return after - readable


def query_owned_tasks(owner: str, base: str, bearer: str, states: tuple[str, ...],
                      today: str | None = None) -> list[dict]:
    """Read bounded pages; a task changing between pages can be missed until the next stop."""
    filters = {"status": {"op": "in", "value": list(states)}}
    if today is not None:
        filters["due_date"] = {"op": "lte", "value": today}
    rows: list[dict] = []
    expected_total = None
    while True:
        page, total = _query(owner, base, bearer, filters, _LIMIT, len(rows))
        if total > _MAX_ROWS or (expected_total is not None and total != expected_total):
            raise ValueError("200-row query limit or task read incomplete")
        identifiers = [row.get("entity_id") for row in page if isinstance(row, dict)]
        if (len(identifiers) != len(page)
                or any(not isinstance(value, str) or not value for value in identifiers)
                or len(set(identifiers)) != len(identifiers)
                or set(identifiers).intersection(row["entity_id"] for row in rows)):
            raise ValueError("task read contains an unreadable or repeated row")
        rows.extend(page)
        expected_total = total
        if len(rows) == total:
            return rows


def _has_blocker(value: str) -> bool:
    blank_symbols = {"\u115f", "\u1160", "\u2800", "\u3164", "\uffa0"}
    return any(unicodedata.category(char)[0] in "LNPS" and char not in blank_symbols
               for char in value)


def _movable(row: dict, owner: str, states: tuple[str, ...],
             today: str) -> tuple[bool | None, str]:
    """Whether the task is movable and why; None when its due date cannot be read."""
    snapshot = row.get("snapshot")
    if isinstance(snapshot, dict) and "snapshot" in snapshot:
        snapshot = snapshot["snapshot"]
    if not isinstance(snapshot, dict):
        raise ValueError("unreadable task snapshot")
    if snapshot.get("assigned_to") != owner or snapshot.get("status") not in states:
        raise ValueError("task differs from the filter")
    why = "in progress"
    if states == READY:
        due = snapshot.get("due_date")
        try:
            readable = date.fromisoformat(due).isoformat() == due
        except (TypeError, ValueError):
            readable = False
        if not readable:
            return None, f"the due date of {row['entity_id']} is not a day like {today}"
        if due > today:
            raise ValueError("task differs from the filter")
        why = f"due {due}"
    blocker = snapshot.get("blocked_reason")
    if blocker is not None and not isinstance(blocker, str):
        raise ValueError("unreadable task blocker")
    return not (blocker and _has_blocker(blocker)), why


def read_owned_state(owner: str, base: str, bearer: str,
                     today: str) -> tuple[int, list[tuple[str, str]], list[str]]:
    """Everything the decision needs: all tasks, the movable ones, and what stays unknown."""
    total = count_owned_tasks(owner, base, bearer)
    movable, unknown = [], []
    if total == 0:
        return total, movable, unknown
    for states, until in ((WORKING, None), (READY, today)):
        for row in query_owned_tasks(owner, base, bearer, states, until):
            answer, why = _movable(row, owner, states, today)
            if answer is None:
                unknown.append(why)
            elif answer:
                movable.append((row["entity_id"], why))
    unknown = [_first_three(unknown) + "; correct the date or remove it"] if unknown else []
    listed = count_owned_tasks(owner, base, bearer, WORKING + READY + RESTING)
    if listed != total:
        unknown.append(
            f"'{owner}' owns {total} tasks and {listed} of them have a status this gate knows; "
            "give the others a usual status, such as open, in_progress or done")
    later = count_unreadable_later_dates(owner, base, bearer, today)
    if later:
        unknown.append(
            f"{abs(later)} tasks of '{owner}' have a due date that is not a day like {today}, "
            "or is over three years away; correct the date or remove it")
    return total, movable, unknown


def _first_three(items: list[str]) -> str:
    others = len(items) - 3
    return ", ".join(items[:3]) + (f" and {others} others" if others > 0 else "")


def _block(reason: str) -> int:
    print(json.dumps({"decision": "block", "reason": reason}))
    sys.stderr.write(reason + "\n")
    return 2


def _already_refused(session_id: str, role: str, owner: str, identifiers: list[str]) -> bool:
    """True when this session, role and owner was refused for these tasks under four hours ago."""
    path = si.state_path(session_id + "-idle-stop")
    try:
        if path.is_symlink() or path.stat().st_size > 32_000:
            return False
        state = json.loads(path.read_text(encoding="utf-8"))
        at, old_ids = state["at"], state["task_ids"]
        return (state["session_id"] == session_id and state["role"] == role
                and state["owner"] == owner and type(at) in (int, float)
                and 0 <= time.time() - at < _REPEAT_SECONDS
                and isinstance(old_ids, list) and all(isinstance(item, str) for item in old_ids)
                and set(identifiers).issubset(old_ids))
    except (OSError, ValueError, TypeError, KeyError):
        return False  # An unreadable receipt proves nothing, so refuse again.


def _record_refusal(session_id: str, role: str, owner: str, identifiers: list[str]) -> None:
    path = si.state_path(session_id + "-idle-stop")
    payload = {"session_id": session_id, "role": role, "owner": owner,
               "task_ids": identifiers, "at": time.time()}
    temp_path = None
    try:
        fd, name = tempfile.mkstemp(prefix="idle-stop-", dir=path.parent)
        temp_path = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    except OSError:
        pass  # Failed persistence cannot turn a refusal into a pass.
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _credentials_valid(base: str, bearer: str) -> bool:
    if (not isinstance(base, str) or not isinstance(bearer, str)
            or not base.strip() or not bearer.strip()
            or any(char.isspace() for char in base + bearer)
            or si.credentials_have_control_char(base, bearer)):
        return False
    try:
        parsed = urllib.parse.urlsplit(base)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme in {"http", "https"} and bool(host)
            and (port is None or port > 0)
            and not parsed.username and not parsed.password and not parsed.query
            and not parsed.fragment)


def _unknown_role() -> int:
    return _block(
        "Owned task state is unknown: task read could not be made "
        "because the role record is unreadable or invalid."
    )


def _unknown_event() -> int:
    try:
        has_role_record = any(path.name.endswith("-role.json")
                              for path in si.state_dir().iterdir())
    except Exception:  # noqa: BLE001 — absence cannot be established
        has_role_record = True
    if has_role_record:
        return _block(
            "Owned task state is unknown: task read could not be made "
            "because the session ID is unavailable or the event is unreadable."
        )
    sys.stderr.write("Stop gate warning: session ID unavailable; no role records found.\n")
    return 0


def main() -> int:
    deadline = time.monotonic() + _HOOK_SECONDS
    try:
        event = read_hook_input()
    except Exception:  # noqa: BLE001 — event cannot identify the session
        return _unknown_event()
    if not isinstance(event, dict):
        return _unknown_event()
    # Claude Code sets this on a Stop event after a hook refused once in the turn.
    if event.get("stop_hook_active") is True:
        return 0
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return _unknown_event()
    try:
        assignment = read_assigned_role(session_id)
    except Exception:  # noqa: BLE001 — role lookup cannot establish absence
        return _unknown_role()
    try:
        if assignment is None:
            return 0
        role, task_owner = assignment
        kind = role_kind(role)
        if kind == "paragraph":
            sys.stderr.write("Stop gate warning: role record needs a short role name.\n")
            return 0
        if kind != "gated":
            return 0
        role = " ".join(role.split())
        owner = task_owner or role + " session"
        try:
            base, bearer = neotoma_credentials()
            if not _credentials_valid(base, bearer):
                return _block(
                    "Owned task state is unknown: task read could not be made "
                    "because Neotoma credentials are missing or malformed."
                )
            today = datetime.now(ZoneInfo("Europe/Madrid")).date().isoformat()
            total, movable, unknown = _within_limit(
                deadline, lambda: read_owned_state(owner, base, bearer, today))
            if total == 0:
                return _block(f"No task is assigned to '{owner}'. Set task_owner in the role record.")
            # A turn is refused once, so the one refusal names everything that was found.
            reasons = []
            if unknown:
                reasons.append("Owned task state is unknown: " + "; ".join(unknown) + ".")
            identifiers = sorted(identifier for identifier, _ in movable)
            if movable and not _already_refused(session_id, role, owner, identifiers):
                _record_refusal(session_id, role, owner, identifiers)
                named = _first_three([f"{identifier} ({why})" for identifier, why in sorted(movable)])
                reasons.append("Owned tasks still need movement: " + named
                               + ". Move them or record a blocker on each task before ending the turn.")
            return _block(" ".join(reasons)) if reasons else 0
        except Exception as exc:  # noqa: BLE001 — activated gate cannot trust a partial read
            detail = str(exc)
            limit = detail if "limit" in detail else "Neotoma is unreachable or the task response is unreadable or incomplete"
            return _block(
                "Owned task state is unknown: task read could not be made "
                "because " + limit + "."
            )
    except Exception:  # noqa: BLE001 — role was found, so unknown stays closed
        return _block(
            "Owned task state is unknown: task read could not be made "
            "because Neotoma is unreachable or the task response is unreadable or incomplete."
        )


if __name__ == "__main__":
    sys.exit(main())
