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
        return parsed if parsed.tzinfo and parsed.utcoffset() is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _instant(value, action, source):
    parsed = _time(value)
    if parsed is None:
        raise DetectorUnavailable(action, source)
    return parsed


def _tail_events(path):
    with path.open("rb") as handle:
        for raw in handle:
            try:
                row = json.loads(raw)
            except (UnicodeDecodeError, ValueError):
                raise DetectorUnavailable("read transcript", path) from None
            if not isinstance(row, dict):
                raise DetectorUnavailable("read transcript", path)
            yield row


def pending_calls(path):
    """Return every tool use without a matching result in the transcript tail."""
    pending = {}
    for row in _tail_events(path):
        kind = row.get("type")
        if not isinstance(kind, str) or not kind:
            raise DetectorUnavailable("read transcript", path)
        if kind not in {"assistant", "user"}:
            continue
        message = row.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            continue  # Claude also stores plain user and assistant text as a string.
        if not isinstance(content, list):
            raise DetectorUnavailable("read transcript", path)
        if any(not isinstance(part, dict) for part in content):
            raise DetectorUnavailable("read transcript", path)
        if kind == "assistant":
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "tool_use":
                    continue
                ident, name = part.get("id"), part.get("name")
                if not isinstance(ident, str) or not ident or not isinstance(name, str) or not name:
                    raise DetectorUnavailable("read transcript", path)
                stamp = _instant(row.get("timestamp"), "read transcript", path)
                pending[ident] = Pending(path.stem, path.parent.name, ident, name, stamp)
        else:
            for part in content:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    ident = part.get("tool_use_id")
                    if not isinstance(ident, str) or not ident:
                        raise DetectorUnavailable("read transcript", path)
                    pending.pop(ident, None)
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
                paths = []
                for entry in transcripts:
                    if not entry.name.endswith(".jsonl"):
                        continue
                    if not entry.is_file():
                        raise DetectorUnavailable("read transcript", entry.path)
                    paths.append(Path(entry.path))
        except OSError as exc:
            raise DetectorUnavailable("read project directory", project) from exc
        yield from paths


def _require_now(now):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise DetectorUnavailable("read scan time", "now")


class DetectorUnavailable(Exception):
    def __init__(self, action, source):
        self.action = action
        self.source = source
        super().__init__(f"{action}: {source}")


def scan_projects(root, state_path, now, report=None):
    _require_now(now)
    state = _load_state(state_path) if report is not None else {}
    findings = []
    active = set()
    for path in _paths(root):
        try:
            calls = pending_calls(path)
        except OSError as exc:
            raise DetectorUnavailable("read transcript", path) from exc
        for pending in calls:
            if now - pending.started <= STUCK_AFTER:
                continue
            key = f"{pending.project}:{pending.session_id}:{pending.tool_use_id}"
            active.add(key)
            last = _instant(state[key], "read state", state_path) if key in state else None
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
        if not isinstance(brief.get("status"), str):
            raise DetectorUnavailable("read decision record", briefs_path)
        if brief.get("status") != "awaiting_operator":
            continue
        task_id = brief.get("task_entity_id")
        if not isinstance(task_id, str) or not task_id or task_id not in tasks:
            raise DetectorUnavailable("read decision record", briefs_path)
        task = tasks[task_id]
        if not isinstance(task.get("status"), str) or not isinstance(task.get("priority"), str):
            raise DetectorUnavailable("read decision record", tasks_path)
        deadline = task["deadline"] if "deadline" in task else task.get("due_at")
        if deadline is not None:
            _instant(deadline, "read decision record", tasks_path)
        cards[task_id] = (task["priority"] == "urgent", deadline)
    deadlines = [deadline for _, deadline in cards.values() if deadline is not None]
    earliest = min(deadlines, key=lambda value: _instant(value, "read decision record", tasks_path)) if deadlines else "none"
    return len(cards), earliest, any(urgent for urgent, _ in cards.values()), cards


def check_decisions_desk(root, session_id, briefs_path, tasks_path, state_path, now, alert):
    _require_now(now)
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
    count, deadline, urgent, cards = _queued_cards(briefs_path, tasks_path)
    pending = []
    for path in matching:
        try:
            pending.extend(pending_calls(path))
        except OSError as exc:
            raise DetectorUnavailable("read decisions desk transcript", path) from exc
    if state.pop("configuration_alerted", None) is not None:
        _save_state(state_path, state)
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
    if not isinstance(previous, dict):
        raise DetectorUnavailable("read state", state_path)
    last = _instant(previous["sent_at"], "read state", state_path) if "sent_at" in previous else None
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
