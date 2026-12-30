#!/usr/bin/env python3
"""Summarize weekly probe readings from the local usage history journal."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _when(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def report(path: Path, *, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    groups: dict[tuple[str, str, str, str], list[dict]] = defaultdict(list)
    for segment in (path.with_name(path.name + ".1"), path):
        if not segment.exists():
            continue
        for line in segment.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"unreadable history row in {segment}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"unreadable history row in {segment}")
            if row.get("window_name") not in ("weekly", "weekly_all"):
                continue
            if _when(row.get("observed_at")) is None or _when(row.get("resets_at")) is None:
                raise ValueError(f"unreadable weekly history row in {segment}")
            percent = row.get("used_percent")
            if (isinstance(percent, bool) or not isinstance(percent, (int, float))
                    or not math.isfinite(percent) or not 0 <= percent <= 100):
                raise ValueError(f"unreadable weekly history row in {segment}")
            groups[(str(row.get("provider")), str(row.get("source")),
                    row["window_name"], row["resets_at"])].append(row)
    lines = []
    if not groups:
        return ["NO_FRESH_READING: no weekly history"]
    for (provider, source, window, reset), rows in sorted(groups.items()):
        rows.sort(key=lambda row: row["observed_at"])
        reset_at = _when(reset)
        active = reset_at > now
        max_age = 86400 if source == "fly-claude" else 1800
        observed = [_when(row["observed_at"]) for row in rows]
        bounds = [reset_at - timedelta(days=7), *observed]
        if active:
            bounds.append(now)
        missing = any((right - left).total_seconds() > max_age for left, right in zip(bounds, bounds[1:]))
        freshness = " NO_FRESH_READING" if missing else ""
        lines.append(
            f"{provider}/{source} {window} reset={reset} "
            f"first={rows[0]['used_percent']}% peak={max(r['used_percent'] for r in rows)}% "
            f"last={rows[-1]['used_percent']}% readings={len(rows)}{freshness}"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help="harness-usage-history.jsonl path")
    args = parser.parse_args(argv)
    try:
        lines = report(args.path)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"usage history unknown: {exc}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
