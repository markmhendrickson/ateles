#!/usr/bin/env python3
"""Read-only daily stall report for the coordinator's first post-08:00 Madrid heartbeat.

Run once per day from that heartbeat; this command creates no schedule or state.
Set NEOTOMA_BASE_URL, NEOTOMA_BEARER_TOKEN and ATELES_STALL_REPOS (comma-separated
owner/repo names). GitHub reads use the existing gh login. A nonzero exit means a
source was unreadable or a bounded result was truncated, never an all-clear.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
from contextlib import contextmanager

import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PAGE = 200
MAX_ROWS = 2000
OPEN_STATES = ("pending", "in_progress", "open", "todo", "awaiting_approval", "held")
HOLD_STATES = ("held", "awaiting_approval")
DELIVERY_STATUSES = frozenset({"launching", "opened", "updated", "no_changes", "not_delivered",
                               "push_failed", "pr_failed", "clone_failed", "no_time", "unknown"})
FAILED_DELIVERIES = frozenset({"no_changes", "not_delivered", "push_failed", "pr_failed",
                               "clone_failed", "no_time", "unknown"})
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")


def moment(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None
    except ValueError:
        return None


def snap(row):
    return row.get("snapshot") if isinstance(row.get("snapshot"), dict) else row


def label(value):
    return " ".join(str(value or "unknown").split())[:100]


def owner(row):
    fields = snap(row)
    return label(fields.get("current_owner") or fields.get("assigned_to") or fields.get("owner"))


def oldest_summaries(prefix, old):
    groups = {}
    for who, ident, seen in old:
        group = groups.setdefault(who, [])
        group.append((seen, ident))
    return [f"{prefix} owner={who} older than 7d count={len(group)} oldest={min(group)[1]}"
            for who, group in sorted(groups.items())]


def scan_owned_tasks(tasks, now):
    findings = []
    old = []
    unowned = []
    for task in tasks:
        fields = snap(task)
        if fields.get("priority") not in ("high", "urgent") or fields.get("status") not in OPEN_STATES:
            continue
        seen = moment(task.get("last_observation_at") or fields.get("last_observation_at") or task.get("created_at"))
        if seen is None:
            raise RuntimeError("owned task has no readable observation time")
        if now - seen < timedelta(hours=48):
            continue
        who = owner(task)
        ident = label(task.get("entity_id"))
        if who == "unknown":
            unowned.append((seen, ident))
        elif now - seen <= timedelta(days=7):
            findings.append(f"TASK {ident} owner={who} no observation for 48h")
        else:
            old.append((who, ident, seen))
    findings.extend(oldest_summaries("TASK", old))
    if unowned:
        findings.append(f"TASK owner=unknown count={len(unowned)} oldest={min(unowned)[1]}")
    return findings


def scan_approved_holds(tasks, approved):
    findings = []
    for task in tasks:
        fields = snap(task)
        if fields.get("status") not in HOLD_STATES:
            continue
        ident = str(task.get("entity_id") or "")
        goal_id = str(fields.get("goal_entity_id") or fields.get("goal_id") or "")
        if ident in approved or (goal_id and goal_id in approved):
            findings.append(f"HOLD {label(ident)} owner={owner(task)} approval already covers task or goal")
    return findings


def scan_prs(repo, prs, now):
    findings = []
    old = []
    for pr in prs:
        if pr.get("draft"):
            continue
        number = pr["number"]
        seen = moment(pr.get("updated_at"))
        if seen is None:
            raise RuntimeError("PR has no readable update time")
        age = now - seen
        author = label((pr.get("user") or {}).get("login"))
        if age < timedelta(hours=48):
            continue
        if age <= timedelta(days=7):
            findings.append(f"PR {repo}#{number} owner={author} no update for 48h")
        else:
            old.append((author, f"{repo}#{number}", seen))
    findings.extend(oldest_summaries("PR", old))
    return findings


def scan_fly_receipts(receipts, tasks, now):
    if not isinstance(receipts, dict):
        raise RuntimeError("Fly delivery receipts unreadable")
    findings = []
    old = []
    for key, entry in receipts.items():
        if not isinstance(entry, dict):
            raise RuntimeError("Fly delivery receipt unreadable")
        status = entry.get("status")
        if not isinstance(status, str) or status not in DELIVERY_STATUSES:
            raise RuntimeError(f"Fly delivery receipt {label(key)} has unknown status")
        recorded_at = entry.get("recorded_at")
        if type(recorded_at) not in (int, float) or not 0 <= recorded_at <= now.timestamp() + 300:
            raise RuntimeError(f"Fly delivery receipt {label(key)} has unreadable time")
        age = max(0, now.timestamp() - recorded_at)
        if status not in FAILED_DELIVERIES and not (status == "launching" and age > 6 * 3600):
            continue
        task_id = entry.get("task_id") or str(key).partition("#task:")[2] or key
        who = owner(tasks[task_id]) if task_id in tasks else "ateles dev"
        if age <= 7 * 86400:
            findings.append(f"FLY {label(key)} owner={who} status={status}")
        else:
            old.append(("ateles dev", label(key), datetime.fromtimestamp(recorded_at, timezone.utc)))
    if old:
        findings.append(f"FLY older than 7d count={len(old)} oldest={min(old, key=lambda item: item[2])[1]}")
    return findings


class NeotomaRead:
    def __init__(self):
        base = os.environ.get("NEOTOMA_BASE_URL", "").rstrip("/")
        auth_value = os.environ.get("NEOTOMA_BEARER_TOKEN", "")
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme != "https" or not parsed.hostname or not auth_value:
            raise RuntimeError("production Neotoma read configuration missing")
        if set(parsed.hostname.split(".")) & {"dev", "test", "staging", "localhost"}:
            raise RuntimeError("Neotoma target is not production")
        self.base = base
        self.auth_value = auth_value

    def read(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data,
            headers={"Authorization": "Bearer " + self.auth_value, "Content-Type": "application/json",
                     "User-Agent": "ateles-client/1.0"},
            method="POST" if body is not None else "GET")
        with urllib.request.urlopen(req, timeout=60) as response:
            return json.load(response)

    def query(self, kind, filters):
        name = f"{kind} {filters}"

        def page_at(offset):
            result = self.read("/entities/query", {"entity_type": kind, "include_snapshots": True,
                "snapshot_filters": filters, "sort_by": "entity_id", "limit": PAGE, "offset": offset})
            if not isinstance(result, dict) or not isinstance(result.get("entities"), list):
                raise RuntimeError(f"Neotoma {name} has no entity list")
            return result

        for attempt in range(1, 4):
            first = page_at(0)
            total = first.get("total")
            if type(total) is not int or total < 0:
                raise RuntimeError(f"Neotoma total missing for {name}")
            if total > MAX_ROWS:
                raise RuntimeError(f"Neotoma {name} total exceeds {MAX_ROWS}")
            pages = [first["entities"]]
            for offset in range(PAGE, total, PAGE):
                pages.append(page_at(offset)["entities"])
            rows = [row for page in pages for row in page]
            ids = [row.get("entity_id") for row in rows if isinstance(row, dict)]
            if len(ids) == total and all(isinstance(ident, str) and ident for ident in ids) and len(set(ids)) == total:
                return rows
        raise RuntimeError(f"Neotoma {name} unique rows differ from total {total} after {attempt} tries")

    def held_tasks(self, state):
        filters = {"status": {"op": "eq", "value": state}}
        first = self.read("/entities/query", {"entity_type": "task", "include_snapshots": True,
            "snapshot_filters": filters, "sort_by": "entity_id", "limit": PAGE, "offset": 0})
        if not isinstance(first, dict) or type(first.get("total")) is not int or first["total"] < 0:
            raise RuntimeError(f"Neotoma held task total missing for {state}")
        total = first["total"]
        if total <= MAX_ROWS:
            return self.query("task", filters), 0
        low = self.query("task", {**filters, "title": {"op": "lt", "value": "G"}})
        high = self.query("task", {**filters, "title": {"op": "gte", "value": "G"}})
        if len({row["entity_id"] for row in low + high}) != len(low) + len(high):
            raise RuntimeError(f"Neotoma held task title split has duplicate rows for {state}")
        missing = total - len(low) - len(high)
        if missing < 0:
            raise RuntimeError(f"Neotoma held task total changed during title split for {state}")
        return low + high, missing

    def entity(self, ident):
        if not re.fullmatch(r"ent_[a-zA-Z0-9_]+", ident):
            raise RuntimeError("invalid goal entity ID")
        return self.read("/entities/" + ident)


def gh(path):
    result = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        raise RuntimeError("GitHub read failed")
    return json.loads(result.stdout)


def gh_pages(path, max_pages=4):
    rows = []
    for page in range(1, max_pages + 1):
        separator = "&" if "?" in path else "?"
        chunk = gh(f"{path}{separator}per_page=100&page={page}")
        if not isinstance(chunk, list):
            raise RuntimeError("GitHub returned no list")
        rows.extend(chunk)
        if len(chunk) < 100:
            return rows
    raise RuntimeError("GitHub read reached page bound")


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
    repos = [part.strip() for part in os.environ.get("ATELES_STALL_REPOS", "").split(",") if part.strip()]
    if not repos or any(not REPO_RE.fullmatch(repo) for repo in repos):
        raise RuntimeError("ATELES_STALL_REPOS must name operator repositories")
    client = NeotomaRead()
    tasks = []
    for priority in ("high", "urgent"):
        for state in OPEN_STATES:
            tasks.extend(client.query("task", {"priority": {"op": "eq", "value": priority},
                "status": {"op": "eq", "value": state}}))
    held = []
    untitled = 0
    for state in HOLD_STATES:
        rows, missing = client.held_tasks(state)
        held.extend(rows)
        untitled += missing
    held_tasks = {row["entity_id"]: row for row in held}
    task_ids = sorted(held_tasks)
    goal_ids = sorted({str(goal) for row in held_tasks.values()
        if (goal := snap(row).get("goal_entity_id") or snap(row).get("goal_id"))})
    briefs = []
    for field, ids in (("task_entity_id", task_ids), ("goal_entity_id", goal_ids)):
        for start in range(0, len(ids), PAGE):
            briefs.extend(client.query("checkpoint_brief", {  # vocab-ok: live record type
                "status": {"op": "eq", "value": "approved"},
                field: {"op": "in", "value": ids[start:start + PAGE]}}))
    approved = {str(snap(brief)[key]) for brief in briefs for key in ("task_entity_id", "goal_entity_id")
                if snap(brief).get(key)}
    owned_tasks = {row["entity_id"]: row for row in tasks}
    task_findings = scan_owned_tasks(owned_tasks.values(), now)
    findings = list(task_findings)
    task_count = len(owned_tasks)
    hold_findings = scan_approved_holds(held_tasks.values(), approved)
    if not findings:
        findings.append(f"TASK 0, checked {task_count} rows")
    findings.extend(hold_findings or [f"HOLD 0, checked {len(held_tasks)} rows"])
    if untitled:
        findings.append(f"HOLD {untitled} tasks without a title not checked")
    any_pr_findings = False
    for repo in repos:
        prs = gh_pages(f"repos/{repo}/pulls?state=open")
        pr_findings = scan_prs(repo, prs, now)
        any_pr_findings |= bool(pr_findings)
        findings.extend(pr_findings or [f"PR {repo} 0, checked {len(prs)} rows"])
    path = receipt_file()
    if not path.exists():
        raise RuntimeError("Fly ledger missing; empty builds cannot be checked")
    ledger = json.loads(path.read_text(encoding="utf-8"))
    ledger_now = datetime.now(timezone.utc)
    receipts = ledger.get("deliveries")
    fly_findings = scan_fly_receipts(receipts, {**owned_tasks, **held_tasks}, ledger_now)
    findings.extend(fly_findings or [f"FLY 0, checked {len(receipts)} rows"])
    if not any((task_findings, hold_findings, any_pr_findings, fly_findings)):
        if not probe_task:
            raise RuntimeError("zero findings unverified: configure a known stalled task probe")
        known = client.entity(probe_task)
        if not scan_owned_tasks([known], now):
            raise RuntimeError("probe task is no longer a known stalled case")
        if known.get("entity_id") not in {row.get("entity_id") for row in tasks}:
            raise RuntimeError("known stalled task missed by filtered query")
        raise RuntimeError("known stalled task missed by report")
    return sorted(set(findings))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-task", default=os.environ.get("ATELES_STALL_PROBE_TASK"),
                        help="known stalled task ID used to validate an otherwise empty report")
    args = parser.parse_args(argv)
    try:
        for finding in run(datetime.now(timezone.utc), args.probe_task):
            print(finding)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, urllib.error.URLError) as exc:
        print(f"STALL SCAN UNKNOWN: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
