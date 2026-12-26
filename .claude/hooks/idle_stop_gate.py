#!/usr/bin/env python3
"""Stop once when a lead or desk still owns movable work in Neotoma.

Only an exact local assigned-role record can activate this gate. Task reads
are bounded; once activated, an unclear read refuses Stop. The Stop retry is
always allowed.
"""

import json
import re
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _session_integrity as si  # noqa: E402
from reinject_working_method import assigned_role  # noqa: E402

read_hook_input = si.read_hook_input
neotoma_credentials = si.neotoma_credentials

_LIMIT = 25
_MAX_ROWS = 100
_ROLE = re.compile(r"^([A-Za-z][A-Za-z ]{0,55} (?:lead|desk))(?=$|\s*[-—:;,])", re.I)
_HELD = {"awaiting_approval", "approved", "queued", "executing"}
_OPEN = {"pending", "in_progress"}
_ENTITY_ID = re.compile(r"^ent_[A-Za-z0-9_]+$")
_WATCHER = re.compile(r"(?:^|\n)\s*watcher_id:\s*(ent_[A-Za-z0-9_]+)\s*(?:\n|$)")


def _owner(role: str) -> str | None:
    match = _ROLE.match(" ".join(role.split()))
    if not match:
        return None
    name = match.group(1).strip()
    if name.casefold() == "decisions desk" or "coordinator" in name.casefold():
        return None
    return name + " session"


def query_owned_tasks(owner: str, base: str, bearer: str) -> list[dict]:
    """Use a server-side assignee and status filter; reject truncated reads."""
    body = {
        "entity_type": "task",
        "include_snapshots": True,
        "limit": _LIMIT,
        "snapshot_filters": {
            "assigned_to": {"op": "eq", "value": owner},
            "status": {"op": "in", "value": sorted(_OPEN)},
        },
    }
    # The shared integrity helper uses this same redirect refusal for outbound
    # authenticated requests. A redirect must never forward Authorization.
    opener = urllib.request.build_opener(si._NoRedirectHandler)
    rows = []
    expected_total = None
    while True:
        body["offset"] = len(rows)
        req = urllib.request.Request(
            base.rstrip("/") + "/entities/query",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
        )
        with opener.open(req, timeout=5) as response:
            data = json.loads(response.read(256_000))
        if not isinstance(data, dict) or not isinstance(data.get("entities"), list):
            raise ValueError("unreadable task response")
        page = data["entities"]
        total = data.get("total")
        if (type(total) is not int or total < 0 or total > _MAX_ROWS
                or (expected_total is not None and total != expected_total)
                or data.get("offset", len(rows)) != len(rows)
                or (rows and "offset" not in data)
                or len(page) != min(_LIMIT, total - len(rows))):
            raise ValueError("task read incomplete")
        prior_ids = {row["entity_id"] for row in rows}
        page_ids = [row.get("entity_id") for row in page if isinstance(row, dict)]
        if (len(page_ids) != len(page)
                or any(not isinstance(identifier, str) or not identifier for identifier in page_ids)
                or len(set(page_ids)) != len(page_ids)
                or any(identifier in prior_ids for identifier in page_ids)):
            raise ValueError("task read contains an unreadable or repeated row")
        expected_total = total
        rows.extend(page)
        if len(rows) == total:
            return rows


def read_reference(identifier: str, base: str, bearer: str) -> dict:
    """Read a referenced entity through the same bounded, no-redirect client."""
    req = urllib.request.Request(
        base.rstrip("/") + "/entities/" + identifier,
        headers={"Authorization": f"Bearer {bearer}"},
    )
    opener = urllib.request.build_opener(si._NoRedirectHandler)
    with opener.open(req, timeout=5) as response:
        data = json.loads(response.read(256_000))
    if not isinstance(data, dict) or any(data.get(key) for key in (
            "error", "error_code", "errors", "detail")):
        raise ValueError("unreadable referenced entity")
    entity = data.get("entity", data)
    if not isinstance(entity, dict) or not isinstance(entity.get("snapshot"), dict):
        raise ValueError("unreadable referenced entity")
    if entity.get("entity_id", identifier) != identifier:
        raise ValueError("referenced entity differs from requested id")
    return entity


def _movable(row: dict, owner: str, base: str, bearer: str) -> bool:
    if not isinstance(row, dict):
        raise ValueError("unreadable task row")
    snap = row.get("snapshot")
    if not isinstance(snap, dict):
        raise ValueError("unreadable task snapshot")
    if "snapshot" in snap and not isinstance(snap["snapshot"], dict):
        raise ValueError("unreadable nested task snapshot")
    if isinstance(snap.get("snapshot"), dict):
        snap = snap["snapshot"]
    if not isinstance(snap.get("assigned_to"), str) or not isinstance(snap.get("status"), str):
        raise ValueError("unreadable task state")
    if snap.get("assigned_to") != owner:
        raise ValueError("task owner differs from filtered owner")
    if snap.get("status") in _HELD:
        return False
    if snap.get("status") not in _OPEN:
        raise ValueError("unrecognized task state")
    if snap.get("blocked_reason") is not None and not isinstance(snap["blocked_reason"], str):
        raise ValueError("unreadable task blocker")
    if isinstance(snap.get("blocked_reason"), str) and snap["blocked_reason"].strip():
        return False
    card = snap.get("decision_request")
    notes = snap.get("notes")
    watcher = snap.get("watcher_id")
    if watcher is None and isinstance(notes, str):
        match = _WATCHER.search(notes)
        watcher = match.group(1) if match else None
    for identifier in (card, watcher):
        if isinstance(identifier, str) and _ENTITY_ID.fullmatch(identifier):
            reference = read_reference(identifier, base, bearer)
            if (isinstance(reference, dict)
                    and reference.get("entity_id") == identifier
                    and isinstance(reference.get("snapshot"), dict)):
                return False
    return True


def _block(reason: str) -> int:
    print(json.dumps({"decision": "block", "reason": reason}))
    sys.stderr.write(reason + "\n")
    return 2


def main() -> int:
    try:
        event = read_hook_input()
        if event.get("stop_hook_active") is True:
            return 0
        record = assigned_role(event.get("session_id"))
        if record is None:
            return 0
        owner = _owner(record["role"])
        if owner is None:
            return 0
        base, bearer = neotoma_credentials()
        if not base or not bearer or si.credentials_have_control_char(base, bearer):
            return 0
    except Exception:  # noqa: BLE001 — no authenticated role or endpoint was established
        return 0
    try:
        rows = query_owned_tasks(owner, base, bearer)
        pending = [row for row in rows if _movable(row, owner, base, bearer)]
        if not pending:
            return 0
        labels = []
        for row in pending[:5]:
            snap = row["snapshot"]
            if isinstance(snap.get("snapshot"), dict):
                snap = snap["snapshot"]
            label = str(snap.get("title") or row.get("entity_id") or "owned task")
            labels.append(" ".join(label.split())[:100])
        reason = (
            "Owned tasks still need movement: " + "; ".join(labels)
            + ". Move them now or record the blocker on each task before ending the turn."
        )
        return _block(reason)
    except Exception:  # noqa: BLE001 — an activated gate cannot trust an uncertain read
        return _block("Owned task state is unknown; cannot permit Stop until the read succeeds.")


if __name__ == "__main__":
    sys.exit(main())
