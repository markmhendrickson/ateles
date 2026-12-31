#!/usr/bin/env python3
"""List the reports that the operator must read and has not read yet.

Read only. Prints JSON: how many there are, and for each one its record, its
date, its priority and whether it may stand on a hosted page. For a hosted page
only the count is meant, unless `shareable` is true.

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
ROUNDS = 5  # how often the reports are listed again while they change
LARGEST = 20000  # one request for all ids: a filtered list has no safe way to be read in parts
ENTITY_ID = re.compile(r"ent_[0-9a-z_]{1,60}")  # old test records do not have the usual 24 characters


class ReadError(RuntimeError):
    """The list could not be read completely. Its text never holds what Neotoma answered."""


def complete_rows(answer, name: str) -> list[dict]:
    """The rows of an answer, if it holds all there are."""
    rows = answer.get(name) if isinstance(answer, dict) and "error" not in answer else None
    total = answer.get("total") if isinstance(answer, dict) else None
    # The type counts too: in Python, true is equal to 1.
    if (not isinstance(rows, list) or type(total) is not int or total != len(rows) or total > LARGEST
            or not all(isinstance(row, dict) for row in rows)):
        raise ReadError(f"Neotoma did not return the complete list of {name}")
    return rows


def listed(ask, entity_type: str, **fields: str) -> dict[str, str]:
    """All entities of a type whose fields have these values: the version of each by its id.

    Neotoma gives a record another version with every write and never the same one again.
    """
    body = {"entity_type": entity_type, "include_snapshots": False, "limit": LARGEST}
    if fields:
        body["snapshot_filters"] = {field: {"op": "eq", "value": value} for field, value in fields.items()}
    rows = complete_rows(ask("POST", "/entities/query", body), "entities")
    ids = [row.get("entity_id") for row in rows]
    if not all(isinstance(i, str) and ENTITY_ID.fullmatch(i) for i in ids) or len(set(ids)) != len(ids):
        raise ReadError("Neotoma returned a list with damaged or repeated ids")
    versions = [row.get("entity_version") for row in rows]
    if not all(isinstance(version, str) and version for version in versions):
        raise ReadError("Neotoma returned a record without its version")
    return dict(zip(ids, versions))


def _date(value) -> str | None:
    """A stored time in UTC, or None when it is not a time with a zone."""
    try:
        moment = datetime.fromisoformat(value)
        return moment.astimezone(timezone.utc).isoformat(timespec="microseconds") if moment.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _entry(ask, record: str) -> dict | None:
    """One report of the list, or None when its record says that it is settled."""
    answer = ask("POST", "/get_entity_snapshot", {"entity_id": record, "format": "json"})
    whole = isinstance(answer, dict) and "error" not in answer and answer.get("entity_id") == record
    fields = answer.get("snapshot") if whole else None
    if not isinstance(fields, dict) or not fields:
        raise ReadError(f"Neotoma did not return the record {record}")
    reading = fields.get("reading_class")
    if reading == "best_effort" or (reading == "required" and fields.get("read_state") == "read"):
        return None
    priority = fields.get("strategic_priority")
    return {
        "record": record,
        "date": _date(fields.get("reported_at")),
        "priority": priority if priority in PRIORITIES else None,
        "classified": reading == "required",
        "shareable": fields.get("visibility") == "shareable",
    }


def _order(entry: dict) -> tuple:
    """p0 first and no priority last, then the oldest. A report without a usable date comes before the dated ones."""
    priority = entry["priority"]
    return (PRIORITIES.index(priority) if priority else len(PRIORITIES), entry["date"] or "")


def required_reading(ask=request) -> list[dict]:
    """The reports to read that were in both of the last two listings, each as it was between them.

    Neotoma need not read one listing, or all these answers, at a single moment. What
    counts is that two listings in a row are equal: the same reports with the same
    versions. A version never comes back, so none of these reports was written between
    the end of the first and the start of the second, and each was then as it is shown.
    An answer from in between counts only for a report whose version is the same in
    both. The others are read again.

    A report to read that is not on the list was not there when the last listing chose
    its reports. It came later, or it was deleted. One that was added after the first
    listing and deleted before the second is in neither, and nothing here can tell.
    """
    versions = listed(ask, "session_report")
    # Most reports are settled. These two questions save reading them one by one.
    settled = listed(ask, "session_report", reading_class="best_effort")
    settled |= listed(ask, "session_report", reading_class="required", read_state="read")
    entries: dict[str, dict | None] = dict.fromkeys(settled)
    for _ in range(ROUNDS):
        entries |= {record: _entry(ask, record) for record in sorted(versions) if record not in entries}
        before, versions = versions, listed(ask, "session_report")
        entries = {record: entries[record] for record in sorted(versions) if versions[record] == before.get(record)}
        if versions == before:
            return sorted((entry for entry in entries.values() if entry), key=_order)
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
