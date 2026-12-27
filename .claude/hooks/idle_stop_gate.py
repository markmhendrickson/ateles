#!/usr/bin/env python3
"""Stop an assigned lead or desk once when it still owns movable tasks."""

import json
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _session_integrity as si  # noqa: E402

read_hook_input = si.read_hook_input
neotoma_credentials = si.neotoma_credentials

# Only these assigned role suffixes activate the gate; other roles stay exempt.
GATED_ROLE_SUFFIXES = (" lead", " desk")
_EXEMPT_ROLES = {"Decisions desk", "Swarm coordinator"}
_OPEN = {"pending", "in_progress"}
_HELD = {"awaiting_approval", "approved", "queued", "executing"}
_ENTITY_ID = re.compile(r"ent_[A-Za-z0-9_]+\Z")
_RECORD_ID = re.compile(r"ent_[0-9a-f]{24}\Z")
_LIMIT = 25
_MAX_ROWS = 100


def normalize_role(value: str) -> str:
    """Use one exact-case spelling for the role record and task owner filter."""
    return " ".join(value.split())


def read_assigned_role(session_id: str) -> str | None:
    """Return None only when this session has no role record."""
    path = si.state_path(session_id + "-role")
    try:
        if not path.exists() and not path.is_symlink():
            return None
        if path.stat().st_size > 4096:
            raise ValueError("role record oversized")
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError("role record is not an object")
        if record.get("session_id") != session_id:
            raise ValueError("role record session differs")
        role = record.get("role")
        identifier = record.get("record")
        if (not isinstance(role, str) or not role.strip() or len(role) > 600
                or not isinstance(identifier, str) or not _RECORD_ID.fullmatch(identifier)):
            raise ValueError("role record invalid")
        return normalize_role(role)
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise ValueError("role record unreadable or invalid") from exc


def _read_json(request: urllib.request.Request) -> dict:
    opener = urllib.request.build_opener(si._NoRedirectHandler)
    with opener.open(request, timeout=5) as response:
        raw = response.read(256_001)
    if len(raw) > 256_000:
        raise ValueError("response too large")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("unreadable response")
    return value


def query_owned_tasks(owner: str, base: str, bearer: str) -> list[dict]:
    """Read every bounded page and reject partial, repeated or drifting results."""
    rows = []
    expected_total = None
    while True:
        body = {
            "entity_type": "task", "include_snapshots": True,
            "limit": _LIMIT, "offset": len(rows),
            "snapshot_filters": {
                "assigned_to": {"op": "eq", "value": owner},
                "status": {"op": "in", "value": sorted(_OPEN)},
            },
        }
        request = urllib.request.Request(
            base.rstrip("/") + "/entities/query", data=json.dumps(body).encode(),
            method="POST", headers={
                "Authorization": f"Bearer {bearer}", "Content-Type": "application/json",
            },
        )
        data = _read_json(request)
        page = data.get("entities")
        total = data.get("total")
        if (not isinstance(page, list) or type(total) is not int or total < 0
                or total > _MAX_ROWS or (expected_total is not None and total != expected_total)
                or data.get("offset", len(rows)) != len(rows)
                or (rows and "offset" not in data)
                or len(page) != min(_LIMIT, total - len(rows))):
            raise ValueError("task read incomplete")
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


def read_reference(identifier: str, base: str, bearer: str) -> dict:
    request = urllib.request.Request(
        base.rstrip("/") + "/entities/" + identifier,
        headers={"Authorization": f"Bearer {bearer}"},
    )
    data = _read_json(request)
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


def _movable(row: dict, owner: str, base: str, bearer: str) -> bool:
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
        return False
    if status not in _OPEN:
        raise ValueError("unrecognized task state")
    blocker = snapshot.get("blocked_reason")
    if blocker is not None and not isinstance(blocker, str):
        raise ValueError("unreadable task blocker")
    if isinstance(blocker, str) and _has_blocker(blocker):
        return False
    card = snapshot.get("decision_request")
    if isinstance(card, str) and _ENTITY_ID.fullmatch(card):
        reference = read_reference(card, base, bearer)
        if (reference.get("entity_id") == card
                and reference.get("entity_type") == "decision_request"
                and reference["snapshot"].get("status") == "open"):
            return False
    return True


def _block(reason: str) -> int:
    print(json.dumps({"decision": "block", "reason": reason}))
    sys.stderr.write(reason + "\n")
    return 2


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
    try:
        event = read_hook_input()
    except Exception:  # noqa: BLE001 — event cannot identify the session
        return _unknown_event()
    if not isinstance(event, dict):
        return _unknown_event()
    if event.get("stop_hook_active") is True:
        return 0
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return _unknown_event()
    try:
        role = read_assigned_role(session_id)
    except Exception:  # noqa: BLE001 — role lookup cannot establish absence
        return _unknown_role()
    try:
        if role is None or role in _EXEMPT_ROLES or not role.endswith(GATED_ROLE_SUFFIXES):
            return 0
        try:
            base, bearer = neotoma_credentials()
            if not _credentials_valid(base, bearer):
                return _block(
                    "Owned task state is unknown: task read could not be made "
                    "because Neotoma credentials are missing or malformed."
                )
            owner = normalize_role(role) + " session"
            rows = query_owned_tasks(owner, base, bearer)
            pending = [row for row in rows if _movable(row, owner, base, bearer)]
            if not pending:
                return 0
            identifiers = [row["entity_id"] for row in pending[:3]]
            return _block(
                "Owned tasks still need movement: " + ", ".join(identifiers)
                + ". Move them or record a blocker on each task before ending the turn."
            )
        except Exception:  # noqa: BLE001 — activated gate cannot trust a partial read
            return _block(
                "Owned task state is unknown: task read could not be made "
                "because Neotoma is unreachable or the task response is unreadable or incomplete."
            )
    except Exception:  # noqa: BLE001 — role was found, so unknown stays closed
        return _block(
            "Owned task state is unknown: task read could not be made "
            "because Neotoma is unreachable or the task response is unreadable or incomplete."
        )


if __name__ == "__main__":
    sys.exit(main())
