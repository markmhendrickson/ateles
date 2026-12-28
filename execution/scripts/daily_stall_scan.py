#!/usr/bin/env python3
"""Read-only daily stall report for the coordinator's first post-08:00 Madrid heartbeat.

Run once per day from that heartbeat; this command creates no schedule or state.
Set NEOTOMA_BASE_URL, NEOTOMA_PROD_BASE_URL (the same address: the scan reads no other
server), NEOTOMA_BEARER_TOKEN and ATELES_STALL_REPOS (comma-separated owner/repo names). GitHub reads use the existing gh login. A nonzero exit means a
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
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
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
    if not isinstance(row, dict) or not isinstance(row.get("snapshot"), dict):
        raise RuntimeError("Neotoma row has no readable snapshot")
    return row["snapshot"]


def text(fields, key):
    """A field that must be text or absent. Anything else ends the scan."""
    value = fields.get(key)
    if value is not None and not isinstance(value, str):
        raise RuntimeError(f"{key} is not text")
    return value


def goal_of(row):
    fields = snap(row)
    return text(fields, "goal_entity_id") or text(fields, "goal_id")


def approved_ids(briefs):
    """Tasks and goals with an approved record. A record without a readable status ends the scan."""
    found = set()
    for brief in briefs:
        fields = snap(brief)
        status = text(fields, "status")
        if not status or not status.strip():
            raise RuntimeError("approval record has no readable status")
        if status == "approved":
            found.update(filter(None, (text(fields, "task_entity_id"), text(fields, "goal_entity_id"))))
    return found


def matches(row, filters):
    """Whether a row carries the values its query asked for. An unreadable row raises."""
    fields = snap(row)
    if not isinstance(row.get("entity_id"), str) or not row["entity_id"]:
        raise RuntimeError("Neotoma row has no ID")
    return all(fields.get(key) in (rule["value"] if rule["op"] == "in" else [rule["value"]])
               for key, rule in filters.items())


def label(value):
    return " ".join(str(value or "unknown").split())[:100]


def owner(row):
    fields = snap(row)
    names = [text(fields, key) for key in ("current_owner", "assigned_to", "owner")]
    return label(next((name for name in names if name), None))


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
        if snap(task).get("status") not in HOLD_STATES:
            continue
        ident = str(task.get("entity_id") or "")
        goal_id = goal_of(task)
        if ident in approved or (goal_id and goal_id in approved):
            findings.append(f"HOLD {label(ident)} owner={owner(task)} approval already covers task or goal")
    return findings


def scan_prs(repo, prs, now):
    findings = []
    old = []
    for pr in prs:
        if not isinstance(pr, dict) or type(pr.get("number")) is not int:
            raise RuntimeError("PR row unreadable")
        number = pr["number"]
        # GitHub gives a null user when the author's account is gone.
        user = pr["user"] if "user" in pr else ""
        if type(pr.get("draft")) is not bool or not (user is None or (
                isinstance(user, dict) and isinstance(user.get("login"), str) and user["login"].strip())):
            raise RuntimeError(f"PR #{number} has no readable draft state or author")
        if pr["draft"]:
            continue
        seen = moment(pr.get("updated_at"))
        if seen is None:
            raise RuntimeError("PR has no readable update time")
        age = now - seen
        author = label(user["login"] if user else None)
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
        task_id = text(entry, "task_id") or str(key).partition("#task:")[2] or key
        age = max(0, now.timestamp() - recorded_at)
        if status not in FAILED_DELIVERIES and not (status == "launching" and age > 6 * 3600):
            continue
        who = owner(tasks[task_id]) if task_id in tasks else "unknown"
        if who == "unknown":
            who = FLY_OWNER
        if age <= 7 * 86400:
            findings.append(f"FLY {label(key)} owner={who} status={status}")
        else:
            old.append((who, label(key), datetime.fromtimestamp(recorded_at, timezone.utc)))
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
        if not re.fullmatch(r"ent_[a-zA-Z0-9_]+", ident):
            raise RuntimeError("invalid probe entity ID")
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
    held_tasks = {row["entity_id"]: row for state in HOLD_STATES
                  for row in client.query("task", {"status": {"op": "eq", "value": state}})}
    task_ids = sorted(held_tasks)
    goal_ids = sorted({goal for row in held_tasks.values() if (goal := goal_of(row))})
    briefs = []
    for field, ids in (("task_entity_id", task_ids), ("goal_entity_id", goal_ids)):
        for start in range(0, len(ids), PAGE):
            # No status filter: it would hide a record whose status cannot be read.
            briefs.extend(client.query("checkpoint_brief", {  # vocab-ok: live record type
                field: {"op": "in", "value": ids[start:start + PAGE]}}))
    approved = approved_ids(briefs)
    owned_tasks = {row["entity_id"]: row for row in tasks}
    task_findings = scan_owned_tasks(owned_tasks.values(), now)
    findings = list(task_findings)
    task_count = len(owned_tasks)
    hold_findings = scan_approved_holds(held_tasks.values(), approved)
    if not findings:
        findings.append(f"TASK 0, checked {task_count} rows")
    findings.extend(hold_findings or [f"HOLD 0, checked {len(held_tasks)} rows"])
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
    if not isinstance(ledger, dict):
        raise RuntimeError("Fly ledger unreadable")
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
        findings = run(datetime.now(timezone.utc), args.probe_task)
    except Exception as exc:  # noqa: BLE001 — whatever went wrong, the report is unknown
        print(f"STALL SCAN UNKNOWN: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    for finding in findings:
        print(finding)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
