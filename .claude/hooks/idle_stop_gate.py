#!/usr/bin/env python3
"""Stop an assigned lead or desk once when it still owns movable tasks."""

import json
import os
import re
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _session_integrity as si  # noqa: E402

read_hook_input = si.read_hook_input
neotoma_credentials = si.neotoma_credentials

GATED_LAST_WORDS = {"lead", "desk"}
EXEMPT_ROLE_WORDS = {("decisions", "desk"), ("swarm", "coordinator")}
_HELD = {"awaiting_approval", "approved", "queued", "executing"}
_RECORD_ID = re.compile(r"ent_[0-9a-f]{24}\Z")
_LIMIT = 25
_MAX_ROWS = 200
_MAX_BYTES = 4_000_000
_HOOK_SECONDS = 20
_REPEAT_SECONDS = 4 * 60 * 60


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
        return (visible(role),
                owner.strip() if owner is not None else None)
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise ValueError("role record unreadable or invalid") from exc


def _read_json(request: urllib.request.Request, deadline: float) -> dict:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("20-second hook limit exceeded")
    opener = urllib.request.build_opener(si._NoRedirectHandler)
    with opener.open(request, timeout=min(5, remaining)) as response:
        raw = response.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("4 MB response limit exceeded")
    if time.monotonic() > deadline:
        raise ValueError("20-second hook limit exceeded")
    value = json.loads(raw)
    if time.monotonic() > deadline:
        raise ValueError("20-second hook limit exceeded")
    if not isinstance(value, dict):
        raise ValueError("unreadable response")
    return value


def query_owned_tasks(owner: str, base: str, bearer: str, status: str,
                      deadline: float, today: str | None = None) -> list[dict]:
    """Read bounded pages; a task changing between pages can be missed until the next stop."""
    rows = []
    expected_total = None
    while True:
        filters = {
            "assigned_to": {"op": "eq", "value": owner},
            "status": {"op": "eq", "value": status},
        }
        if today is not None:
            filters["due_date"] = {"op": "lte", "value": today}
        body = {
            "entity_type": "task", "include_snapshots": True,
            "limit": _LIMIT, "offset": len(rows), "sort_by": "entity_id",
            "snapshot_filters": filters,
        }
        request = urllib.request.Request(
            base.rstrip("/") + "/entities/query", data=json.dumps(body).encode(),
            method="POST", headers={
                "Authorization": f"Bearer {bearer}", "Content-Type": "application/json",
            },
        )
        data = _read_json(request, deadline)
        page = data.get("entities")
        total = data.get("total")
        if (not isinstance(page, list) or type(total) is not int or total < 0
                or total > _MAX_ROWS or (expected_total is not None and total != expected_total)
                or data.get("offset", len(rows)) != len(rows)
                or (rows and "offset" not in data)
                or len(page) != min(_LIMIT, total - len(rows))):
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


def owner_has_any_task(owner: str, base: str, bearer: str, deadline: float) -> bool:
    body = {"entity_type": "task", "include_snapshots": True, "limit": 1,
            "offset": 0, "sort_by": "entity_id", "snapshot_filters": {
                "assigned_to": {"op": "eq", "value": owner},
            }}
    request = urllib.request.Request(
        base.rstrip("/") + "/entities/query", data=json.dumps(body).encode(),
        method="POST", headers={
            "Authorization": f"Bearer {bearer}", "Content-Type": "application/json",
        },
    )
    data = _read_json(request, deadline)
    page = data.get("entities")
    total = data.get("total")
    if (not isinstance(page, list) or type(total) is not int or total < 0
            or len(page) != min(1, total) or data.get("offset", 0) != 0):
        raise ValueError("owner existence read incomplete")
    if page:
        row = page[0]
        if (not isinstance(row, dict) or not isinstance(row.get("entity_id"), str)
                or not row["entity_id"].strip() or not isinstance(row.get("snapshot"), dict)):
            raise ValueError("owner existence row unreadable")
        snapshot = row["snapshot"]
        if "snapshot" in snapshot:
            snapshot = snapshot["snapshot"]
        if not isinstance(snapshot, dict) or snapshot.get("assigned_to") != owner:
            raise ValueError("owner existence row unreadable or assigned to another owner")
    return bool(page)


def read_reference(identifier: str, base: str, bearer: str, deadline: float) -> dict:
    request = urllib.request.Request(
        base.rstrip("/") + "/entities/" + identifier,
        headers={"Authorization": f"Bearer {bearer}"},
    )
    data = _read_json(request, deadline)
    if any(data.get(key) for key in ("error", "error_code", "errors", "detail")):
        raise ValueError("unreadable referenced entity")
    entity = data.get("entity", data)
    if (not isinstance(entity, dict) or not isinstance(entity.get("snapshot"), dict)
            or entity.get("entity_id", identifier) != identifier):
        raise ValueError("unreadable referenced entity")
    return entity


def _has_blocker(value: str) -> bool:
    blank_symbols = {"\u115f", "\u1160", "\u2800", "\u3164", "\uffa0"}
    return any(unicodedata.category(char)[0] in "LNPS" and char not in blank_symbols
               for char in value)


def _movable(row: dict, owner: str, base: str, bearer: str, deadline: float,
             today: str) -> tuple[bool, str]:
    if not isinstance(row, dict) or not isinstance(row.get("snapshot"), dict):
        raise ValueError("unreadable task snapshot")
    snapshot = row["snapshot"]
    if "snapshot" in snapshot:
        if not isinstance(snapshot["snapshot"], dict):
            raise ValueError("unreadable nested task snapshot")
        snapshot = snapshot["snapshot"]
    if snapshot.get("assigned_to") != owner:
        raise ValueError("task owner differs from filtered owner")
    status = snapshot.get("status")
    if status in _HELD:
        raise ValueError("task status differs from filtered status")
    if status not in {"pending", "in_progress"}:
        raise ValueError("unrecognized task state")
    due = snapshot.get("due_date")
    if status == "pending":
        if not isinstance(due, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
            raise ValueError("pending task due date unreadable")
        if due > today:
            raise ValueError("pending task due date differs from filter")
    blocker = snapshot.get("blocked_reason")
    if blocker is not None and not isinstance(blocker, str):
        raise ValueError("unreadable task blocker")
    card = snapshot.get("decision_request")
    if card is not None:
        if not isinstance(card, str) or not _RECORD_ID.fullmatch(card):
            raise ValueError("decision request identifier unreadable")
        reference = read_reference(card, base, bearer, deadline)
        if reference.get("entity_id") != card or reference.get("entity_type") != "decision_request":
            raise ValueError("decision request record unreadable")
        if reference["snapshot"].get("status") == "open":
            return False, ""
    if isinstance(blocker, str) and _has_blocker(blocker):
        return False, ""
    return True, "in progress" if status == "in_progress" else f"due {due}"


def _block(reason: str) -> int:
    print(json.dumps({"decision": "block", "reason": reason}))
    sys.stderr.write(reason + "\n")
    return 2


def _refuse(session_id: str, role: str, owner: str, reason_key: str,
            identifiers: list[str], message: str) -> int:
    """Suppress only a recent refusal for this session, role, owner, reason and IDs."""
    path = si.state_path(session_id + "-idle-stop")
    now = time.time()
    ids = sorted(set(identifiers))
    try:
        if path.exists() or path.is_symlink():
            if path.is_symlink() or path.stat().st_size > 32_000:
                raise ValueError("unreadable refusal state")
            state = json.loads(path.read_text(encoding="utf-8"))
            at = state.get("at")
            old_ids = state.get("task_ids")
            if (state.get("session_id") == session_id and state.get("role") == role
                    and state.get("owner") == owner and state.get("reason") == reason_key
                    and type(at) in (int, float) and 0 <= now - at < _REPEAT_SECONDS
                    and isinstance(old_ids, list) and all(isinstance(item, str) for item in old_ids)
                    and set(ids).issubset(old_ids)):
                return 0
    except (OSError, ValueError, TypeError, AttributeError):
        pass  # Unknown receipt state must refuse again.
    payload = {"session_id": session_id, "role": role, "owner": owner,
               "reason": reason_key, "task_ids": ids, "at": now}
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
    return _block(message)


def _invalid_refusal_state(session_id: str) -> bool:
    path = si.state_path(session_id + "-idle-stop")
    try:
        if not path.exists() and not path.is_symlink():
            return False
        if path.is_symlink() or path.stat().st_size > 32_000:
            return True
        state = json.loads(path.read_text(encoding="utf-8"))
        at = state.get("at")
        return (state.get("session_id") != session_id
                or not isinstance(state.get("role"), str)
                or not isinstance(state.get("owner"), str)
                or not isinstance(state.get("reason"), str)
                or not isinstance(state.get("task_ids"), list)
                or any(not isinstance(item, str) for item in state["task_ids"])
                or type(at) not in (int, float) or at > time.time())
    except (OSError, ValueError, TypeError, AttributeError):
        return True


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
        if _invalid_refusal_state(session_id):
            return _refuse(session_id, role, owner, "state invalid", [],
                           "Owned task state is unknown: refusal state is unreadable or future-dated.")
        try:
            base, bearer = neotoma_credentials()
            if not _credentials_valid(base, bearer):
                return _refuse(session_id, role, owner, "credentials", [],
                    "Owned task state is unknown: task read could not be made "
                    "because Neotoma credentials are missing or malformed."
                )
            today = datetime.now(ZoneInfo("Europe/Madrid")).date().isoformat()
            active = query_owned_tasks(owner, base, bearer, "in_progress", deadline)
            due = query_owned_tasks(owner, base, bearer, "pending", deadline, today)
            if not active and not due and not owner_has_any_task(owner, base, bearer, deadline):
                return _refuse(session_id, role, owner, "owner missing", [],
                               f"No task is assigned to '{owner}'. Set task_owner in the role record.")
            pending = []
            for row, expected in [(row, "in_progress") for row in active] + [
                (row, "pending") for row in due
            ]:
                snapshot = row.get("snapshot", {})
                if isinstance(snapshot, dict):
                    snapshot = snapshot.get("snapshot", snapshot)
                if not isinstance(snapshot, dict) or snapshot.get("status") != expected:
                    raise ValueError("task status differs from filter")
                movable, why = _movable(row, owner, base, bearer, deadline, today)
                if movable:
                    pending.append((row["entity_id"], why))
            if time.monotonic() > deadline:
                raise ValueError("20-second hook limit exceeded")
            if not pending:
                return 0
            identifiers = sorted(identifier for identifier, _ in pending)
            named = sorted(pending)[:3]
            others = len(pending) - len(named)
            reason = "Owned tasks still need movement: " + ", ".join(
                f"{identifier} ({why})" for identifier, why in named
            ) + (f" and {others} others" if others else "")
            return _refuse(session_id, role, owner, "movable", identifiers,
                           reason + ". Move them or record a blocker on each task before ending the turn.")
        except Exception as exc:  # noqa: BLE001 — activated gate cannot trust a partial read
            detail = str(exc)
            limit = detail if "limit" in detail else "Neotoma is unreachable or the task response is unreadable or incomplete"
            return _refuse(session_id, role, owner, "unknown: " + limit, [],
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
