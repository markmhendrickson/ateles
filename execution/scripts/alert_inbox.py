"""Read notify-tagged, open Neotoma escalations for the reports session.

This reader never sends an alert to a person. DECISION rows belong at the
operator's decisions desk through a separate decision_request filed by the
reader session; printing a row does not establish that anyone saw it.
"""

from __future__ import annotations

import argparse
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


def _field_reason(field: str, problem: str) -> str:
    return f"{problem} escalation {field}"


class SeenStateError(InboxError):
    pass


class SeenStateWriteError(InboxError):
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
        wrappers = [
            key for key in ("snapshot", "observation", "fields") if key in layers[-1]
        ]
        if not wrappers:
            break
        if len(wrappers) != 1:
            raise MalformedRecord(_field_reason("/".join(wrappers), "conflicting"))
        if len(layers) >= 8:
            raise MalformedRecord(_field_reason(wrappers[0], "malformed"))
        child = layers[-1][wrappers[0]]
        if not isinstance(child, dict):
            raise MalformedRecord(_field_reason(wrappers[0], "malformed"))
        layers.append(child)
    return layers


def _record(row: dict[str, Any]) -> tuple[dict[str, Any], str]:
    layers = _layers(row)
    if any("entity_type" not in layer for layer in layers):
        raise MalformedRecord(_field_reason("entity_type", "missing"))
    if any(layer["entity_type"] != "escalation" for layer in layers):
        raise MalformedRecord(_field_reason("entity_type", "malformed"))
    ids = [
        layer[key] for layer in layers for key in ("entity_id", "id") if key in layer
    ]
    if not ids:
        raise MalformedRecord(_field_reason("entity_id", "missing"))
    if any(not isinstance(value, str) or not ID_RE.fullmatch(value) for value in ids):
        raise MalformedRecord(_field_reason("entity_id", "malformed"))
    entity_id = ids[0]
    if any(value != entity_id for value in ids):
        raise MalformedRecord(_field_reason("entity_id", "conflicting"))
    id_presence = ["entity_id" in layer or "id" in layer for layer in layers]
    if 1 < sum(id_presence) < len(layers):
        raise MalformedRecord(_field_reason("entity_id", "missing"))
    snap = dict(layers[-1])
    for field in ("status", "tags", "level", "title", "created_at", "updated_at"):
        present = [field in layer for layer in layers]
        if not any(present):
            if field in ("status", "tags", "title"):
                raise MalformedRecord(_field_reason(field, "missing"))
            continue
        # A field may live at one layer, or be repeated consistently at every
        # layer. A partial repetition cannot establish which value is current.
        if 1 < sum(present) < len(layers):
            raise MalformedRecord(_field_reason(field, "missing"))
        values = [layer[field] for layer in layers if field in layer]
        if field == "tags":
            if any(not isinstance(value, list) or not all(
                isinstance(tag, str) for tag in value
            ) for value in values):
                raise MalformedRecord(_field_reason(field, "malformed"))
            normalized = [sorted(value) for value in values]
        elif field in ("status", "title", "level"):
            if any(not isinstance(value, str) for value in values):
                raise MalformedRecord(_field_reason(field, "malformed"))
            normalized = values
        else:
            if any(not isinstance(value, str) for value in values):
                raise MalformedRecord(_field_reason(field, "malformed"))
            normalized = values
        if any(value != normalized[0] for value in normalized[1:]):
            raise MalformedRecord(_field_reason(field, "mismatched"))
        snap[field] = values[-1]
    level = _level(snap)
    if snap.get("level") is not None and snap["level"] != level:
        raise MalformedRecord(_field_reason("level", "mismatched"))
    return snap, entity_id


def _level(snap: dict[str, Any]) -> str:
    levels = [tag[6:] for tag in snap["tags"] if tag.startswith("level:")]
    if len(levels) != 1 or levels[0] not in sink.LEVEL_RANK:
        raise MalformedRecord(_field_reason("level", "malformed"))
    return levels[0]


def _query(payload: dict[str, Any]) -> dict[str, Any]:
    base, token = _connection()
    try:
        import httpx

        response = httpx.request(
            "POST",
            f"{base}/entities/query",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=sink.HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except Exception:
        # HTTP exceptions may embed the URL or Authorization header.
        raise ConnectionUnavailable("connection unavailable") from None
    try:
        data = response.json()
    except Exception:
        raise IncompletePage("incomplete alert inbox page") from None
    if not isinstance(data, dict):
        raise IncompletePage("incomplete alert inbox page")
    return data


def _open_alerts(min_level: str) -> list[dict[str, Any]]:
    page = _query(
        {
            "entity_type": "escalation",
            "include_snapshots": True,
            "snapshot_filters": {"status": {"op": "eq", "value": "open"}},
            "limit": INBOX_LIMIT,
            "offset": 0,
        }
    )
    batch, total = page.get("entities"), page.get("total")
    if (
        set(page) != {"entities", "total"}
        or not isinstance(batch, list)
        or type(total) is not int
        or total < 0
        or total != len(batch)
        or len(batch) > INBOX_LIMIT
    ):
        raise IncompletePage("incomplete alert inbox page")
    rows = []
    seen = set()
    for row in batch:
        snap, entity_id = _record(row)
        if entity_id in seen:
            raise MalformedRecord(_field_reason("entity_id", "duplicate"))
        seen.add(entity_id)
        if snap["status"] != "open":
            raise MalformedRecord(_field_reason("status", "malformed"))
        level = _level(snap)
        if "notify" in snap["tags"]:
            if sink.LEVEL_RANK[level] >= sink.LEVEL_RANK[min_level]:
                rows.append(row)
    return rows


def _when(row: dict[str, Any]) -> datetime | None:
    snap, _ = _record(row)
    for raw in (snap.get("updated_at"), snap.get("created_at")):
        if not isinstance(raw, str):
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo:
            return parsed.astimezone(timezone.utc)
    return None


def _sort_when(row: dict[str, Any]) -> datetime:
    return _when(row) or datetime.max.replace(tzinfo=timezone.utc)


def _line(row: dict[str, Any], now: datetime) -> str:
    snap, entity_id = _record(row)
    level = _level(snap)
    daemon = next(
        (
            sink._one_line(sink.scrub(tag[7:]), 40)
            for tag in snap["tags"]
            if tag.startswith("daemon:")
        ),
        "unknown",
    )
    when = _when(row)
    age = (
        f"{max(0, int((now - when).total_seconds() // 60))}m"
        if when
        else "age unknown"
    )
    title = sink._one_line(sink.scrub(snap.get("title", "")), sink.TITLE_MAX)
    return f"{CLASS[level]} {level} {daemon} {title} {entity_id} {age}"


def list_alerts(min_level: str) -> None:
    rows = sorted(_open_alerts(min_level), key=_sort_when, reverse=True)
    now = datetime.now(timezone.utc)
    for row in rows:
        print(_line(row, now))
    counts = Counter(_level(_record(row)[0]) for row in rows)
    print(
        f"counts matching min-level={min_level} "
        + " ".join(f"{level}={counts[level]}" for level in sink.LEVEL_RANK)
    )


def _state_path() -> Path:
    return sink.sink_dir() / "alert-inbox-seen.json"


def _read_seen() -> set[str]:
    try:
        data = json.loads(_state_path().read_text())
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        raise SeenStateError("alert watch state unreadable") from None
    if not isinstance(data, list) or not all(
        isinstance(item, str) and ID_RE.fullmatch(item) for item in data
    ):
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
        raise SeenStateWriteError("alert watch state write failed") from None


def watch_once(min_level: str) -> None:
    seen = _read_seen()
    rows = sorted(_open_alerts(min_level), key=_sort_when, reverse=True)
    now = datetime.now(timezone.utc)
    for row in rows:
        _, entity_id = _record(row)
        if entity_id not in seen:
            line = _line(row, now)
            updated = seen | {entity_id}
            print(line, flush=True)
            _write_seen(updated)
            seen = updated


def watch(min_level: str, interval: float) -> None:
    started = False
    reported_malformed = set()
    while True:
        try:
            watch_once(min_level)
        except MalformedRecord as exc:
            reason = str(exc)
            if reason not in reported_malformed:
                print(f"alert inbox error: {reason}; retrying", file=sys.stderr, flush=True)
                reported_malformed.add(reason)
        except Exception as exc:
            if isinstance(exc, IncompletePage):
                reason = "incomplete query"
            elif isinstance(exc, SeenStateError):
                reason = "unreadable seen-state file; check the watch state"
            elif isinstance(exc, SeenStateWriteError):
                reason = "seen-state write failed; check state storage"
            else:
                reason = "connection unavailable"
            print(f"alert inbox error: {reason}; retrying", flush=True)
        else:
            if not started:
                print(
                    f"alert inbox watch started (minimum level {min_level}); new alerts print here",
                    flush=True,
                )
                started = True
        time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--min-level", choices=sink.LEVEL_RANK, default="warn")
    watching = sub.add_parser("watch")
    watching.add_argument("--min-level", choices=sink.LEVEL_RANK, default="warn")
    watching.add_argument("--interval", type=float, default=120)
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            list_alerts(args.min_level)
        elif args.command == "watch":
            if not math.isfinite(args.interval) or args.interval <= 0:
                parser.error("--interval must be finite and positive")
            watch(args.min_level, args.interval)
    except RuntimeError as exc:
        print(f"alert inbox error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
