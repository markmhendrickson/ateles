#!/usr/bin/env python3
"""Report unanswered Claude tool calls and stale decisions-desk prompts.

Set ATELES_DECISIONS_DESK_SESSION_ID for --decisions-desk. The transcript root
is ~/.claude/projects by default. The plist is a template and is not installed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

TAIL_BYTES = 200 * 1024
RECENT_FILE = timedelta(hours=6)
STUCK_AFTER = timedelta(minutes=20)
DESK_AFTER = timedelta(hours=2)
STUCK_REPEAT = timedelta(hours=2)
DESK_REPEAT = timedelta(hours=3)


@dataclass(frozen=True)
class Pending:
    session_id: str
    project: str
    tool_use_id: str
    tool_name: str
    started: datetime


def _time(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None
    except (AttributeError, ValueError):
        return None


def _tail_events(path):
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - TAIL_BYTES))
        if size > TAIL_BYTES:
            handle.readline()  # discard a partial first line
        for raw in handle:
            try:
                row = json.loads(raw)
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(row, dict):
                yield row


def pending_call(path):
    """Only a final unanswered assistant tool_use can be pending."""
    candidate = None
    for row in _tail_events(path):
        kind = row.get("type")
        if kind not in {"assistant", "user"}:
            continue
        message = row.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            candidate = None
            continue
        uses = [part for part in content if isinstance(part, dict) and part.get("type") == "tool_use"]
        if kind == "assistant" and uses:
            part = uses[-1]
            stamp = _time(row.get("timestamp"))
            ident, name = part.get("id"), part.get("name")
            candidate = Pending(path.stem, path.parent.name, ident, name, stamp) if stamp and isinstance(ident, str) and isinstance(name, str) else None
        else:
            candidate = None
    return candidate


def _load_state(path):
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("unreadable detector state")
    return value


def _save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".stuck-prompt-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _paths(root):
    return root.glob("*/*.jsonl")


def scan_projects(root, state_path, now, report=None):
    state = _load_state(state_path)
    findings = []
    active = set()
    for path in _paths(root):
        try:
            if now - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) > RECENT_FILE:
                continue
            pending = pending_call(path)
        except OSError:
            continue
        if not pending or now - pending.started <= STUCK_AFTER:
            continue
        key = f"{pending.session_id}:{pending.tool_use_id}"
        active.add(key)
        last = _time(state.get(key))
        if last is None or now - last >= STUCK_REPEAT:
            findings.append(pending)
            if report is None or report(pending, now) is True:
                state[key] = now.isoformat()
    state = {key: value for key, value in state.items() if key in active}
    _save_state(state_path, state)
    return findings


def _records(path):
    with path.open() as handle:
        for line in handle:
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("snapshot"), dict):
                    raise ValueError("unreadable decision record")
                yield row


def _queued_cards(briefs_path, tasks_path):
    # The same checkpoint and task record shape read by decision_queue.py.
    tasks = {row["entity_id"]: row["snapshot"] for row in _records(tasks_path)}
    cards = {}
    for row in _records(briefs_path):
        brief = row["snapshot"]
        if brief.get("status") != "awaiting_operator":
            continue
        task_id = brief.get("task_entity_id")
        task = tasks.get(task_id, {})
        key = task_id or row["entity_id"]
        cards[key] = (task.get("priority") == "urgent", task.get("deadline") or task.get("due_at"))
    deadlines = [deadline for _, deadline in cards.values() if _time(deadline)]
    return len(cards), min(deadlines) if deadlines else "none", any(urgent for urgent, _ in cards.values())


def check_decisions_desk(root, session_id, briefs_path, tasks_path, state_path, now, alert):
    state = _load_state(state_path)
    if not session_id:
        key = "configuration_missing"
        message = "Decisions desk session id is not configured"
        fingerprint = key
    else:
        count, deadline, urgent = _queued_cards(briefs_path, tasks_path)
        pending = None
        for path in _paths(root):
            if path.stem == session_id:
                pending = pending_call(path)
                break
        # A non-AskUserQuestion tool_use can be waiting at Claude's permission gate.
        stale = pending is not None and now - pending.started > DESK_AFTER
        if count == 0 or not (stale or urgent):
            if state.pop("desk_alert", None) is not None:
                _save_state(state_path, state)
            return False
        key = "desk_alert"
        fingerprint = json.dumps([count, deadline])
        message = f"Decisions desk: {count} queued cards; earliest deadline {deadline}"
    previous = state.get(key, {})
    last = _time(previous.get("sent_at")) if isinstance(previous, dict) else None
    if isinstance(previous, dict) and previous.get("fingerprint") == fingerprint and last and now - last < DESK_REPEAT:
        return False
    if alert(message) is False:
        return False
    state[key] = {"fingerprint": fingerprint, "sent_at": now.isoformat()}
    _save_state(state_path, state)
    return True


def _notify(message):
    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from lib.notify import Notifier  # deferred so read-only scans need no notifier dependency

    notifier = Notifier()
    if not notifier.has_transport():
        raise RuntimeError("alert transport unavailable")
    return notifier.send(message, priority="critical", handler="stuck-prompt", retryable=True) is True


def _finding_line(finding, now):
    age = int((now - finding.started).total_seconds() // 60)
    return f"session={finding.session_id} project={finding.project} tool={finding.tool_name} age_minutes={age}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--projects-root", type=Path, default=Path.home() / ".claude" / "projects")
    parser.add_argument("--state", type=Path, default=Path.home() / ".local" / "state" / "ateles" / "stuck-prompts.json")
    parser.add_argument("--notify", action="store_true")
    parser.add_argument("--decisions-desk", action="store_true")
    parser.add_argument("--briefs", type=Path)
    parser.add_argument("--tasks", type=Path)
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    try:
        if args.decisions_desk:
            session_id = os.environ.get("ATELES_DECISIONS_DESK_SESSION_ID", "").strip()
            if session_id and (args.briefs is None or args.tasks is None):
                raise ValueError("decision records are required")
            desk_state = args.state.with_name(args.state.stem + "-decisions-desk.json")
            check_decisions_desk(args.projects_root, session_id, args.briefs, args.tasks, desk_state, now, _notify)
        else:
            report = (lambda finding, moment: _notify(_finding_line(finding, moment))) if args.notify else None
            for finding in scan_projects(args.projects_root, args.state, now, report):
                print(_finding_line(finding, now))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"stuck-prompt detector unavailable: {type(exc).__name__}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
