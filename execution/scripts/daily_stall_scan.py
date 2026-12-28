#!/usr/bin/env python3
"""Read-only daily stall report for the coordinator's first post-08:00 Madrid heartbeat.

Run once per day from that heartbeat; this command creates no schedule or state.
Set NEOTOMA_BASE_URL, NEOTOMA_PROD_BASE_URL (the same address: the scan reads no other
server) and NEOTOMA_BEARER_TOKEN. A nonzero exit means a source was unreadable or a
bounded result was truncated, never an all-clear.

Every record becomes a Task, an Approval or a Receipt before anything is sorted, skipped
or reported. Those three readers check every value the scan uses, on every record, so an
unreadable value ends the scan also where the report would not have shown it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.capabilities import neotoma_http  # noqa: E402

PAGE = 200
MAX_ROWS = 6000
TRIES = 3
FLY_OWNER = "ateles dev"
OPEN_STATES = ("pending", "in_progress", "open", "todo", "awaiting_approval", "held")
HOLD_STATES = ("held", "awaiting_approval")
PRIORITIES = ("high", "urgent")
DELIVERY_STATUSES = frozenset({"launching", "opened", "updated", "no_changes", "not_delivered",
                               "push_failed", "pr_failed", "clone_failed", "no_time", "unknown"})
FAILED_DELIVERIES = frozenset({"no_changes", "not_delivered", "push_failed", "pr_failed",
                               "clone_failed", "no_time", "unknown"})
ENTITY_ID = re.compile(r"ent_[A-Za-z0-9_]+")


class Task(NamedTuple):
    ident: str
    owner: str
    status: str | None
    priority: str | None
    goals: frozenset
    seen: datetime


class Approval(NamedTuple):
    status: str
    covers: frozenset


class Receipt(NamedTuple):
    key: str
    status: str
    recorded: datetime
    age: float
    task_id: str


def snap(row):
    if not isinstance(row, dict) or not isinstance(row.get("snapshot"), dict):
        raise RuntimeError("Neotoma row has no readable snapshot")
    return row["snapshot"]


def entity_id(row):
    ident = row.get("entity_id")
    if not isinstance(ident, str) or not ENTITY_ID.fullmatch(ident):
        raise RuntimeError("Neotoma row has no ID")
    return ident


def text(fields, key):
    """The text of a field, or None if it is absent or blank. Anything else ends the scan."""
    value = fields.get(key)
    if value is not None and not isinstance(value, str):
        raise RuntimeError(f"{key} is not text")
    return value if value and value.strip() else None


def moment(fields, key):
    """The time in a field, or None if it is absent. Anything else ends the scan."""
    value = fields.get(key)
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise RuntimeError(f"{key} is not a readable time")
    return parsed


def read_task(row, now):
    fields = snap(row)
    owners = [text(fields, key) for key in ("current_owner", "assigned_to", "owner")]
    goals = [text(fields, key) for key in ("goal_entity_id", "goal_id")]
    times = [moment(row, "last_observation_at"), moment(fields, "last_observation_at"), moment(row, "created_at")]
    seen = next((time for time in times if time), None)
    if seen is None:
        raise RuntimeError("task has no observation time")
    if any(time and time > now + timedelta(minutes=10) for time in times):  # the scan itself takes up to five
        raise RuntimeError("task has an observation time in the future")
    return Task(entity_id(row), label(next(filter(None, owners), None)), text(fields, "status"),
                text(fields, "priority"), frozenset(filter(None, goals)), seen)


def read_approval(row):
    fields = snap(row)
    status = text(fields, "status")
    covers = [text(fields, key) for key in ("task_entity_id", "goal_entity_id")]
    if status is None:
        raise RuntimeError("approval record has no readable status")
    return Approval(status, frozenset(filter(None, covers)))


def read_receipt(key, entry, now):
    if not isinstance(entry, dict):
        raise RuntimeError("Fly delivery receipt unreadable")
    status, recorded_at = entry.get("status"), entry.get("recorded_at")
    if not isinstance(status, str) or status not in DELIVERY_STATUSES:
        raise RuntimeError(f"Fly delivery receipt {label(key)} has unknown status")
    if type(recorded_at) not in (int, float) or not 0 <= recorded_at <= now.timestamp() + 300:
        raise RuntimeError(f"Fly delivery receipt {label(key)} has unreadable time")
    task_id = text(entry, "task_id") or key.partition("#task:")[2] or key
    return Receipt(label(key), status, datetime.fromtimestamp(recorded_at, timezone.utc),
                   max(0, now.timestamp() - recorded_at), task_id)


def matches(row, filters):
    """Whether a row carries the values its query asked for. An unreadable row raises."""
    fields = snap(row)
    entity_id(row)
    return all(fields.get(key) in (rule["value"] if rule["op"] == "in" else [rule["value"]])
               for key, rule in filters.items())


def label(value):
    return " ".join(str(value or "unknown").split())[:100]


def oldest_summaries(prefix, old):
    groups = {}
    for who, ident, seen in old:
        group = groups.setdefault(who, [])
        group.append((seen, ident))
    return [f"{prefix} owner={who} older than 7d count={len(group)} oldest={min(group)[1]}"
            for who, group in sorted(groups.items())]


def scan_owned_tasks(tasks, now):
    findings, old, unowned = [], [], []
    for task in tasks:
        if task.priority not in PRIORITIES or task.status not in OPEN_STATES or now - task.seen < timedelta(hours=48):
            continue
        if task.owner == "unknown":
            unowned.append((task.seen, task.ident))
        elif now - task.seen <= timedelta(days=7):
            findings.append(f"TASK {task.ident} owner={task.owner} no observation for 48h")
        else:
            old.append((task.owner, task.ident, task.seen))
    findings.extend(oldest_summaries("TASK", old))
    if unowned:
        findings.append(f"TASK owner=unknown count={len(unowned)} oldest={min(unowned)[1]}")
    return findings


def scan_approved_holds(tasks, approvals):
    approved = frozenset().union(*(approval.covers for approval in approvals if approval.status == "approved"))
    return [f"HOLD {task.ident} owner={task.owner} approval already covers task or goal"
            for task in tasks if task.status in HOLD_STATES and approved & {task.ident, *task.goals}]


def scan_receipts(receipts, tasks):
    findings, old = [], []
    for receipt in receipts:
        if receipt.status not in FAILED_DELIVERIES and not (receipt.status == "launching" and receipt.age > 6 * 3600):
            continue
        who = tasks[receipt.task_id].owner if receipt.task_id in tasks else "unknown"
        if who == "unknown":
            who = FLY_OWNER
        if receipt.age <= 7 * 86400:
            findings.append(f"FLY {receipt.key} owner={who} status={receipt.status}")
        else:
            old.append((who, receipt.key, receipt.recorded))
    findings.extend(oldest_summaries("FLY", old))
    return findings


class NeotomaRead:
    """Bounded reads through the shared client, which never follows a redirect."""

    def __init__(self):
        base = neotoma_http.base_url()
        neotoma_http.bearer_token()
        production = os.environ.get("NEOTOMA_PROD_BASE_URL", "").strip().rstrip("/")
        parsed = urllib.parse.urlparse(production)
        if parsed.scheme != "https" or not parsed.hostname:
            raise RuntimeError("NEOTOMA_PROD_BASE_URL must name the production server")
        if base != production:
            raise RuntimeError("Neotoma target is not production: NEOTOMA_BASE_URL differs from NEOTOMA_PROD_BASE_URL")

    def read(self, path, body=None):
        return neotoma_http.request_json("GET" if body is None else "POST", path, body, timeout=60)

    def query(self, kind, filters):
        """Every row that matched for the whole read, or an error.

        Rows come in entity ID order and each page starts with the last row of
        the page before it. If that row is no longer there, or a row no longer
        carries the values asked for, the query starts again. A row that changes during the read may be left
        out; the change itself is an observation, so the row is not stalled.
        """
        name = label(f"{kind} {filters}")
        for _ in range(TRIES):
            rows = self._read_once(kind, filters, name)
            if rows is not None:
                return rows
        raise RuntimeError(f"Neotoma {name} rows moved or did not match in each of {TRIES} tries")

    def _read_once(self, kind, filters, name):
        rows = []
        first_total = None
        while True:
            offset = max(0, len(rows) - 1)
            result = self.read("/entities/query", {"entity_type": kind, "include_snapshots": True,
                "snapshot_filters": filters, "sort_by": "entity_id", "limit": PAGE, "offset": offset})
            page = result.get("entities") if isinstance(result, dict) else None
            if not isinstance(page, list):
                raise RuntimeError(f"Neotoma {name} has no entity list")
            total = result.get("total")
            if type(total) is not int or total < 0:
                raise RuntimeError(f"Neotoma total missing for {name}")
            if total > MAX_ROWS:
                raise RuntimeError(f"Neotoma {name} total exceeds {MAX_ROWS}")
            first_total = total if first_total is None else first_total
            if total != first_total or len(page) != min(PAGE, total - offset):
                return None
            if not all([matches(row, filters) for row in page]):
                return None
            if rows:
                if page[0]["entity_id"] != rows[-1]["entity_id"]:
                    return None
                page = page[1:]
            rows.extend(page)
            ids = [row["entity_id"] for row in rows]
            if any(one >= two for one, two in zip(ids, ids[1:])):
                return None
            if len(rows) == total:
                return rows

    def entity(self, ident):
        if not ENTITY_ID.fullmatch(ident):
            raise RuntimeError("invalid probe entity ID")
        return self.read("/entities/" + ident)


def receipt_file():
    configured = os.environ.get("APIS_FLY_LEDGER_FILE")
    return Path(configured).expanduser() if configured else Path.home() / ".config/ateles/fly-runner-ledger.json"


@contextmanager
def scan_limit(seconds=300):
    def expired(_signum, _frame):
        raise RuntimeError("daily stall scan exceeded 5 minutes; report incomplete")

    previous = signal.signal(signal.SIGALRM, expired)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, *previous_timer)
        signal.signal(signal.SIGALRM, previous)


def run(now, probe_task=None):
    with scan_limit():
        return _run(now, probe_task)


def _run(now, probe_task):
    if now.astimezone(ZoneInfo("Europe/Madrid")).hour < 8:
        raise RuntimeError("daily scan must run after 08:00 Madrid")
    client = NeotomaRead()

    def tasks_with(**wanted):
        filters = {key: {"op": "eq", "value": value} for key, value in wanted.items()}
        return {task.ident: task for task in
                (read_task(row, now) for row in client.query("task", filters))}

    owned, held = {}, {}
    for state in OPEN_STATES:
        for priority in PRIORITIES:
            owned |= tasks_with(priority=priority, status=state)
    for state in HOLD_STATES:
        held |= tasks_with(status=state)
    approvals = []
    for field, ids in (("task_entity_id", sorted(held)),
                       ("goal_entity_id", sorted({goal for task in held.values() for goal in task.goals}))):
        for start in range(0, len(ids), PAGE):
            # No status filter: it would hide a record whose status cannot be read.
            approvals += map(read_approval, client.query("checkpoint_brief", {  # vocab-ok: live record type
                field: {"op": "in", "value": ids[start:start + PAGE]}}))
    path = receipt_file()
    if not path.exists():
        raise RuntimeError("Fly ledger missing; empty builds cannot be checked")
    ledger = json.loads(path.read_text(encoding="utf-8"))
    ledger_now = datetime.now(timezone.utc)
    deliveries = ledger.get("deliveries") if isinstance(ledger, dict) else None
    if not isinstance(deliveries, dict):
        raise RuntimeError("Fly delivery receipts unreadable")
    receipts = [read_receipt(key, entry, ledger_now) for key, entry in deliveries.items()]

    sections = (("TASK", scan_owned_tasks(owned.values(), now), owned),
                ("HOLD", scan_approved_holds(held.values(), approvals), held),
                ("FLY", scan_receipts(receipts, {**owned, **held}), receipts))
    if not any(found for _, found, _ in sections):
        if not probe_task:
            raise RuntimeError("zero findings unverified: configure a known stalled task probe")
        known = read_task(client.entity(probe_task), now)
        if not scan_owned_tasks([known], now):
            raise RuntimeError("probe task is no longer a known stalled case")
        if known.ident not in owned:
            raise RuntimeError("known stalled task missed by filtered query")
        raise RuntimeError("known stalled task missed by report")
    findings = [line for name, found, rows in sections
                for line in found or [f"{name} 0, checked {len(rows)} rows"]]
    return sorted(set(findings))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-task", default=os.environ.get("ATELES_STALL_PROBE_TASK"),
                        help="known stalled task ID used to validate an otherwise empty report")
    args = parser.parse_args(argv)
    try:
        findings = run(datetime.now(timezone.utc), args.probe_task)
    except Exception as exc:  # noqa: BLE001 — whatever went wrong, the report is unknown
        print(f"STALL SCAN UNKNOWN: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    for finding in findings:
        print(finding)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
