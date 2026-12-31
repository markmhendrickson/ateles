"""Synthetic transcript and decision-record tests for the prompt watcher."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import stuck_prompt_detector as detector

NOW = datetime(2026, 12, 31, 20, tzinfo=timezone.utc)


def event(kind, when, content):
    return json.dumps({"type": kind, "timestamp": when.isoformat(), "message": {"content": content}})


def tool(when, name="Bash", ident="tool-1"):
    return event("assistant", when, [{"type": "tool_use", "id": ident, "name": name}])


def transcript(root, lines, session="desk", project="repo", modified=NOW):
    path = root / project / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    os.utime(path, (modified.timestamp(), modified.timestamp()))
    return path


def records(root, *, urgent=False, deadline="2027-01-01T10:00:00Z"):
    briefs = root / "briefs.ndjson"
    tasks = root / "tasks.ndjson"
    briefs.write_text(json.dumps({"entity_id": "brief-1", "snapshot": {"status": "awaiting_operator", "task_entity_id": "task-1"}}) + "\n")
    tasks.write_text(json.dumps({"entity_id": "task-1", "snapshot": {"status": "awaiting_approval", "priority": "urgent" if urgent else "normal", "deadline": deadline}}) + "\n")
    return briefs, tasks


def test_pending_call_reported_once_and_again_after_two_hours(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(minutes=25))])
    state = tmp_path / "state.json"
    findings = detector.scan_projects(root, state, NOW)
    assert len(findings) == 1
    assert findings[0].session_id == "desk"
    assert findings[0].tool_name == "Bash"
    assert detector.scan_projects(root, state, NOW + timedelta(hours=1)) == []
    assert len(detector.scan_projects(root, state, NOW + timedelta(hours=2, minutes=1))) == 1


def test_unconfirmed_notification_can_retry(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(minutes=25))])
    state = tmp_path / "state.json"
    assert len(detector.scan_projects(root, state, NOW, lambda *_: False)) == 1
    assert len(detector.scan_projects(root, state, NOW + timedelta(minutes=1))) == 1


def test_completed_ended_old_and_malformed_are_not_reported(tmp_path):
    root = tmp_path / "projects"
    old = NOW - timedelta(minutes=25)
    transcript(root, [tool(old), event("user", NOW, [{"type": "tool_result", "tool_use_id": "tool-1"}])], session="completed")
    transcript(root, [tool(old), event("assistant", NOW, [{"type": "text", "text": "done"}])], session="ended")
    transcript(root, [tool(old)], session="stale", modified=NOW - timedelta(hours=7))
    transcript(root, ["{malformed", json.dumps({"type": "assistant", "message": "bad"}), tool(NOW - timedelta(minutes=5))], session="malformed")
    assert detector.scan_projects(root, tmp_path / "state.json", NOW) == []


def test_desk_stale_urgent_and_repeat_suppression(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(hours=3), "AskUserQuestion")])
    briefs, tasks = records(tmp_path)
    state = tmp_path / "desk-state.json"
    sent = []
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, sent.append)
    assert sent == ["Decisions desk: 1 queued cards; earliest deadline 2027-01-01T10:00:00Z"]
    assert not detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW + timedelta(hours=1), sent.append)
    assert len(sent) == 1
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW + timedelta(hours=3, minutes=1), sent.append)


def test_desk_recent_prompt_waits_unless_urgent(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(minutes=30), "AskUserQuestion")])
    briefs, tasks = records(tmp_path)
    sent = []
    assert not detector.check_decisions_desk(root, "desk", briefs, tasks, tmp_path / "state.json", NOW, sent.append)
    records(tmp_path, urgent=True)
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, tmp_path / "state.json", NOW, sent.append)
    assert len(sent) == 1


def test_urgent_card_alerts_without_pending_prompt(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [event("assistant", NOW, [{"type": "text", "text": "done"}])])
    briefs, tasks = records(tmp_path, urgent=True)
    sent = []
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, tmp_path / "state.json", NOW, sent.append)
    assert sent == ["Decisions desk: 1 queued cards; earliest deadline 2027-01-01T10:00:00Z"]


def test_missing_desk_configuration_alerts_once(tmp_path):
    root = tmp_path / "projects"
    briefs, tasks = records(tmp_path)
    sent = []
    state = tmp_path / "state.json"
    assert detector.check_decisions_desk(root, "", briefs, tasks, state, NOW, sent.append)
    assert not detector.check_decisions_desk(root, "", briefs, tasks, state, NOW + timedelta(minutes=5), sent.append)
    assert sent == ["Decisions desk session id is not configured"]
