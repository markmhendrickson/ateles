#!/usr/bin/env python3
"""Read-only open-PR table and quiet change watcher.

Configure --repo, --state-file, optional --delivery-log, --interval (seconds),
ATELES_GH_TOKEN and ATELES_LENS_COMMENT_AUTHORS. ``table`` prints once;
``watch`` polls and emits only transitions. It never writes to GitHub.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import pre_panel_gate as gate

LENSES = ("pm", "arch", "qa", "security", "ux")
CLEAR = frozenset({"SIGNED_OFF", "APPROVE", "APPROVED"})
WAIT_SECONDS = 20 * 60


def age_seconds(stamp: str, now: float) -> int:
    return max(0, int(now - datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()))


def delivery_failures(path: Path | None) -> set[int]:
    if path is None:
        return set()
    failures = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if "delivery needs operator reconciliation" not in line.lower() and "dispatch failed" not in line.lower():
            continue
        match = re.search(r"PR #(\d+)", line, re.IGNORECASE)
        if match:
            failures.add(int(match.group(1)))
    return failures


def snapshot(repo: str, *, delivery_log: Path | None = None, now: float | None = None) -> list[dict]:
    """Fetch every open PR and reuse the repo's lens reader and round counter."""
    from lens_authors import scope_lens_comments
    from swarm_dispatch import lens_records
    import review_rounds

    authors = frozenset(x.lower() for x in re.split(r"[,\s]+", os.environ.get("ATELES_LENS_COMMENT_AUTHORS", "")) if x)
    if not authors:
        raise ValueError("ATELES_LENS_COMMENT_AUTHORS is unset")
    now = time.time() if now is None else now
    failures = delivery_failures(delivery_log)
    listed = gate.gh_json(["pr", "list", "--repo", repo, "--state", "open", "--limit", "1000", "--json", "number"])
    if not isinstance(listed, list) or len(listed) >= 1000:
        raise ValueError("open PR list may be incomplete")
    result = []
    for item in listed:
        number = int(item["number"])
        pr = gate.gh_json(["pr", "view", str(number), "--repo", repo, "--json",
                           "number,headRefOid,commits"])
        head = pr["headRefOid"]
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise ValueError(f"PR {number} head unreadable")
        comments = gate.comments(repo, number)
        records = lens_records(scope_lens_comments(comments, authors))
        rounds = review_rounds.round_status(records, head)
        if rounds.indeterminate_head:
            raise ValueError(f"PR {number} review round order indeterminate")
        verdicts = {}
        for lens in LENSES:
            entries = records.get(lens, [])
            if entries:
                last = entries[-1]
                verdicts[lens] = {"verdict": last.verdict or "?", "on_head": last.head == head}
        commits = pr.get("commits") or []
        if not commits:
            raise ValueError(f"PR {number} commit time unreadable")
        state, check_names = gate.check_state(gate.head_checks(repo, head))
        result.append({"number": number, "head": head, "checks": state,
                       "check_names": check_names, "rounds": rounds.round_number,
                       "verdicts": verdicts,
                       "panel_on_head": all(verdicts.get(lens, {}).get("on_head") for lens in LENSES),
                       "age_seconds": age_seconds(commits[-1]["committedDate"], now),
                       "delivery_failed": number in failures})
    return sorted(result, key=lambda row: row["number"])


def render(rows: list[dict]) -> str:
    columns = ["PR", "head", "CI", "rounds", *LENSES, "age"]
    lines = ["\t".join(columns)]
    for row in rows:
        verdicts = row["verdicts"]
        cells = [f"#{row['number']}", row["head"][:8], row["checks"], str(row["rounds"])]
        cells += [f"{verdicts[lens]['verdict']}@{'head' if verdicts[lens]['on_head'] else 'old'}"
                  if lens in verdicts else "-" for lens in LENSES]
        cells.append(f"{row['age_seconds'] // 60}m")
        lines.append("\t".join(cells))
    return "\n".join(lines)


def event(row: dict) -> str | None:
    prefix = f"PR {row['number']} head {row['head'][:8]}"
    if row["delivery_failed"]:
        return f"FAILED DELIVERY {prefix}"
    if row["checks"] == "red":
        return f"RED CHECKS {prefix}"
    if row["checks"] != "green":
        return None
    if row["panel_on_head"]:
        clear = all(row["verdicts"][lens]["verdict"] in CLEAR for lens in LENSES)
        return f"{'READY' if clear else 'BLOCKED'} {prefix}"
    if row["age_seconds"] >= WAIT_SECONDS:
        return f"NO PANEL {prefix}"
    return None


def changed_events(rows: list[dict], state_file: Path) -> list[str]:
    """Persist last event per PR; an unchanged poll is silent, including after restart."""
    try:
        previous = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(previous, dict):
            raise ValueError("watch state is not an object")
    except FileNotFoundError:
        previous = {}
    current = {str(row["number"]): event(row) for row in rows}
    changes = [value for number, value in current.items() if value and previous.get(number) != value]
    state_file.parent.mkdir(parents=True, exist_ok=True)
    temp = state_file.with_suffix(state_file.suffix + ".tmp")
    temp.write_text(json.dumps(current, sort_keys=True), encoding="utf-8")
    temp.replace(state_file)
    return changes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("table", "watch"))
    parser.add_argument("--repo", required=True)
    parser.add_argument("--state-file", type=Path)
    parser.add_argument("--delivery-log", type=Path)
    parser.add_argument("--interval", type=int, default=180)
    args = parser.parse_args(argv)
    if args.mode == "watch" and (args.state_file is None or args.interval < 1):
        parser.error("watch requires --state-file and a positive --interval")
    try:
        while True:
            rows = snapshot(args.repo, delivery_log=args.delivery_log)
            if args.mode == "table":
                print(render(rows))
                return 0
            for line in changed_events(rows, args.state_file):
                print(line, flush=True)
            time.sleep(args.interval)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(f"WATCHER ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
