#!/usr/bin/env python3
"""Stop once when a lead or desk still owns movable work in Neotoma.

Only an exact local assigned-role record can activate this gate. Reads are
bounded and fail open on missing configuration, transport errors, or unclear
results. The Stop retry is always allowed.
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
_ROLE = re.compile(r"^([A-Za-z][A-Za-z ]{0,55} (?:lead|desk))(?=$|\s*[-—:;,])", re.I)
_WATCH = re.compile(r"\bwatch(?:er)?[ _-]?id\s*[:=]\s*[A-Za-z0-9_-]+", re.I)
_HELD = {"awaiting_approval", "approved", "queued", "executing"}
_OPEN = {"pending", "in_progress"}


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
    req = urllib.request.Request(
        base.rstrip("/") + "/entities/query",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
    )
    # The shared integrity helper uses this same redirect refusal for outbound
    # authenticated requests. A redirect must never forward Authorization.
    opener = urllib.request.build_opener(si._NoRedirectHandler)
    with opener.open(req, timeout=5) as response:
        data = json.loads(response.read(256_000))
    if not isinstance(data, dict) or not isinstance(data.get("entities"), list):
        raise ValueError("unreadable task response")
    rows = data["entities"]
    total = data.get("total")
    if not isinstance(total, int) or total != len(rows) or len(rows) >= _LIMIT:
        raise ValueError("task read incomplete")
    return rows


def _movable(row: dict, owner: str) -> bool:
    if not isinstance(row, dict):
        raise ValueError("unreadable task row")
    snap = row.get("snapshot")
    if not isinstance(snap, dict):
        raise ValueError("unreadable task snapshot")
    if isinstance(snap.get("snapshot"), dict):
        snap = snap["snapshot"]
    if snap.get("assigned_to") != owner or snap.get("status") in _HELD:
        return False
    if snap.get("status") not in _OPEN:
        return False
    if isinstance(snap.get("blocked_reason"), str) and snap["blocked_reason"].strip():
        return False
    if snap.get("decision_request"):
        return False
    notes = snap.get("notes")
    if isinstance(notes, str) and _WATCH.search(notes):
        return False
    return True


def main() -> int:
    try:
        event = read_hook_input()
        if event.get("stop_hook_active"):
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
        rows = query_owned_tasks(owner, base, bearer)
        pending = [row for row in rows if _movable(row, owner)]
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
        print(json.dumps({"decision": "block", "reason": reason}))
        sys.stderr.write(reason + "\n")
        return 2
    except Exception:  # noqa: BLE001 — any uncertainty must permit Stop
        return 0


if __name__ == "__main__":
    sys.exit(main())
