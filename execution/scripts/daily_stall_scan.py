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
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PAGE = 50
MAX_ROWS = 500
OPEN_STATES = ("pending", "in_progress", "open", "todo", "blocked", "awaiting_approval", "held")
HOLD_STATES = ("held", "awaiting_approval", "blocked")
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


def scan_owned_tasks(tasks, now):
    findings = []
    for task in tasks:
        fields = snap(task)
        if fields.get("priority") not in ("high", "urgent") or fields.get("status") not in OPEN_STATES:
            continue
        if owner(task) == "unknown":
            continue
        seen = moment(task.get("last_observation_at") or fields.get("last_observation_at") or task.get("created_at"))
        if seen is None:
            raise RuntimeError("owned task has no readable observation time")
        if now - seen >= timedelta(hours=48):
            findings.append(f"TASK {label(task.get('entity_id'))} owner={owner(task)} no observation for 48h")
    return findings


def scan_approved_holds(tasks, goals, approved_briefs=()):
    approved = set()
    for brief in approved_briefs:
        fields = snap(brief)
        if fields.get("status") == "approved":
            approved.update(str(fields[key]) for key in ("task_entity_id", "goal_entity_id") if fields.get(key))
    findings = []
    for task in tasks:
        fields = snap(task)
        if fields.get("status") not in HOLD_STATES:
            continue
        ident = str(task.get("entity_id") or "")
        goal_id = str(fields.get("goal_entity_id") or fields.get("goal_id") or "")
        goal = snap(goals[goal_id]) if goal_id in goals else {}
        direct = fields.get("approval_status") == "approved" or ident in approved
        inherited = bool(goal_id) and (goal.get("approval_status") == "approved" or goal.get("status") == "approved" or goal_id in approved)
        if direct or inherited:
            findings.append(f"HOLD {label(ident)} owner={owner(task)} approval already covers task or goal")
    return findings


def scan_prs(repo, prs, reviews_for, last_push_for, now):
    findings = []
    for pr in prs:
        number = pr["number"]
        reviews = reviews_for(number)
        review_times = [moment(review.get("submitted_at")) for review in reviews]
        if any(value is None for value in review_times):
            raise RuntimeError("PR review has no readable time")
        pushed = moment(last_push_for(number))
        created = moment(pr.get("created_at"))
        if pushed is None or created is None:
            raise RuntimeError("PR has no readable creation or push time")
        if now - max([pushed, created, *review_times]) >= timedelta(hours=24):
            author = label((pr.get("user") or {}).get("login"))
            requested = [label(user.get("login")) for user in pr.get("requested_reviewers") or []]
            responsible = ",".join(requested) if requested else author
            findings.append(f"PR {repo}#{number} owner={responsible} no review or push for 24h")
    return findings


def scan_fly_receipts(receipts):
    if not isinstance(receipts, dict):
        raise RuntimeError("Fly delivery receipts unreadable")
    findings = []
    for key, entry in receipts.items():
        if not isinstance(entry, dict):
            raise RuntimeError("Fly delivery receipt unreadable")
        if entry.get("status") == "no_changes" and not entry.get("commit") and not entry.get("run_id"):
            findings.append(f"FLY {label(key)} owner={label(entry.get('owner') or entry.get('agent') or 'cicada')} ended without commits or run record")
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
            headers={"Authorization": "Bearer " + self.auth_value, "Content-Type": "application/json"},
            method="POST" if body is not None else "GET")
        with urllib.request.urlopen(req, timeout=60) as response:
            return json.load(response)

    def query(self, kind, filters):
        rows = []
        for offset in range(0, MAX_ROWS, PAGE):
            result = self.read("/entities/query", {"entity_type": kind, "include_snapshots": True,
                "snapshot_filters": filters, "sort_by": "entity_id", "limit": PAGE, "offset": offset})
            page = result.get("entities")
            if not isinstance(page, list):
                raise RuntimeError("Neotoma query returned no entity list")
            rows.extend(page)
            if len(page) < PAGE:
                return rows
            if result.get("total") is not None and offset + len(page) >= result["total"]:
                return rows
        raise RuntimeError(f"bounded {kind} query reached {MAX_ROWS} rows")

    def entity(self, ident):
        if not re.fullmatch(r"ent_[a-zA-Z0-9_]+", ident):
            raise RuntimeError("invalid goal entity ID")
        return self.read("/entities/" + ident)

    def parent(self, ident):
        related = self.read("/entities/" + ident + "/relationships")
        edges = related.get("relationships")
        if not isinstance(edges, list):
            raise RuntimeError("task relationship read incomplete")
        targets = {edge.get("target_entity_id") for edge in edges
            if isinstance(edge, dict) and edge.get("relationship_type") == "PART_OF"
            and edge.get("source_entity_id") == ident}
        if len(targets) > 1:
            raise RuntimeError("task has ambiguous planning parent")
        return next(iter(targets), None)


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


def run(now, probe_task=None):
    if now.astimezone(ZoneInfo("Europe/Madrid")).hour < 8:
        raise RuntimeError("daily scan must run after 08:00 Madrid")
    repos = [part.strip() for part in os.environ.get("ATELES_STALL_REPOS", "").split(",") if part.strip()]
    if not repos or any(not REPO_RE.fullmatch(repo) for repo in repos):
        raise RuntimeError("ATELES_STALL_REPOS must name operator repositories")
    client = NeotomaRead()
    tasks = []
    for priority in ("high", "urgent"):
        tasks.extend(client.query("task", {"priority": {"op": "eq", "value": priority},
            "status": {"op": "in", "value": list(OPEN_STATES)}}))
    held = []
    for state in HOLD_STATES:
        held.extend(client.query("task", {"status": {"op": "eq", "value": state}}))
    goals = {}
    briefs = []
    checked_approvals = set()
    for task in held:
        fields = snap(task)
        ident = fields.get("goal_entity_id") or fields.get("goal_id")
        if not ident:
            ident = client.parent(task["entity_id"])
            if ident:
                fields["goal_entity_id"] = ident
        if ident and ident not in goals:
            goals[ident] = client.entity(ident)
        for target in (task["entity_id"], ident):
            if target and target not in checked_approvals:
                checked_approvals.add(target)
                briefs.extend(client.query("checkpoint_brief", {  # vocab-ok: live record type, retired name pending migration
                    "status": {"op": "eq", "value": "approved"},
                    "task_entity_id": {"op": "eq", "value": target},
                }))
    findings = scan_owned_tasks({row["entity_id"]: row for row in tasks}.values(), now)
    findings += scan_approved_holds({row["entity_id"]: row for row in held}.values(), goals, briefs)
    for repo in repos:
        prs = gh_pages(f"repos/{repo}/pulls?state=open")
        def reviews(number):
            return gh_pages(f"repos/{repo}/pulls/{number}/reviews")
        def push_time(number):
            # PR updated_at includes pushes; comments can delay a finding, never create one.
            return next(pr["updated_at"] for pr in prs if pr["number"] == number)
        findings += scan_prs(repo, prs, reviews, push_time, now)
    path = receipt_file()
    if not path.exists():
        raise RuntimeError("Fly ledger missing; empty builds cannot be checked")
    ledger = json.loads(path.read_text(encoding="utf-8"))
    findings += scan_fly_receipts(ledger.get("deliveries"))
    if not findings:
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
