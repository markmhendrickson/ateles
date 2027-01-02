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


def pending_calls(path):
    """Return every tool use without a matching result in the transcript tail."""
    pending = {}
    for row in _tail_events(path):
        kind = row.get("type")
        if kind not in {"assistant", "user"}:
            continue
        message = row.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        if kind == "assistant":
            stamp = _time(row.get("timestamp"))
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "tool_use":
                    continue
                ident, name = part.get("id"), part.get("name")
                if stamp and isinstance(ident, str) and isinstance(name, str):
                    pending[ident] = Pending(path.stem, path.parent.name, ident, name, stamp)
        else:
            for part in content:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    pending.pop(part.get("tool_use_id"), None)
    return list(pending.values())


def _load_state(path):
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, ValueError) as exc:
        raise DetectorUnavailable("read state", path) from exc
    if not isinstance(value, dict):
        raise DetectorUnavailable("read state", path)
    return value


def _save_state(path, state):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".stuck-prompt-", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w") as handle:
                os.fchmod(handle.fileno(), 0o600)
                json.dump(state, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except OSError as exc:
        raise DetectorUnavailable("write state", path) from exc


def _paths(root):
    try:
        with os.scandir(root) as projects:
            project_paths = [Path(entry.path) for entry in projects if entry.is_dir()]
    except OSError as exc:
        raise DetectorUnavailable("read projects root", root) from exc
    for project in project_paths:
        try:
            with os.scandir(project) as transcripts:
                paths = [Path(entry.path) for entry in transcripts if entry.is_file() and entry.name.endswith(".jsonl")]
        except OSError as exc:
            raise DetectorUnavailable("read project directory", project) from exc
        yield from paths


class DetectorUnavailable(Exception):
    def __init__(self, action, source):
        self.action = action
        self.source = source
        super().__init__(f"{action}: {source}")


def scan_projects(root, state_path, now, report=None):
    state = _load_state(state_path) if report is not None else {}
    findings = []
    active = set()
    for path in _paths(root):
        try:
            if now - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) > RECENT_FILE:
                continue
            calls = pending_calls(path)
        except OSError as exc:
            raise DetectorUnavailable("read transcript", path) from exc
        for pending in calls:
            if now - pending.started <= STUCK_AFTER:
                continue
            key = f"{pending.project}:{pending.session_id}:{pending.tool_use_id}"
            active.add(key)
            last = _time(state.get(key))
            if report is None or last is None or now - last >= STUCK_REPEAT:
                findings.append(pending)
                if report is not None and report(pending, now) is True:
                    state[key] = now.isoformat()
                    _save_state(state_path, state)
    if report is not None:
        state = {key: value for key, value in state.items() if key in active}
        _save_state(state_path, state)
    return findings


def _records(path):
    try:
        with path.open() as handle:
            for line in handle:
                if line.strip():
                    row = json.loads(line)
                    if (not isinstance(row, dict) or not isinstance(row.get("snapshot"), dict)
                            or not isinstance(row.get("entity_id"), str) or not row["entity_id"]):
                        raise DetectorUnavailable("read decision record", path)
                    yield row
    except (OSError, UnicodeError, ValueError) as exc:
        raise DetectorUnavailable("read decision record", path) from exc


def _queued_cards(briefs_path, tasks_path):
    # The same checkpoint and task record shape read by decision_queue.py.
    tasks = {row["entity_id"]: row["snapshot"] for row in _records(tasks_path)}
    latest_briefs = {row["entity_id"]: row["snapshot"] for row in _records(briefs_path)}
    cards = {}
    for brief_id, brief in latest_briefs.items():
        if brief.get("status") != "awaiting_operator":
            continue
        task_id = brief.get("task_entity_id")
        task = tasks.get(task_id, {})
        key = task_id or brief_id
        cards[key] = (task.get("priority") == "urgent", task.get("deadline") or task.get("due_at"))
    deadlines = [deadline for _, deadline in cards.values() if _time(deadline)]
    return len(cards), min(deadlines) if deadlines else "none", any(urgent for urgent, _ in cards.values()), cards


def check_decisions_desk(root, session_id, briefs_path, tasks_path, state_path, now, alert):
    state = _load_state(state_path)
    paths = list(_paths(root))
    configuration_error = None
    matching = []
    if not session_id or session_id == "CONFIGURED_SESSION_ID":
        configuration_error = "Decisions desk session id is not configured"
    else:
        matching = [path for path in paths if path.stem == session_id]
        if not matching:
            configuration_error = "Decisions desk session id has no matching transcript"
    if configuration_error:
        previously_alerted = state.get("configuration_alerted", False)
        if not isinstance(previously_alerted, bool):
            raise DetectorUnavailable("read state", state_path)
        if previously_alerted:
            return False
        if alert(configuration_error) is False:
            return False
        state["configuration_alerted"] = True
        _save_state(state_path, state)
        return True
    if state.pop("configuration_alerted", None) is not None:
        _save_state(state_path, state)
    count, deadline, urgent, cards = _queued_cards(briefs_path, tasks_path)
    pending = []
    for path in matching:
        try:
            pending.extend(pending_calls(path))
        except OSError as exc:
            raise DetectorUnavailable("read decisions desk transcript", path) from exc
    # A non-AskUserQuestion tool_use can be waiting at Claude's permission gate.
    stale_ids = sorted(f"{call.project}:{call.session_id}:{call.tool_use_id}" for call in pending if now - call.started > DESK_AFTER)
    if not (stale_ids or urgent):
        if state.pop("desk_alert", None) is not None:
            _save_state(state_path, state)
        return False
    key = "desk_alert"
    fingerprint = json.dumps([sorted((ident, *values) for ident, values in cards.items()), stale_ids])
    causes = []
    if urgent:
        causes.append("urgent card queued")
    if stale_ids:
        causes.append("stale prompt pending")
    message = f"Decisions desk: {count} queued cards; earliest deadline {deadline}; {', '.join(causes)}"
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


def _send_notification(message):
    try:
        if _notify(message) is not True:
            raise DetectorUnavailable("send notification", "alert transport")
    except Exception as exc:
        raise DetectorUnavailable("send notification", "alert transport") from exc
    return True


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
                raise DetectorUnavailable("read decision records", "missing --briefs or --tasks")
            desk_state = args.state.with_name(args.state.stem + "-decisions-desk.json")
            check_decisions_desk(args.projects_root, session_id, args.briefs, args.tasks, desk_state, now, _send_notification)
        else:
            report = (lambda finding, moment: _send_notification(_finding_line(finding, moment))) if args.notify else None
            for finding in scan_projects(args.projects_root, args.state, now, report):
                print(_finding_line(finding, now))
    except DetectorUnavailable as exc:
        print(f"stuck-prompt detector unavailable: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError):
        print("stuck-prompt detector unavailable: scan input or notification action failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
