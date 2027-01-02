"""Synthetic transcript and decision-record tests for the prompt watcher."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import stuck_prompt_detector as detector

NOW = datetime(2026, 12, 31, 20, tzinfo=timezone.utc)


def event(kind, when, content):
    return json.dumps({"type": kind, "timestamp": when.isoformat(), "message": {"content": content}})


def tool(when, name="Bash", ident="tool-1"):
    return event("assistant", when, [{"type": "tool_use", "id": ident, "name": name}])


def parallel_tools(when, count):
    return event("assistant", when, [{"type": "tool_use", "id": f"tool-{number}", "name": "Bash"} for number in range(count)])


def result(when, ident):
    return event("user", when, [{"type": "tool_result", "tool_use_id": ident}])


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
    findings = detector.scan_projects(root, state, NOW, lambda *_: True)
    assert len(findings) == 1
    assert findings[0].session_id == "desk"
    assert findings[0].tool_name == "Bash"
    assert detector.scan_projects(root, state, NOW + timedelta(hours=1), lambda *_: True) == []
    assert len(detector.scan_projects(root, state, NOW + timedelta(hours=2, minutes=1), lambda *_: True)) == 1


def test_unconfirmed_notification_can_retry(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(minutes=25))])
    state = tmp_path / "state.json"
    assert len(detector.scan_projects(root, state, NOW, lambda *_: False)) == 1
    assert len(detector.scan_projects(root, state, NOW + timedelta(minutes=1))) == 1


def test_parallel_tool_results_leave_unanswered_call_pending(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [parallel_tools(NOW - timedelta(minutes=25), 2), result(NOW, "tool-0")])
    findings = detector.scan_projects(root, tmp_path / "state.json", NOW)
    assert [finding.tool_use_id for finding in findings] == ["tool-1"]


def test_plain_text_content_does_not_hide_pending_tool(tmp_path):
    root = tmp_path / "projects"
    plain = json.dumps({"type": "user", "message": {"content": "plain text"}})
    transcript(root, [tool(NOW - timedelta(minutes=25)), plain])
    assert [finding.tool_use_id for finding in detector.scan_projects(root, tmp_path / "state.json", NOW)] == ["tool-1"]


def test_three_parallel_calls_partial_results(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [parallel_tools(NOW - timedelta(minutes=25), 3), result(NOW, "tool-1")])
    findings = detector.scan_projects(root, tmp_path / "state.json", NOW)
    assert [finding.tool_use_id for finding in findings] == ["tool-0", "tool-2"]


def test_read_only_scan_does_not_suppress_notification(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(minutes=25))])
    state = tmp_path / "state.json"
    assert len(detector.scan_projects(root, state, NOW)) == 1
    sent = []
    assert len(detector.scan_projects(root, state, NOW + timedelta(minutes=1), lambda finding, _: sent.append(finding) or True)) == 1
    assert len(sent) == 1
    assert state.stat().st_mode & 0o777 == 0o600


def test_completed_and_ended_are_not_reported_but_idle_pending_is(tmp_path):
    root = tmp_path / "projects"
    old = NOW - timedelta(minutes=25)
    transcript(root, [tool(old), event("user", NOW, [{"type": "tool_result", "tool_use_id": "tool-1"}])], session="completed")
    transcript(root, [tool(old), result(NOW, "tool-1"), event("assistant", NOW, [{"type": "text", "text": "done"}])], session="ended")
    transcript(root, [tool(old)], session="stale", modified=NOW - timedelta(hours=7))
    findings = detector.scan_projects(root, tmp_path / "state.json", NOW)
    assert [finding.session_id for finding in findings] == ["stale"]


def test_stuck_and_repeat_threshold_boundaries_with_offset(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool((NOW - timedelta(minutes=20)).astimezone(timezone(timedelta(hours=-5))))])
    state = tmp_path / "state.json"
    assert detector.scan_projects(root, state, NOW) == []
    assert len(detector.scan_projects(root, state, NOW + timedelta(microseconds=1), lambda *_: True)) == 1
    saved = json.loads(state.read_text())
    key = next(iter(saved))
    saved[key] = (NOW + timedelta(microseconds=1)).astimezone(timezone(timedelta(hours=3))).isoformat()
    state.write_text(json.dumps(saved))
    assert detector.scan_projects(root, state, NOW + timedelta(hours=2), lambda *_: True) == []
    assert len(detector.scan_projects(root, state, NOW + timedelta(hours=2, microseconds=1), lambda *_: True)) == 1


def test_incomplete_transcript_preserves_alert_and_cli_reports_source(tmp_path, capsys):
    root = tmp_path / "projects"
    path = transcript(root, [tool(NOW - timedelta(minutes=25))])
    state = tmp_path / "state.json"
    assert len(detector.scan_projects(root, state, NOW, lambda *_: True)) == 1
    previous = state.read_text()
    for bad in ("{malformed", json.dumps({"type": "assistant", "message": "bad"}),
                json.dumps({"message": {"content": []}}),
                json.dumps({"type": "user", "message": {"content": [None]}}),
                json.dumps({"type": "assistant", "timestamp": "2026-12-31T19:00:00", "message": {"content": [{"type": "tool_use", "id": "x", "name": "Bash"}]}})):
        path.write_text(bad + "\n")
        with pytest.raises(detector.DetectorUnavailable):
            detector.scan_projects(root, state, NOW, lambda *_: True)
        assert state.read_text() == previous
        assert detector.main(["--projects-root", str(root), "--state", str(state)]) != 0
        output = capsys.readouterr()
        assert str(path) in output.err
        assert bad not in output.err


def test_malformed_prefix_of_large_transcript_is_unavailable(tmp_path):
    root = tmp_path / "projects"
    path = transcript(root, ["{malformed", event("assistant", NOW, [{"type": "text", "text": "x" * (200 * 1024)}])])
    with pytest.raises(detector.DetectorUnavailable) as error:
        detector.scan_projects(root, tmp_path / "state.json", NOW)
    assert str(path) in str(error.value)


def test_naive_scan_time_is_unavailable(tmp_path):
    with pytest.raises(detector.DetectorUnavailable):
        detector.scan_projects(tmp_path, tmp_path / "state.json", NOW.replace(tzinfo=None))


def test_skipped_transcript_file_is_unavailable(tmp_path, capsys):
    root = tmp_path / "projects"
    project = root / "repo"
    project.mkdir(parents=True)
    skipped = project / "desk.jsonl"
    skipped.mkdir()
    assert detector.main(["--projects-root", str(root)]) != 0
    assert str(skipped) in capsys.readouterr().err


def test_desk_stale_urgent_and_repeat_suppression(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(hours=3), "AskUserQuestion")])
    briefs, tasks = records(tmp_path)
    state = tmp_path / "desk-state.json"
    sent = []
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, sent.append)
    assert sent == ["Decisions desk: 1 queued cards; earliest deadline 2027-01-01T10:00:00Z; stale prompt pending"]
    assert not detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW + timedelta(hours=1), sent.append)
    assert len(sent) == 1
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW + timedelta(hours=3, minutes=1), sent.append)


def test_queued_cards_chooses_earliest_instant_across_offsets(tmp_path):
    briefs, tasks = records(tmp_path, deadline="2027-01-01T10:00:00-05:00")
    with briefs.open("a") as handle:
        handle.write(json.dumps({"entity_id": "brief-2", "snapshot": {"status": "awaiting_operator", "task_entity_id": "task-2"}}) + "\n")
    with tasks.open("a") as handle:
        handle.write(json.dumps({"entity_id": "task-2", "snapshot": {"status": "awaiting_approval", "priority": "urgent", "deadline": "2027-01-01T11:00:00Z"}}) + "\n")
    assert detector._queued_cards(briefs, tasks)[1] == "2027-01-01T11:00:00Z"


def test_desk_threshold_and_repeat_boundary_with_offset(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool((NOW - timedelta(hours=2)).astimezone(timezone(timedelta(hours=2))))])
    briefs, tasks = records(tmp_path)
    state = tmp_path / "state.json"
    sent = []
    assert not detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, sent.append)
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW + timedelta(microseconds=1), sent.append)
    saved = json.loads(state.read_text())
    saved["desk_alert"]["sent_at"] = (NOW + timedelta(microseconds=1)).astimezone(timezone(timedelta(hours=-5))).isoformat()
    state.write_text(json.dumps(saved))
    assert not detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW + timedelta(hours=3), sent.append)
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW + timedelta(hours=3, microseconds=1), sent.append)


def test_desk_unconfirmed_alert_can_retry(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(hours=3))])
    briefs, tasks = records(tmp_path)
    for session in ("desk", "unknown"):
        state = tmp_path / f"{session}.json"
        sent = []
        assert not detector.check_decisions_desk(root, session, briefs, tasks, state, NOW, lambda message: sent.append(message) or False)
        assert not state.exists() or ("desk_alert" not in json.loads(state.read_text()) and "configuration_alerted" not in json.loads(state.read_text()))
        assert detector.check_decisions_desk(root, session, briefs, tasks, state, NOW + timedelta(minutes=1), sent.append)
        assert len(sent) == 2


def test_missing_task_and_required_fields_preserve_desk_alert(tmp_path, capsys, monkeypatch):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(hours=3))])
    briefs, tasks = records(tmp_path)
    state = tmp_path / "state.json"
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, lambda _: True)
    previous = state.read_text()
    monkeypatch.setenv("ATELES_DECISIONS_DESK_SESSION_ID", "desk")
    for row in ({"entity_id": "task-other", "snapshot": {"status": "awaiting_approval", "priority": "normal"}},
                {"entity_id": "task-1", "snapshot": {"status": "awaiting_approval"}},
                {"entity_id": "task-1", "snapshot": {"status": "awaiting_approval", "priority": "normal", "deadline": ""}},
                {"entity_id": "task-1", "snapshot": {"status": "awaiting_approval", "priority": "normal", "deadline": "2027-01-01T10:00:00"}}):
        tasks.write_text(json.dumps(row) + "\n")
        with pytest.raises(detector.DetectorUnavailable):
            detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, lambda _: True)
        assert detector.main(["--decisions-desk", "--projects-root", str(root), "--briefs", str(briefs), "--tasks", str(tasks), "--state", str(tmp_path / "state.json")]) != 0
        error = capsys.readouterr().err
        assert str(tasks) in error or str(briefs) in error
        assert state.read_text() == previous
    tasks.write_text(json.dumps({"entity_id": "task-1", "snapshot": {"status": "awaiting_approval", "priority": "normal"}}) + "\n")
    briefs.write_text(json.dumps({"entity_id": "brief-1", "snapshot": {"status": "awaiting_operator"}}) + "\n")
    with pytest.raises(detector.DetectorUnavailable):
        detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, lambda _: True)
    assert state.read_text() == previous


def test_desk_malformed_transcript_preserves_alert(tmp_path):
    root = tmp_path / "projects"
    path = transcript(root, [tool(NOW - timedelta(hours=3))])
    briefs, tasks = records(tmp_path)
    state = tmp_path / "state.json"
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, lambda _: True)
    previous = state.read_text()
    path.write_text("{malformed\n")
    with pytest.raises(detector.DetectorUnavailable):
        detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, lambda _: True)
    assert state.read_text() == previous


def test_complete_answer_clears_alert(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(hours=3))])
    briefs, tasks = records(tmp_path)
    state = tmp_path / "state.json"
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, lambda _: True)
    transcript(root, [tool(NOW - timedelta(hours=3)), result(NOW, "tool-1")])
    assert not detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, lambda _: True)
    assert "desk_alert" not in json.loads(state.read_text())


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
    assert sent == ["Decisions desk: 1 queued cards; earliest deadline 2027-01-01T10:00:00Z; urgent card queued"]


def test_missing_desk_configuration_alerts_once(tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    briefs, tasks = records(tmp_path)
    sent = []
    state = tmp_path / "state.json"
    assert detector.check_decisions_desk(root, "", briefs, tasks, state, NOW, sent.append)
    assert not detector.check_decisions_desk(root, "", briefs, tasks, state, NOW + timedelta(minutes=5), sent.append)
    assert not detector.check_decisions_desk(root, "", briefs, tasks, state, NOW + timedelta(hours=3, minutes=1), sent.append)
    assert sent == ["Decisions desk session id is not configured"]


def test_stale_prompt_alerts_without_cards(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(hours=3))])
    briefs, tasks = records(tmp_path)
    briefs.write_text("")
    sent = []
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, tmp_path / "state.json", NOW, sent.append)
    assert "0 queued cards" in sent[0]
    assert "stale prompt pending" in sent[0]


def test_resolved_brief_is_not_queued(tmp_path):
    briefs, tasks = records(tmp_path, urgent=True)
    with briefs.open("a") as handle:
        handle.write(json.dumps({"entity_id": "brief-1", "snapshot": {"status": "resolved", "task_entity_id": "task-1"}}) + "\n")
    assert detector._queued_cards(briefs, tasks)[0] == 0


def test_new_alert_cause_changes_fingerprint(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(minutes=30))])
    briefs, tasks = records(tmp_path, urgent=True)
    sent = []
    state = tmp_path / "state.json"
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, sent.append)
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW + timedelta(hours=2), sent.append)
    assert len(sent) == 2


def test_newly_urgent_card_changes_fingerprint(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(hours=3))])
    briefs, tasks = records(tmp_path)
    sent = []
    state = tmp_path / "state.json"
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW, sent.append)
    records(tmp_path, urgent=True)
    assert detector.check_decisions_desk(root, "desk", briefs, tasks, state, NOW + timedelta(minutes=5), sent.append)
    assert len(sent) == 2


def test_placeholder_and_unmatched_session_alert_once(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(hours=3))], session="actual")
    briefs, tasks = records(tmp_path)
    for session in ("CONFIGURED_SESSION_ID", "unknown"):
        sent = []
        state = tmp_path / f"{session}.json"
        assert detector.check_decisions_desk(root, session, briefs, tasks, state, NOW, sent.append)
        assert not detector.check_decisions_desk(root, session, briefs, tasks, state, NOW + timedelta(hours=4), sent.append)
        assert len(sent) == 1


def test_configuration_alert_resets_after_valid_session(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [event("assistant", NOW, [{"type": "text", "text": "done"}])], session="actual")
    briefs, tasks = records(tmp_path)
    sent = []
    state = tmp_path / "state.json"
    assert detector.check_decisions_desk(root, "unknown", briefs, tasks, state, NOW, sent.append)
    assert not detector.check_decisions_desk(root, "actual", briefs, tasks, state, NOW, sent.append)
    assert detector.check_decisions_desk(root, "unknown", briefs, tasks, state, NOW + timedelta(minutes=5), sent.append)
    assert len(sent) == 2


def test_cli_reports_unreadable_transcript(tmp_path, monkeypatch, capsys):
    root = tmp_path / "projects"
    path = transcript(root, [tool(NOW - timedelta(minutes=25))], modified=datetime.now(timezone.utc))
    def unreadable(_):
        raise OSError("private detail")
    monkeypatch.setattr(detector, "pending_calls", unreadable, raising=False)
    assert detector.main(["--projects-root", str(root), "--state", str(tmp_path / "state.json")]) != 0
    output = capsys.readouterr()
    assert str(path) in output.err
    assert "private detail" not in output.err
    assert "unavailable" in output.err
    assert "all clear" not in output.out.lower()


def test_cli_reports_missing_projects_root(tmp_path, capsys):
    root = tmp_path / "missing"
    assert detector.main(["--projects-root", str(root), "--state", str(tmp_path / "state.json")]) != 0
    output = capsys.readouterr()
    assert str(root) in output.err
    assert "all clear" not in output.out.lower()


def test_cli_reports_missing_desk_projects_root(tmp_path, monkeypatch, capsys):
    briefs, tasks = records(tmp_path)
    monkeypatch.setenv("ATELES_DECISIONS_DESK_SESSION_ID", "desk")
    root = tmp_path / "missing"
    assert detector.main(["--decisions-desk", "--projects-root", str(root), "--briefs", str(briefs), "--tasks", str(tasks), "--state", str(tmp_path / "state.json")]) != 0
    assert str(root) in capsys.readouterr().err


def test_cli_names_missing_decision_record_arguments(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ATELES_DECISIONS_DESK_SESSION_ID", "desk")
    assert detector.main(["--decisions-desk", "--projects-root", str(tmp_path), "--state", str(tmp_path / "state.json")]) != 0
    assert "missing --briefs or --tasks" in capsys.readouterr().err


def test_cli_reports_malformed_decision_row(tmp_path, monkeypatch, capsys):
    root = tmp_path / "projects"
    transcript(root, [tool(NOW - timedelta(hours=3))], modified=datetime.now(timezone.utc))
    briefs, tasks = records(tmp_path)
    tasks.write_text(json.dumps({"snapshot": {"priority": "urgent"}}) + "\n")
    monkeypatch.setenv("ATELES_DECISIONS_DESK_SESSION_ID", "desk")
    assert detector.main(["--decisions-desk", "--projects-root", str(root), "--briefs", str(briefs), "--tasks", str(tasks), "--state", str(tmp_path / "state.json")]) != 0
    output = capsys.readouterr()
    assert str(tasks) in output.err
    assert "unavailable" in output.err
    assert "all clear" not in output.out.lower()


def test_cli_reports_store_read_and_notification_failure(tmp_path, monkeypatch, capsys):
    root = tmp_path / "projects"
    transcript(root, [tool(datetime.now(timezone.utc) - timedelta(minutes=25))], modified=datetime.now(timezone.utc))
    state = tmp_path / "state.json"
    state.write_text("invalid json")
    monkeypatch.setattr(detector, "_notify", lambda _: True)
    assert detector.main(["--notify", "--projects-root", str(root), "--state", str(state)]) != 0
    assert str(state) in capsys.readouterr().err
    state.unlink()
    monkeypatch.setattr(detector, "_notify", lambda _: False)
    assert detector.main(["--notify", "--projects-root", str(root), "--state", str(state)]) != 0
    output = capsys.readouterr()
    assert "notification" in output.err
    assert "unavailable" in output.err


def test_cli_reports_notification_exception_without_exception_text(tmp_path, monkeypatch, capsys):
    root = tmp_path / "projects"
    transcript(root, [tool(datetime.now(timezone.utc) - timedelta(minutes=25))], modified=datetime.now(timezone.utc))
    def failed_notification(_):
        raise ImportError("private detail")
    monkeypatch.setattr(detector, "_notify", failed_notification)
    assert detector.main(["--notify", "--projects-root", str(root), "--state", str(tmp_path / "state.json")]) != 0
    output = capsys.readouterr()
    assert "send notification" in output.err
    assert "private detail" not in output.err


def test_state_write_failure_preserves_previous_file(tmp_path, monkeypatch, capsys):
    root = tmp_path / "projects"
    transcript(root, [tool(datetime.now(timezone.utc) - timedelta(minutes=25))], modified=datetime.now(timezone.utc))
    state = tmp_path / "state.json"
    state.write_text("{}")
    monkeypatch.setattr(detector, "_notify", lambda _: True)
    def failed_replace(*_):
        raise OSError("private detail")
    monkeypatch.setattr(detector.os, "replace", failed_replace)
    assert detector.main(["--notify", "--projects-root", str(root), "--state", str(state)]) != 0
    output = capsys.readouterr()
    assert "write state" in output.err
    assert str(state) in output.err
    assert "private detail" not in output.err
    assert state.read_text() == "{}"
