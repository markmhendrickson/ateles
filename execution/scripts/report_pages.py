#!/usr/bin/env python3
"""The list of required_reading.py, with the pages that each report refers to.

Read only. A report without a page has to be shown in full. As there, a stored
text is never printed, and an answer that is damaged or not known to be complete
is an error and never a shorter list.

A link is no part of a report's version. So a page that is linked or unlinked
while the pages are read can be missed or still be named.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from execution.scripts.metrics.neotoma_io import request  # noqa: E402
from execution.scripts.required_reading import ENTITY_ID, ReadError, complete_rows, listed, required_reading  # noqa: E402

MOST_LINKS = 1000  # of one report; more is an error


def _targets(ask, record: str) -> set[str]:
    """Everything that a report refers to. Neotoma holds a link once: a repeated one may stand in for another that is missing."""
    wanted = {"source_entity_id": record, "relationship_type": "REFERS_TO"}
    rows = complete_rows(ask("POST", "/list_relationships", {**wanted, "limit": MOST_LINKS}), "relationships")
    targets = [row.get("target_entity_id") for row in rows]
    if not all(isinstance(target, str) and ENTITY_ID.fullmatch(target) for target in targets) or not all(
            row.get(field) == value for row in rows for field, value in wanted.items()) or len(set(targets)) != len(targets):
        raise ReadError(f"Neotoma returned a damaged link of the record {record}")
    return set(targets)


def with_pages(entries: list[dict], ask=request) -> list[dict]:
    """The same reports in the same order, each with the ids of its pages."""
    pages = listed(ask, "rendered_page").keys() if entries else set()
    return [{**entry, "pages": sorted(pages & _targets(ask, entry["record"]))} for entry in entries]


def main() -> int:
    try:
        entries = with_pages(required_reading())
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
