"""Read notify-tagged, open Neotoma escalations for the reports session.

This reader never sends an alert to a person. DECISION rows belong at the
operator's decisions desk through a separate decision_request filed by the
reader session; printing a row does not establish that anyone saw it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lib.notify import neotoma_sink as sink

INBOX_LIMIT = 500
CLASS = {
    "info": "WARN",
    "warn": "WARN",
    "operator_decision": "DECISION",
    "blocker": "BLOCKER",
    "critical": "CRITICAL",
}


def _connection() -> tuple[str, str]:
    base, token = sink._credentials()
    if not base or not token:
        raise RuntimeError("Neotoma connection unavailable")
    return base, token


def _snapshot(row: dict[str, Any]) -> dict[str, Any]:
    snap = row.get("snapshot", row)
    if isinstance(snap, dict) and isinstance(snap.get("snapshot"), dict):
        snap = snap["snapshot"]
    if not isinstance(snap, dict):
        raise RuntimeError("malformed escalation record")
    return snap


def _level(snap: dict[str, Any]) -> str:
    levels = [
        tag[6:]
        for tag in snap.get("tags", [])
        if isinstance(tag, str) and tag.startswith("level:")
    ]
    if len(levels) != 1 or levels[0] not in sink.LEVEL_RANK:
        raise RuntimeError("malformed notify level")
    return levels[0]


def _record_type(row: dict[str, Any], snap: dict[str, Any]) -> Any:
    row_type = row.get("entity_type")
    snapshot_type = snap.get("entity_type")
    if row_type is not None and snapshot_type is not None and row_type != snapshot_type:
        raise RuntimeError("conflicting escalation record types")
    return snapshot_type if snapshot_type is not None else row_type


def _notify(
    row: dict[str, Any], *, open_only: bool = True, identified: bool = False
) -> bool:
    """True for a notify-tagged escalation (open only, unless ``open_only`` is false).

    ``identified`` demands that the record itself names its type and status; the
    listing reads rows from a query already limited to escalations, but a record
    about to be changed must say what it is.
    """
    snap = _snapshot(row)
    tags = snap.get("tags")
    if not isinstance(tags, list):
        raise RuntimeError("malformed escalation tags")
    entity_type = _record_type(row, snap)
    if identified and (
        not isinstance(entity_type, str) or not isinstance(snap.get("status"), str)
    ):
        raise RuntimeError("escalation record is missing its type or status")
    if "notify" not in tags:
        return False
    if entity_type is not None and entity_type != "escalation":
        return False
    _level(snap)
    return not open_only or snap.get("status") == "open"


def _request(
    method: str, path: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    import httpx

    base, token = _connection()
    try:
        response = httpx.request(
            method,
            f"{base}{path}",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=sink.HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("non-object response")
        return data
    except Exception as exc:
        # HTTP exceptions may embed the URL or Authorization header. Never print them.
        raise RuntimeError(f"Neotoma {method} failed ({type(exc).__name__})") from None


def _check_listed(row: dict[str, Any]) -> None:
    """Refuse a listed row that contradicts the query (open escalations only).

    A row with no status, a status other than open, or a different type would
    otherwise be dropped silently and the inbox would look complete."""
    snap = _snapshot(row)
    if snap.get("status") != "open":
        raise RuntimeError("listed escalation is not open or has no status")
    entity_type = _record_type(row, snap)
    if entity_type is not None and entity_type != "escalation":
        raise RuntimeError("listed row is not an escalation")


def _open_alerts(min_level: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    page = _request(
        "POST",
        "/entities/query",
        {
            "entity_type": "escalation",
            "include_snapshots": True,
            "snapshot_filters": {"status": {"op": "eq", "value": "open"}},
            "limit": INBOX_LIMIT,
            "offset": 0,
        },
    )
    batch = page.get("entities")
    count = page.get("total")
    has_cursor = any(
        key.lower().replace("_", "").startswith("next")
        or key.lower().replace("_", "") == "hasmore"
        for key in page
    )
    if (
        not isinstance(batch, list)
        or type(count) is not int
        or count < 0
        or count != len(batch)
        or len(batch) > INBOX_LIMIT
        or has_cursor
    ):
        raise RuntimeError("incomplete alert inbox page")
    for row in batch:
        if not isinstance(row, dict):
            raise RuntimeError("malformed escalation row")
        entity_id = row.get("entity_id") or row.get("id")
        if not isinstance(entity_id, str) or not entity_id or entity_id in seen:
            raise RuntimeError("missing or duplicate escalation id")
        seen.add(entity_id)
        _check_listed(row)
        if (
            _notify(row)
            and sink.LEVEL_RANK[_level(_snapshot(row))] >= sink.LEVEL_RANK[min_level]
        ):
            rows.append(row)
    return rows


def _when(row: dict[str, Any]) -> datetime:
    snap = _snapshot(row)
    raw = row.get("updated_at") or row.get("created_at") or snap.get("created_at")
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(
            timezone.utc
        )
    except (ValueError, TypeError):
        return datetime.fromtimestamp(0, timezone.utc)


def _line(row: dict[str, Any], now: datetime) -> str:
    snap = _snapshot(row)
    level = _level(snap)
    daemon = next(
        (
            sink.scrub(t[7:])
            for t in snap["tags"]
            if isinstance(t, str) and t.startswith("daemon:")
        ),
        "unknown",
    )
    age = max(0, int((now - _when(row)).total_seconds() // 60))
    title = sink._one_line(sink.scrub(snap.get("title", "")), sink.TITLE_MAX)
    entity_id = row.get("entity_id") or row.get("id")
    return f"{CLASS[level]} {level} {daemon} {title} {entity_id} {age}m"


def list_alerts(min_level: str) -> None:
    rows = sorted(_open_alerts(min_level), key=_when, reverse=True)
    now = datetime.now(timezone.utc)
    for row in rows:
        print(_line(row, now))
    counts = Counter(_level(_snapshot(row)) for row in rows)
    print("counts " + " ".join(f"{level}={counts[level]}" for level in sink.LEVEL_RANK))


def _state_path() -> Path:
    return sink.sink_dir() / "alert-inbox-seen.json"


def _read_seen() -> set[str]:
    path = _state_path()
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        raise RuntimeError("alert watch state unreadable") from None
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise RuntimeError("alert watch state malformed")
    return set(data)


def _write_seen(seen: set[str]) -> None:
    path = _state_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A fresh, exclusively created file in the same directory (mkstemp opens with
    # O_EXCL at 0600): a leftover or symlinked fixed name is never opened or followed.
    fd, name = tempfile.mkstemp(
        dir=path.parent, prefix=".alert-inbox-seen-", suffix=".tmp"
    )
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w") as stream:
            if os.fstat(stream.fileno()).st_mode & 0o777 != 0o600:
                raise RuntimeError("alert watch state file has unsafe permissions")
            json.dump(sorted(seen), stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def watch_once(min_level: str) -> None:
    seen = _read_seen()
    rows = sorted(_open_alerts(min_level), key=_when, reverse=True)
    now = datetime.now(timezone.utc)
    for row in rows:
        entity_id = row.get("entity_id") or row.get("id")
        if entity_id in seen:
            continue
        print(_line(row, now), flush=True)
        seen.add(entity_id)
        _write_seen(seen)


def watch(min_level: str, interval: float) -> None:
    # One line at start, so an empty inbox is not mistaken for a stalled watcher.
    print(
        f"alert inbox watch started (minimum level {min_level}); new alerts print here",
        flush=True,
    )
    while True:
        try:
            watch_once(min_level)
        except Exception as exc:
            print(f"alert inbox error ({type(exc).__name__}); retrying", flush=True)
        time.sleep(interval)


def ack(entity_id: str, note: str | None = None) -> None:
    if not entity_id.startswith("ent_") or not entity_id[4:].isalnum():
        raise RuntimeError("invalid escalation id")
    row = _request("GET", f"/entities/{entity_id}")
    if not _notify(row, open_only=False, identified=True):
        raise RuntimeError("entity is not a notify-tagged escalation")
    snap = _snapshot(row)
    tags = list(snap["tags"])
    if snap.get("status") == "resolved" and "resolution:acknowledged" in tags:
        print(f"{entity_id} status=resolved resolution:acknowledged")
        return
    if snap.get("status") != "open":
        # resolved for another reason (or any other status): its resolution is not ours to rewrite
        raise RuntimeError("escalation is not open and was not acknowledged here")
    if "resolution:acknowledged" not in tags:
        tags.append("resolution:acknowledged")
    fields: list[tuple[str, Any]] = [("tags", tags)]
    note_line = f"[acknowledgement] {sink.scrub(note)[:500]}" if note else None
    if note_line and note_line not in str(snap.get("body", "")).splitlines():
        fields.append(("body", f"{snap.get('body', '')}\n{note_line}"))
    fields.extend(
        (
            ("resolved_at", datetime.now(timezone.utc).isoformat()),
            ("status", "resolved"),
        )
    )
    for field, value in fields:
        key = hashlib.sha256(
            json.dumps([entity_id, field, value], sort_keys=True).encode()
        ).hexdigest()
        _request(
            "POST",
            "/correct",
            {
                "entity_id": entity_id,
                "entity_type": "escalation",
                "field": field,
                "value": value,
                "idempotency_key": f"alert-inbox-{key}",
            },
        )
    readback = _request("GET", f"/entities/{entity_id}")
    actual = _snapshot(readback)
    if actual.get(
        "status"
    ) != "resolved" or "resolution:acknowledged" not in actual.get("tags", []):
        raise RuntimeError("acknowledgement readback did not match")
    if note_line and note_line not in str(actual.get("body", "")).splitlines():
        raise RuntimeError("acknowledgement note readback did not match")
    print(f"{entity_id} status={actual['status']} resolution:acknowledged")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--min-level", choices=sink.LEVEL_RANK, default="warn")
    watching = sub.add_parser("watch")
    watching.add_argument("--min-level", choices=sink.LEVEL_RANK, default="warn")
    watching.add_argument("--interval", type=float, default=120)
    acknowledging = sub.add_parser("ack")
    acknowledging.add_argument("entity_id")
    acknowledging.add_argument("--note")
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            list_alerts(args.min_level)
        elif args.command == "watch":
            if args.interval <= 0:
                parser.error("--interval must be positive")
            watch(args.min_level, args.interval)
        else:
            ack(args.entity_id, args.note)
    except RuntimeError as exc:
        print(f"alert inbox error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
