#!/usr/bin/env python3
"""Read-only daily stall report for the coordinator's first post-08:00 Madrid heartbeat.

Run once per day from that heartbeat; this command creates no schedule or state.
Set NEOTOMA_BASE_URL, NEOTOMA_PROD_BASE_URL (the same address: the scan reads no other
server) and NEOTOMA_BEARER_TOKEN. A nonzero exit means a source was unreadable or a
bounded result was truncated, never an all-clear.

The scan reads every task and every approval record, without a filter: a filter would hide a
record whose value it cannot match. It also reads every FOLLOWS link. Each record becomes a Task, an Approval or a Receipt before
anything is sorted, skipped or reported, and those three readers check every value the scan
uses, so an unreadable value ends the scan also where the report would not have shown it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import time
import urllib.parse
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import recurrence  # noqa: E402
from lib.capabilities import neotoma_http  # noqa: E402

PAGE = 500  # the most the server gives with snapshots
MAX_ROWS = 100_000
FLY_OWNER = "ateles dev"
OPEN_STATES = ("pending", "in_progress", "open", "todo", "awaiting_approval", "held")
HOLD_STATES = ("held", "awaiting_approval")
# The same words as in lib/daemon_runtime/gating.py; a test compares them. Importing it here would need httpx.
APPROVED = frozenset({"approved", "approve", "accepted"})
NOT_APPROVED = frozenset({"rejected", "reject", "declined", "denied", "awaiting_operator", "superseded",
                          "approved_no_release", "approved_requires_fresh_approval"})
# Every spelling lib/daemon_runtime/task_lifecycle.py treats as closed; a test compares them too.
CLOSED = frozenset({"done", "completed", "complete", "finished", "declined", "cancelled", "canceled",
                    "rejected", "superseded", "replaced"})
# Another record took the place of a task closed like this, so it is no occurrence of a series.
REPLACED = frozenset({"superseded", "replaced"})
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
    recurrence: str | None
    due: object
    closed: object


class Approval(NamedTuple):
    ident: str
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
    """The ID as stored. A few old records have damaged ones, so any text will do here."""
    ident = row.get("entity_id")
    if not isinstance(ident, str) or not ident.strip():
        raise RuntimeError("Neotoma row has no ID")
    return ident


def text(fields, key):
    """The text of a field, or None if it is absent or blank. Anything else ends the scan."""
    value = fields.get(key)
    if value is not None and not isinstance(value, str):
        raise RuntimeError(f"{key} is not text")
    return value if value and value.strip() else None


def link(fields, key):
    """The record ID in a field, or None if it is absent or blank. Anything else ends the scan."""
    value = text(fields, key)
    if value and not ENTITY_ID.fullmatch(value):
        raise RuntimeError(f"{key} is not a record ID")
    return value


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
    """`now` is the moment the row arrived: a time after it would make a quiet task look active."""
    fields = snap(row)
    owners = [text(fields, key) for key in ("current_owner", "assigned_to", "owner")]
    goals = [link(fields, key) for key in ("goal_entity_id", "goal_id")]
    times = [moment(row, "last_observation_at"), moment(fields, "last_observation_at"), moment(row, "created_at")]
    seen = next(filter(None, times), None)
    if seen is None:
        raise RuntimeError("task has no observation time")
    if any(moment and moment > now for moment in times):
        raise RuntimeError("task has an observation time in the future")
    return Task(entity_id(row), label(next(filter(None, owners), None)), text(fields, "status"),
                text(fields, "priority"), frozenset(filter(None, goals)), seen, text(fields, "recurrence"),
                fields.get("due_date"), fields.get("completed_date"))


def read_approval(row):
    fields = snap(row)
    covers = [link(fields, key) for key in ("task_entity_id", "goal_entity_id")]
    status = text(fields, "status") or "none"
    return Approval(entity_id(row), status.strip().lower(), frozenset(filter(None, covers)))


def read_receipt(key, entry, now):
    if not isinstance(entry, dict):
        raise RuntimeError("Fly delivery receipt unreadable")
    status, recorded_at = entry.get("status"), entry.get("recorded_at")
    if not isinstance(status, str) or status not in DELIVERY_STATUSES:
        raise RuntimeError(f"Fly delivery receipt {label(key)} has unknown status")
    if type(recorded_at) not in (int, float) or not 0 <= recorded_at <= now.timestamp():
        raise RuntimeError(f"Fly delivery receipt {label(key)} has unreadable time")
    task_id = text(entry, "task_id") or key.partition("#task:")[2] or key
    return Receipt(label(key), status, datetime.fromtimestamp(recorded_at, timezone.utc),
                   now.timestamp() - recorded_at, task_id)


def plain(value):
    """One printable line. A stored text can hold line breaks, terminal codes or a field of its own."""
    return " ".join("".join(char if char.isprintable() else " " for char in str(value)).split())


def label(value):
    return plain(value or "").replace("=", "-")[:100] or "unknown"


def oldest_summaries(prefix, old):
    groups = {}
    for who, ident, seen in old:
        group = groups.setdefault(who, [])
        group.append((seen, ident))
    return [f"{prefix} owner={who} older than 7d count={len(group)} oldest={label(min(group)[1])}"
            for who, group in sorted(groups.items())]


def scan_owned_tasks(tasks, now):
    findings, old, unowned = [], [], []
    for task in tasks:
        if task.priority not in PRIORITIES or task.status not in OPEN_STATES or now - task.seen < timedelta(hours=48):
            continue
        if task.owner == "unknown":
            unowned.append((task.seen, task.ident))
        elif now - task.seen <= timedelta(days=7):
            findings.append(f"TASK {label(task.ident)} owner={task.owner} no observation for 48h")
        else:
            old.append((task.owner, task.ident, task.seen))
    findings.extend(oldest_summaries("TASK", old))
    if unowned:
        findings.append(f"TASK owner=unknown count={len(unowned)} oldest={label(min(unowned)[1])}")
    return findings


def scan_approved_holds(tasks, approvals):
    held = [task for task in tasks if task.status in HOLD_STATES]
    wanted = frozenset().union(*({task.ident, *task.goals} for task in held))
    approved = set()
    for approval in approvals:
        if not approval.covers & wanted:
            continue
        if approval.status in APPROVED:
            approved |= approval.covers
        elif approval.status not in NOT_APPROVED:
            raise RuntimeError(f"approval {label(approval.ident)} of a held task has unknown status {label(approval.status)}")
    return [f"HOLD {label(task.ident)} owner={task.owner} approval already covers task or goal"
            for task in held if approved & {task.ident, *task.goals}]


def scan_receipts(receipts, tasks):
    findings, old = [], []
    for receipt in receipts:
        task = tasks.get(receipt.task_id)
        if receipt.status == "launching":
            # The receipt of a build whose task was closed meanwhile stays behind. Nothing waits for it.
            if receipt.age <= 6 * 3600 or (task and (task.status or "").strip().lower() in CLOSED):
                continue
        elif receipt.status not in FAILED_DELIVERIES:
            continue
        who = task.owner if task else "unknown"
        if who == "unknown":
            who = FLY_OWNER
        if receipt.age <= 7 * 86400:
            findings.append(f"FLY {receipt.key} owner={who} status={receipt.status}")
        else:
            old.append((who, receipt.key, receipt.recorded))
    findings.extend(oldest_summaries("FLY", old))
    return findings


def series_ended(task, today):
    """Whether the rule names a last day and no occurrence was left when the task was closed. What cannot be read has not ended.

    With "skip missed" that depends on the closing day. Today instead would hide a series that was cut off, as soon as its
    last day has passed. Without a closing day that can be, only what the rule says for every day counts.
    """
    try:
        due = date.fromisoformat(task.due)
        try:
            closed = datetime.fromisoformat(task.closed).date()
        except (TypeError, ValueError):
            closed = due
        return recurrence.next_due(task.recurrence, due, closed if closed <= today else due) is None
    except (TypeError, ValueError):  # RecurrenceError is a ValueError
        return False


def scan_series(finished, followed, today):
    """The next task is created before a recurring one is closed. Without it the series has stopped in silence."""
    return [f"SERIES {label(task.ident)} owner={task.owner} recurring task closed without a next one"
            for task in finished if task.ident not in followed and not series_ended(task, today)]


class NeotomaRead:
    """Bounded reads through the shared client, which never follows a redirect."""

    missing = 0  # how many tasks the server counts beyond its own list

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

    def every(self, kind, reader, may_miss=0.0):
        """Every record of a type, each through its reader, or an error.

        Pages come in ID order and each starts after the last ID of the page before it, so a
        record that changes during the read stays in its place. A new one may be left out; it
        is not stalled. A list shorter than the server's own count ends the scan, unless
        `may_miss` allows that share: the server counts stored snapshots and lists records,
        and for tasks the two differ a little. The report then says by how many.
        """
        records, cursor = [], None
        while True:
            result = self.read("/entities/query", {"entity_type": kind, "include_snapshots": True, "sort_by": "entity_id",
                                                   "limit": PAGE, **({"cursor": cursor} if cursor else {})})
            page = result.get("entities") if isinstance(result, dict) else None
            if not isinstance(page, list):
                raise RuntimeError(f"Neotoma {kind} list has no rows")
            total, cursor = result.get("total"), result.get("next_cursor")
            if type(total) is not int or total < 0:
                raise RuntimeError(f"Neotoma {kind} list has no total")
            if (cursor is None) != (len(page) < PAGE) or not isinstance(cursor, (str, type(None))) or cursor == "":
                raise RuntimeError(f"Neotoma {kind} list does not say whether it goes on")
            for row in page:
                try:
                    record = reader(row)
                except RuntimeError as exc:
                    raise RuntimeError(f"{kind} {label(row.get('entity_id') if isinstance(row, dict) else None)}: {exc}") from None
                if records and record.ident <= records[-1].ident:
                    raise RuntimeError(f"Neotoma {kind} list is out of order")
                records.append(record)
            if len(records) > MAX_ROWS:
                raise RuntimeError(f"Neotoma {kind} list exceeds {MAX_ROWS} rows")
            if cursor is None:
                if len(records) < total * (1 - may_miss):
                    raise RuntimeError(f"Neotoma {kind} list ended after {len(records)} of {total} rows")
                self.missing += max(0, total - len(records))
                return records

    def followed(self):
        """The IDs that another record follows, from one answer: a list of links has no fixed order to page by.

        The server holds a link once. One that comes twice may stand in for another that is missing.
        """
        result = self.read("/list_relationships", {"relationship_type": "FOLLOWS", "limit": MAX_ROWS})
        links, total = (result.get("relationships"), result.get("total")) if isinstance(result, dict) else (None, None)
        if not isinstance(links, list) or type(total) is not int or total != len(links):
            raise RuntimeError("Neotoma FOLLOWS list is not complete")
        seen, found = set(), set()
        for link_row in links:
            row = link_row if isinstance(link_row, dict) else {}
            ends = [row.get("source_entity_id"), row.get("target_entity_id")]
            if row.get("relationship_type") != "FOLLOWS" or not all(isinstance(end, str) and ENTITY_ID.fullmatch(end) for end in ends):
                raise RuntimeError("Neotoma FOLLOWS link is unreadable")
            if tuple(ends) in seen:
                raise RuntimeError("Neotoma FOLLOWS list has the same link twice")
            seen.add(tuple(ends))
            if ends[0] != ends[1]:
                found.add(ends[1])
        return found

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
    madrid, started = now.astimezone(ZoneInfo("Europe/Madrid")), time.monotonic()
    if (madrid.hour, madrid.minute) <= (8, 0):
        raise RuntimeError("daily scan must run after 08:00 Madrid")
    client = NeotomaRead()
    tasks = client.every("task", lambda row: read_task(row, now + timedelta(seconds=time.monotonic() - started)), may_miss=0.01)
    approvals = client.every("checkpoint_brief", read_approval)  # vocab-ok: live record type
    owned = [task for task in tasks if task.priority in PRIORITIES and task.status in OPEN_STATES]
    held = [task for task in tasks if task.status in HOLD_STATES]
    finished = [task for task in tasks if task.recurrence and (task.status or "").strip().lower() in CLOSED - REPLACED]
    # After the tasks: the link to the next one is there before a task is closed.
    followed = client.followed()
    path = receipt_file()
    if not path.exists():
        raise RuntimeError("Fly ledger missing; empty builds cannot be checked")
    ledger = json.loads(path.read_text(encoding="utf-8"))
    ledger_now = datetime.now(timezone.utc)
    deliveries = ledger.get("deliveries") if isinstance(ledger, dict) else None
    if not isinstance(deliveries, dict):
        raise RuntimeError("Fly delivery receipts unreadable")
    receipts = [read_receipt(key, entry, ledger_now) for key, entry in deliveries.items()]

    sections = (("TASK", scan_owned_tasks(owned, now), owned),
                ("HOLD", scan_approved_holds(held, approvals), held),
                ("FLY", scan_receipts(receipts, {task.ident: task for task in tasks}), receipts),
                ("SERIES", scan_series(finished, followed, madrid.date()), finished))
    if not any(found for _, found, _ in sections):
        if not probe_task:
            raise RuntimeError("zero findings unverified: configure a known stalled task probe")
        known = read_task(client.entity(probe_task), now)
        if not scan_owned_tasks([known], now):
            raise RuntimeError("probe task is no longer a known stalled case")
        if known.ident not in {task.ident for task in owned}:
            raise RuntimeError("known stalled task missing from the task list")
        raise RuntimeError("known stalled task missed by report")
    findings = [line for name, found, rows in sections
                for line in found or [f"{name} 0, checked {len(rows)} rows"]]
    if client.missing:
        findings.append(f"TASK list has {client.missing} fewer records than the server counts")
    return sorted(set(findings))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-task", default=os.environ.get("ATELES_STALL_PROBE_TASK"),
                        help="known stalled task ID used to validate an otherwise empty report")
    args = parser.parse_args(argv)
    try:
        findings = run(datetime.now(timezone.utc), args.probe_task)
    except Exception as exc:  # noqa: BLE001 — whatever went wrong, the report is unknown
        print(f"STALL SCAN UNKNOWN: {type(exc).__name__}: {plain(exc)}", file=sys.stderr)
        return 1
    for finding in findings:
        print(finding)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
