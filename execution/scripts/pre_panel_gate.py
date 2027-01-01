#!/usr/bin/env python3
"""Decision rules of the pre-panel gate: may this pull request head start a review panel?

Pure functions only. Nothing here reads GitHub, runs git, touches the file system or
handles signals: the command that gathers the facts and prints the verdict is added
separately. ``evaluate`` returns every reason a head cannot start a review (empty list:
it can). The newest record per check decides, newest by creation order; a malformed,
unresolved or unreadable check history never counts as green.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemons" / "apis"))
import check_pr_design_basis as design  # noqa: E402

GOOD = frozenset({"SUCCESS"})
RUN_STATUSES = frozenset({"QUEUED", "IN_PROGRESS", "COMPLETED", "WAITING", "REQUESTED", "PENDING"})
RUN_CONCLUSIONS = frozenset({"SUCCESS", "FAILURE", "NEUTRAL", "CANCELLED", "SKIPPED",
                             "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"})
STATUS_CONCLUSIONS = frozenset({"SUCCESS", "FAILURE", "ERROR", "PENDING"})


def _creation_order(check: dict) -> int:
    """Creation order of a check record: GitHub numbers runs and statuses in the order
    they were created, so the newest record has the highest id. A start time is not a
    creation order: an older run can start after a newer one was created, so a record
    without a usable id makes the history unreadable rather than guessed."""
    value = check.get("id")
    if type(value) is not int or value <= 0:
        raise ValueError("check id unreadable")
    return value


def _validate_check(check: dict) -> tuple[str, str]:
    """Reject every unreadable row before a newer record can supersede it."""
    if not isinstance(check, dict):
        raise ValueError("check row unreadable")
    name = check.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("check name unreadable")
    kind = check.get("kind", "check_run")
    if kind not in ("check_run", "status"):
        raise ValueError(f"check {name} has unreadable kind")
    status = check.get("status")
    if not isinstance(status, str) or status not in RUN_STATUSES:
        raise ValueError(f"check {name} has unreadable status")
    if "conclusion" not in check:
        raise ValueError(f"check {name} has unreadable conclusion")
    conclusion = check["conclusion"]
    if status == "COMPLETED":
        allowed = STATUS_CONCLUSIONS if kind == "status" else RUN_CONCLUSIONS
        if not isinstance(conclusion, str) or conclusion not in allowed:
            raise ValueError(f"check {name} has unreadable conclusion")
    elif conclusion not in (None, ""):
        raise ValueError(f"check {name} has unreadable conclusion")
    _creation_order(check)
    return kind, name


def latest_checks(checks: list[dict]) -> dict[tuple[str, str], dict]:
    """The newest record per check, newest by creation order. A malformed row, an
    unreadable id, or conflicting content for one (kind, id) makes the history
    unresolved. A commit status and a check run have separate id namespaces."""
    latest: dict[tuple[str, str], dict] = {}
    seen: dict[tuple[str, int], tuple[str, str, str | None]] = {}
    for check in checks:
        kind, name = _validate_check(check)
        key = (kind, name)
        order = _creation_order(check)
        identity = (kind, order)
        content = (name, check["status"], check["conclusion"])
        if identity in seen and seen[identity] != content:
            raise ValueError(f"check {name} has conflicting content for the same record")
        seen[identity] = content
        if key not in latest:
            latest[key] = check
            continue
        earlier = _creation_order(latest[key])
        if order > earlier:
            latest[key] = check
    return latest


def check_state(checks: list[dict]) -> tuple[str, list[str]]:
    if not isinstance(checks, list):
        return "unreadable", ["check list unreadable"]
    try:
        latest = latest_checks(checks)
    except (AttributeError, TypeError, ValueError) as exc:
        return "unreadable", [str(exc)]
    if not latest:
        return "pending", ["no checks reported"]
    labels = {"check_run": "check run", "status": "status"}
    pending = sorted(f"pending: {labels[kind]} '{name}'" for (kind, name), row in latest.items()
                     if row.get("status") != "COMPLETED")
    red = sorted(f"failed: {labels[kind]} '{name}'" for (kind, name), row in latest.items()
                 if row.get("status") == "COMPLETED" and row.get("conclusion") not in GOOD)
    return ("red" if red else "pending" if pending else "green"), red + pending


def _count(pr: dict, key: str) -> int | None:
    value = pr.get(key)
    return value if type(value) is int and value >= 0 else None


def evaluate(pr: dict, *, scan_clean, size_limit: int = 1200) -> list[str]:
    """Return every reason this head cannot start the requested review."""
    if not isinstance(pr, dict):
        return ["pull request unreadable"]
    reasons: list[str] = []
    head = pr.get("headRefOid")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        reasons.append("head unreadable")
    state, names = check_state(pr.get("statusCheckRollup"))
    if state != "green":
        reasons.append(f"checks {state}: {', '.join(names)}")
    body = pr.get("body")
    if not isinstance(body, str):
        reasons.append("Design basis: body unreadable")
    else:
        values = design.design_basis_lines(body)
        if not values:
            reasons.append("Design basis: line missing")
        else:
            judged = [design.judge_value(value) for value in values]
            if not any(ok for ok, _ in judged):
                reasons.append("Design basis: " + "; ".join(why for _, why in judged))
    additions, deletions = _count(pr, "additions"), _count(pr, "deletions")
    if additions is None or deletions is None:
        reasons.append("changed-line counts unreadable")
    elif type(size_limit) is not int or size_limit < 0:
        reasons.append("size limit unreadable")
    elif additions + deletions > size_limit:
        reasons.append(f"size {additions + deletions} exceeds {size_limit} changed lines")
    try:
        scan_passed = scan_clean() is True
    except Exception:
        scan_passed = False
    if not scan_passed:
        reasons.append("secret and personal-data scan failed or unreadable")
    return reasons
