"""Behavioral checks for the session-scoped questions-tool guard."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


HOOK = Path(__file__).with_name("refuse_questions_tool.py")
GATE = Path(__file__).with_name("decision_shape_gate.py")
RECORD_ID = "ent_" + "0123456789abcdef01234567"


def _run(project, event, *, input_text=None, hook=HOOK):
    return subprocess.run(
        [sys.executable, str(hook)],
        input=json.dumps(event) if input_text is None else input_text,
        capture_output=True,
        text=True,
        env=dict(os.environ, CLAUDE_PROJECT_DIR=str(project)),
    )


def _record(project, session_id="sample-session", role="Lead"):
    state = project / ".claude" / ".session_state"
    state.mkdir(parents=True, exist_ok=True)
    path = state / f"{session_id}-role.json"
    path.write_text(json.dumps({
        "session_id": session_id, "role": role, "record": RECORD_ID,
    }))
    return path


def _event():
    return {"session_id": "sample-session", "tool_name": "AskUserQuestion", "tool_input": {}}


def _reason(result):
    assert result.returncode == 2
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "deny"
    return output["permissionDecisionReason"]


def test_missing_record_allows_question(tmp_path):
    result = _run(tmp_path, _event())
    assert result.returncode == 0
    assert result.stdout == ""


def test_decisions_desk_allows_question(tmp_path):
    _record(tmp_path, role="Decisions desk")
    result = _run(tmp_path, _event())
    assert result.returncode == 0
    assert result.stdout == ""


@pytest.mark.parametrize("role", ["Lead", "Decisions desk liaison", "decisions desk", " Decisions desk "])
def test_other_role_refused_with_routing(tmp_path, role):
    _record(tmp_path, role=role)
    reason = _reason(_run(tmp_path, _event()))
    assert "Neotoma decision_request" in reason
    assert "message to the Decisions desk" in reason
    assert "[decisions-unposed] sent to decisions" in reason


@pytest.mark.parametrize("damage", [
    "malformed", "non_object", "oversized", "missing_role", "missing_record_id",
    "missing_session_id", "mismatched", "directory", "unreadable",
])
def test_damaged_record_refused_with_path(tmp_path, damage):
    path = _record(tmp_path)
    if damage == "malformed":
        path.write_text("{")
    elif damage == "non_object":
        path.write_text("[]")
    elif damage == "oversized":
        path.write_text(" " * 4097)
    elif damage in {"missing_role", "missing_record_id", "missing_session_id"}:
        field = {"missing_role": "role", "missing_record_id": "record", "missing_session_id": "session_id"}[damage]
        data = json.loads(path.read_text())
        del data[field]
        path.write_text(json.dumps(data))
    elif damage == "mismatched":
        data = json.loads(path.read_text())
        data["session_id"] = "another-session"
        path.write_text(json.dumps(data))
    elif damage == "directory":
        path.unlink()
        path.mkdir()
    else:
        path.unlink()
        path.symlink_to(tmp_path / "absent")
    reason = _reason(_run(tmp_path, _event()))
    assert "damaged" in reason
    assert str(path) in reason
    assert "repair" in reason
    assert "Decisions desk" in reason


@pytest.mark.parametrize("stdin_text", ["", "{", "[]", "null"])
def test_unreadable_input_refused(tmp_path, stdin_text):
    reason = _reason(_run(tmp_path, {}, input_text=stdin_text))
    assert "hook stdin" in reason


def test_missing_tool_name_refused(tmp_path):
    assert "tool name" in _reason(_run(tmp_path, {"session_id": "sample-session"}))


@pytest.mark.parametrize("session_id", [None, "", 7, ["a"]])
def test_missing_session_id_refused(tmp_path, session_id):
    event = {"tool_name": "AskUserQuestion"}
    if session_id is not None:
        event["session_id"] = session_id
    assert "session id" in _reason(_run(tmp_path, event))


@pytest.mark.skipif(os.geteuid() == 0, reason="root may search any folder")
@pytest.mark.parametrize("mode", [0o000, 0o600])
def test_unsearchable_state_folder_refused(tmp_path, mode):
    path = _record(tmp_path)
    path.parent.chmod(mode)
    try:
        reason = _reason(_run(tmp_path, _event()))
    finally:
        path.parent.chmod(0o700)
    assert "damaged" in reason
    assert str(path) in reason


def test_unrelated_tool_untouched(tmp_path):
    _record(tmp_path)
    result = _run(tmp_path, {**_event(), "tool_name": "Bash"})
    assert result.returncode == 0


def test_internal_error_refused(tmp_path, monkeypatch, capsys):
    sys.path.insert(0, str(HOOK.parent))
    import refuse_questions_tool as hook

    def broken(_):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr("reinject_working_method.assigned_role_record", broken)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(_event())))
    try:
        hook.run()
    except SystemExit as exc:
        assert exc.code == 2
    else:
        pytest.fail("hook did not exit")
    assert "internal error" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("assigned", [True, False])
def test_existing_gate_accepts_routed_or_unassigned_turn(tmp_path, assigned):
    if assigned:
        _record(tmp_path)
        assert "[decisions-unposed]" in _reason(_run(tmp_path, _event()))
        closing = "[decisions-unposed] sent to decisions\nDecisions for you: (a) wait; (b) proceed. I recommend (a)."
        content = [{"type": "text", "text": closing}]
    else:
        assert _run(tmp_path, _event()).returncode == 0
        content = [
            {"type": "tool_use", "id": "question-1", "name": "AskUserQuestion", "input": {}},
            {"type": "text", "text": "Decisions for you: (a) wait; (b) proceed. I recommend (a)."},
        ]
    transcript = tmp_path / "transcript.jsonl"
    rows = [
        {"type": "user", "message": {"role": "user", "content": "Please decide."}},
        {"type": "assistant", "message": {"role": "assistant", "content": content}},
    ]
    transcript.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    result = _run(tmp_path, {"session_id": "sample-session", "transcript_path": str(transcript)}, hook=GATE)
    assert result.returncode == 0
