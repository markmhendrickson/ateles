"""Read notify-tagged, open Neotoma escalations for the reports session.

This reader never sends an alert to a person. DECISION rows belong at the
operator's decisions desk through a separate decision_request filed by the
reader session; printing a row does not establish that anyone saw it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lib.notify import neotoma_sink as sink

INBOX_LIMIT = 500
ID_RE = re.compile(r"ent_[0-9a-f]{24}\Z")
CLASS = {
    "info": "WARN",
    "warn": "WARN",
    "operator_decision": "DECISION",
    "blocker": "BLOCKER",
    "critical": "CRITICAL",
}


class InboxError(RuntimeError):
    """An expected failure whose class is safe to show in watch output."""


class IncompletePage(InboxError):
    pass


class MalformedRecord(InboxError):
    pass


class SeenStateError(InboxError):
    pass


class ConnectionUnavailable(InboxError):
    pass


def _connection() -> tuple[str, str]:
    base, token = sink._credentials()
    if not base or not token:
        raise ConnectionUnavailable("connection unavailable")
    return base, token


def _layers(row: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(row, dict):
        raise MalformedRecord("malformed escalation record")
    layers = [row]
    while True:
        wrappers = [key for key in ("snapshot", "observation", "fields")
                    if key in layers[-1]]
        if not wrappers:
            break
        if len(wrappers) != 1 or len(layers) >= 8:
            raise MalformedRecord("malformed escalation record")
        child = layers[-1][wrappers[0]]
        if not isinstance(child, dict):
            raise MalformedRecord("malformed escalation record")
        layers.append(child)
    return layers


def _record(
    row: dict[str, Any], *, requested_id: str | None = None
) -> tuple[dict[str, Any], str]:
    layers = _layers(row)
    if any(layer.get("entity_type") != "escalation" for layer in layers):
        raise MalformedRecord("malformed escalation record type")
    ids = [
        layer[key] for layer in layers for key in ("entity_id", "id") if key in layer
    ]
    if not ids or any(
        not isinstance(value, str) or not ID_RE.fullmatch(value) for value in ids
    ):
        raise MalformedRecord("invalid escalation id")
    entity_id = ids[0]
    if any(value != entity_id for value in ids) or (
        requested_id and entity_id != requested_id
    ):
        raise MalformedRecord("mismatched escalation id")
    snap = layers[-1]
    tags = snap.get("tags")
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise MalformedRecord("malformed escalation tags")
    if not isinstance(snap.get("status"), str):
        raise MalformedRecord("malformed escalation status")
    return snap, entity_id


def _level(snap: dict[str, Any]) -> str:
    levels = [tag[6:] for tag in snap["tags"] if tag.startswith("level:")]
    if len(levels) != 1 or levels[0] not in sink.LEVEL_RANK:
        raise MalformedRecord("malformed notify level")
    return levels[0]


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
    except Exception:
        # HTTP exceptions may embed the URL or Authorization header.
        raise ConnectionUnavailable("connection unavailable") from None


def _open_alerts(min_level: str) -> list[dict[str, Any]]:
    page = _request("POST", "/entities/query", {
        "entity_type": "escalation", "include_snapshots": True,
        "snapshot_filters": {"status": {"op": "eq", "value": "open"}},
        "limit": INBOX_LIMIT, "offset": 0,
    })
    batch, total = page.get("entities"), page.get("total")
    if (set(page) != {"entities", "total"} or not isinstance(batch, list)
            or type(total) is not int or total < 0 or total != len(batch)
            or len(batch) > INBOX_LIMIT):
        raise IncompletePage("incomplete alert inbox page")
    rows = []
    seen = set()
    for row in batch:
        snap, entity_id = _record(row)
        if entity_id in seen:
            raise MalformedRecord("duplicate escalation id")
        seen.add(entity_id)
        if snap["status"] != "open":
            raise MalformedRecord("listed escalation is not open")
        if "notify" in snap["tags"]:
            level = _level(snap)
            if sink.LEVEL_RANK[level] >= sink.LEVEL_RANK[min_level]:
                rows.append(row)
    return rows


def _when(row: dict[str, Any]) -> datetime:
    snap, _ = _record(row)
    raw = row.get("updated_at") or row.get("created_at") or snap.get("created_at")
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(
            timezone.utc
        )
    except (ValueError, TypeError):
        return datetime.fromtimestamp(0, timezone.utc)


def _line(row: dict[str, Any], now: datetime) -> str:
    snap, entity_id = _record(row)
    level = _level(snap)
    daemon = next((sink._one_line(sink.scrub(tag[7:]), 40)
                   for tag in snap["tags"] if tag.startswith("daemon:")), "unknown")
    age = max(0, int((now - _when(row)).total_seconds() // 60))
    title = sink._one_line(sink.scrub(snap.get("title", "")), sink.TITLE_MAX)
    return f"{CLASS[level]} {level} {daemon} {title} {entity_id} {age}m"


def list_alerts(min_level: str) -> None:
    rows = sorted(_open_alerts(min_level), key=_when, reverse=True)
    now = datetime.now(timezone.utc)
    for row in rows:
        print(_line(row, now))
    counts = Counter(_level(_record(row)[0]) for row in rows)
    print(f"counts matching min-level={min_level} " + " ".join(
        f"{level}={counts[level]}" for level in sink.LEVEL_RANK
    ))


def _state_path() -> Path:
    return sink.sink_dir() / "alert-inbox-seen.json"


def _read_seen() -> set[str]:
    try:
        data = json.loads(_state_path().read_text())
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        raise SeenStateError("alert watch state unreadable") from None
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise SeenStateError("alert watch state malformed")
    return set(data)


def _write_seen(seen: set[str]) -> None:
    path = _state_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(
            dir=path.parent, prefix=".alert-inbox-seen-", suffix=".tmp"
        )
        tmp = Path(name)
        try:
            with os.fdopen(fd, "w") as stream:
                if os.fstat(stream.fileno()).st_mode & 0o777 != 0o600:
                    raise SeenStateError(
                        "alert watch state file has unsafe permissions"
                    )
                json.dump(sorted(seen), stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        raise SeenStateError("alert watch state write failed") from None


def watch_once(min_level: str) -> None:
    seen = _read_seen()
    rows = sorted(_open_alerts(min_level), key=_when, reverse=True)
    now = datetime.now(timezone.utc)
    for row in rows:
        _, entity_id = _record(row)
        if entity_id not in seen:
            print(_line(row, now), flush=True)
            seen.add(entity_id)
            _write_seen(seen)


def watch(min_level: str, interval: float) -> None:
    print(
        f"alert inbox watch started (minimum level {min_level}); new alerts print here",
        flush=True,
    )
    while True:
        try:
            watch_once(min_level)
        except Exception as exc:
            if isinstance(exc, IncompletePage):
                reason = "incomplete query"
            elif isinstance(exc, MalformedRecord):
                reason = "malformed record"
            elif isinstance(exc, SeenStateError):
                reason = "unreadable seen-state file"
            else:
                reason = "connection unavailable"
            print(f"alert inbox error: {reason}; retrying", flush=True)
        time.sleep(interval)


def _correct(entity_id: str, field: str, value: Any) -> None:
    key = hashlib.sha256(
        json.dumps([entity_id, field, value], sort_keys=True).encode()
    ).hexdigest()
    _request("POST", "/correct", {
        "entity_id": entity_id, "entity_type": "escalation", "field": field,
        "value": value, "idempotency_key": f"alert-inbox-{key}",
    })


def ack(entity_id: str, note: str | None = None) -> None:
    if not isinstance(entity_id, str) or not ID_RE.fullmatch(entity_id):
        raise MalformedRecord("invalid escalation id")
    snap, _ = _record(_request("GET", f"/entities/{entity_id}"), requested_id=entity_id)
    if "notify" not in snap["tags"]:
        raise MalformedRecord("entity is not a notify-tagged escalation")
    _level(snap)
    acknowledged = (
        snap["status"] == "resolved" and "resolution:acknowledged" in snap["tags"]
    )
    if not acknowledged and snap["status"] != "open":
        raise MalformedRecord("escalation is not open and was not acknowledged here")
    note_line = (
        f"[acknowledgement] {sink._one_line(sink.scrub(note), 500)}" if note else None
    )
    if note_line and not isinstance(snap.get("body"), str):
        raise MalformedRecord("malformed escalation body")
    if note_line and note_line not in snap["body"].splitlines():
        _correct(entity_id, "body", f"{snap['body']}\n{note_line}")
    resolved_at = None
    if not acknowledged:
        if "resolution:acknowledged" not in snap["tags"]:
            _correct(entity_id, "tags", [*snap["tags"], "resolution:acknowledged"])
        resolved_at = datetime.now(timezone.utc).isoformat()
        _correct(entity_id, "resolved_at", resolved_at)
        _correct(entity_id, "status", "resolved")
    actual, _ = _record(
        _request("GET", f"/entities/{entity_id}"), requested_id=entity_id
    )
    if actual["status"] != "resolved":
        raise MalformedRecord("acknowledgement readback missing resolved status")
    if "notify" not in actual["tags"]:
        raise MalformedRecord("acknowledgement readback missing notify tag")
    try:
        _level(actual)
    except MalformedRecord:
        raise MalformedRecord("acknowledgement readback missing valid level tag") from None
    if "resolution:acknowledged" not in actual["tags"]:
        raise MalformedRecord("acknowledgement readback missing acknowledgement tag")
    if resolved_at is not None and actual.get("resolved_at") != resolved_at:
        raise MalformedRecord("acknowledgement readback missing resolved_at value")
    if note_line and (
        not isinstance(actual.get("body"), str)
        or note_line not in actual["body"].splitlines()
    ):
        raise MalformedRecord("acknowledgement readback missing requested note")
    print(f"{entity_id} status=resolved resolution:acknowledged")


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
            if not math.isfinite(args.interval) or args.interval <= 0:
                parser.error("--interval must be finite and positive")
            watch(args.min_level, args.interval)
        else:
            ack(args.entity_id, args.note)
    except RuntimeError as exc:
        print(f"alert inbox error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
