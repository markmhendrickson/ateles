#!/usr/bin/env python3
"""List the reports that the operator must read and has not read yet.

Read only. Prints JSON: how many there are, and for each one its record, its
date, its priority, the pages it refers to (none: it has to be shown in full)
and whether it may stand on a hosted page. For a hosted page only the count is
meant, unless `shareable` is true.

What it never prints, in errors too, is a stored title, summary or body: a title
is the first line of a message and can hold private detail. A stored value is
printed only in one of the forms that this module knows.

What it cannot place is listed rather than dropped: a report that was never
classified, one with another class, or one with another read state than `read`.
A list that is not known to be complete is an error, never a shorter list.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from execution.scripts.metrics.neotoma_io import request  # noqa: E402

PRIORITIES = ("p0", "p1", "p2", "p3")
ROUNDS = 5  # how often the list is asked for again while reports change
LARGEST = 20000  # one request for all ids: a filtered list has no safe way to be read in parts
ENTITY_ID = re.compile(r"ent_[0-9a-z_]{1,60}")  # old test records do not have the usual 24 characters


class ReadError(RuntimeError):
    """The list could not be read completely. Its text never holds what Neotoma answered."""


def _rows(answer, name: str) -> list[dict]:
    """The rows of an answer, if it holds all there are."""
    rows = answer.get(name) if isinstance(answer, dict) and "error" not in answer else None
    if not isinstance(rows, list) or answer.get("total") != len(rows) or not all(isinstance(row, dict) for row in rows):
        raise ReadError(f"Neotoma did not return the complete list of {name}")
    return rows


def _ids(ask, entity_type: str, **fields: str) -> set[str]:
    """The ids of all entities of a type whose fields have these values."""
    body = {"entity_type": entity_type, "include_snapshots": False, "limit": LARGEST}
    if fields:
        body["snapshot_filters"] = {field: {"op": "eq", "value": value} for field, value in fields.items()}
    rows = _rows(ask("POST", "/entities/query", body), "entities")
    ids = [row.get("entity_id") for row in rows]
    if not all(isinstance(i, str) and ENTITY_ID.fullmatch(i) for i in ids) or len(set(ids)) != len(ids):
        raise ReadError("Neotoma returned a list with damaged or repeated ids")
    return set(ids)


def _date(value) -> str | None:
    """A stored time in UTC, or None when it is not a time with a zone."""
    try:
        moment = datetime.fromisoformat(value)
        return moment.astimezone(timezone.utc).isoformat(timespec="microseconds") if moment.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _entry(ask, record: str, pages: set[str]) -> dict:
    """One report of the list."""
    answer = ask("POST", "/get_entity_snapshot", {"entity_id": record, "format": "json"})
    fields = answer.get("snapshot") if isinstance(answer, dict) and answer.get("entity_id") == record else None
    if not isinstance(fields, dict) or not fields:
        raise ReadError(f"Neotoma did not return the record {record}")
    links = _rows(ask("POST", "/list_relationships", {"source_entity_id": record, "relationship_type": "REFERS_TO",
                                                      "limit": 1000}), "relationships")
    priority = fields.get("strategic_priority")
    return {
        "record": record,
        "date": _date(fields.get("reported_at")),
        "priority": priority if priority in PRIORITIES else None,
        "classified": fields.get("reading_class") == "required",
        "pages": [page for page in sorted(pages) if any(link.get("target_entity_id") == page for link in links)],
        "shareable": fields.get("visibility") == "shareable",
    }


def _order(entry: dict) -> tuple:
    """p0 first and no priority last, then the oldest. A report without a usable date comes before the dated ones."""
    priority = entry["priority"]
    return (PRIORITIES.index(priority) if priority else len(PRIORITIES), entry["date"] or "")


def _open(ask) -> set[str]:
    """All reports but the settled ones, so an odd record stays on the list."""
    reports = _ids(ask, "session_report")
    settled = _ids(ask, "session_report", reading_class="best_effort")
    return reports - settled - _ids(ask, "session_report", reading_class="required", read_state="read")


def required_reading(ask=request) -> list[dict]:
    """The reports to read.

    Reading them takes a while, and a report can become unread in that time. So the
    open ones are asked for again until all of them have been read.
    """
    pages = _ids(ask, "rendered_page")
    entries: dict[str, dict] = {}
    for _ in range(ROUNDS):
        now_open = _open(ask)
        missing = sorted(now_open - entries.keys())
        if not missing:
            return sorted((entries[record] for record in sorted(now_open)), key=_order)
        entries |= {record: _entry(ask, record, pages) for record in missing}
    raise ReadError("the reports kept changing while they were read")


def main() -> int:
    try:
        entries = required_reading()
    except ReadError as exc:
        print(f"Required reading could not be listed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - its text can hold what Neotoma answered, so only its kind is told
        print(f"Required reading could not be listed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps({"count": len(entries), "reports": entries}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
