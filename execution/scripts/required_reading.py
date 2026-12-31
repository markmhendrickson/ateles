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
ROUNDS = 5  # how often the reports are listed again while they change
LARGEST = 20000  # one request for all ids: a filtered list has no safe way to be read in parts
ENTITY_ID = re.compile(r"ent_[0-9a-z_]{1,60}")  # old test records do not have the usual 24 characters


class ReadError(RuntimeError):
    """The list could not be read completely. Its text never holds what Neotoma answered."""


def _rows(answer, name: str) -> list[dict]:
    """The rows of an answer, if it holds all there are."""
    rows = answer.get(name) if isinstance(answer, dict) and "error" not in answer else None
    total = answer.get("total") if isinstance(answer, dict) else None
    # The type counts too: in Python, true is equal to 1.
    if not isinstance(rows, list) or type(total) is not int or total != len(rows) or not all(isinstance(row, dict) for row in rows):
        raise ReadError(f"Neotoma did not return the complete list of {name}")
    return rows


def _listed(ask, entity_type: str, **fields: str) -> dict[str, object]:
    """All entities of a type whose fields have these values: the version of each by its id."""
    body = {"entity_type": entity_type, "include_snapshots": False, "limit": LARGEST}
    if fields:
        body["snapshot_filters"] = {field: {"op": "eq", "value": value} for field, value in fields.items()}
    rows = _rows(ask("POST", "/entities/query", body), "entities")
    ids = [row.get("entity_id") for row in rows]
    if not all(isinstance(i, str) and ENTITY_ID.fullmatch(i) for i in ids) or len(set(ids)) != len(ids):
        raise ReadError("Neotoma returned a list with damaged or repeated ids")
    return {row["entity_id"]: row.get("entity_version") for row in rows}


def _versions(ask) -> dict[str, object]:
    """All reports. Neotoma gives a record another version with every write and never the same one again."""
    versions = _listed(ask, "session_report")
    if not all(isinstance(version, str) and version for version in versions.values()):
        raise ReadError("Neotoma returned a report without its version")
    return versions


def _date(value) -> str | None:
    """A stored time in UTC, or None when it is not a time with a zone."""
    try:
        moment = datetime.fromisoformat(value)
        return moment.astimezone(timezone.utc).isoformat(timespec="microseconds") if moment.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _entry(ask, record: str, pages) -> dict | None:
    """One report of the list, or None when its record says that it is settled."""
    answer = ask("POST", "/get_entity_snapshot", {"entity_id": record, "format": "json"})
    fields = answer.get("snapshot") if isinstance(answer, dict) and answer.get("entity_id") == record else None
    if not isinstance(fields, dict) or not fields:
        raise ReadError(f"Neotoma did not return the record {record}")
    reading = fields.get("reading_class")
    if reading == "best_effort" or (reading == "required" and fields.get("read_state") == "read"):
        return None
    links = _rows(ask("POST", "/list_relationships", {"source_entity_id": record, "relationship_type": "REFERS_TO",
                                                      "limit": 1000}), "relationships")
    priority = fields.get("strategic_priority")
    return {
        "record": record,
        "date": _date(fields.get("reported_at")),
        "priority": priority if priority in PRIORITIES else None,
        "classified": reading == "required",
        "pages": [page for page in sorted(pages) if any(link.get("target_entity_id") == page for link in links)],
        "shareable": fields.get("visibility") == "shareable",
    }


def _order(entry: dict) -> tuple:
    """p0 first and no priority last, then the oldest. A report without a usable date comes before the dated ones."""
    priority = entry["priority"]
    return (PRIORITIES.index(priority) if priority else len(PRIORITIES), entry["date"] or "")


def required_reading(ask=request) -> list[dict]:
    """The reports to read, as they were when Neotoma last listed all of them.

    That takes many questions, and a report can change between any two of them. So
    all reports are listed with their versions before and after, and an answer from
    in between counts only for a report whose version is still the same. The others
    are read again. This holds for every field but `pages`: a link is no part of a
    report's version, so a page that is linked or unlinked meanwhile can be missed.
    """
    pages = _listed(ask, "rendered_page")
    versions = _versions(ask)
    # Most reports are settled. These two questions save reading them one by one.
    settled = _listed(ask, "session_report", reading_class="best_effort")
    settled |= _listed(ask, "session_report", reading_class="required", read_state="read")
    entries: dict[str, dict | None] = dict.fromkeys(settled)
    for _ in range(ROUNDS):
        entries |= {record: _entry(ask, record, pages) for record in sorted(versions) if record not in entries}
        before, versions = versions, _versions(ask)
        entries = {record: entries[record] for record in sorted(versions) if versions[record] == before.get(record)}
        if len(entries) == len(versions):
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
