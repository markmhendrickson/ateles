"""Behavioral checks for the session-scoped questions-tool guard."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


HOOK = Path(__file__).with_name("refuse_questions_tool.py")
RECORD_ID = "ent_" + "0123456789abcdef01234567"


def _run(project, event):
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        env=dict(os.environ, CLAUDE_PROJECT_DIR=str(project)),
    )


def _record(project, session_id, role):
    state = project / ".claude" / ".session_state"
    state.mkdir(parents=True, exist_ok=True)
    path = state / f"{session_id}-role.json"
    path.write_text(json.dumps({
        "session_id": session_id, "role": role, "record": RECORD_ID,
    }))
    return path


def _event(session_id="sample-session"):
    return {"session_id": session_id, "tool_name": "AskUserQuestion", "tool_input": {}}


def test_decisions_desk_is_allowed(tmp_path):
    _record(tmp_path, "sample-session", "Decisions desk")
    result = _run(tmp_path, _event())
    assert result.returncode == 0
    assert result.stdout == ""


def test_lead_is_refused_with_routing_instructions(tmp_path):
    _record(tmp_path, "sample-session", "Lead: send choices to the Decisions desk")
    result = _run(tmp_path, _event())
    assert result.returncode == 2
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "deny"
    reason = output["permissionDecisionReason"]
    assert "Neotoma decision_request" in reason
    assert "message to the Decisions desk" in reason
    assert "[decisions-unposed] sent to decisions" in reason


@pytest.mark.parametrize("kind", [
    "missing", "invalid", "missing_fields", "mismatched", "oversized", "unreadable",
])
def test_unreadable_or_unmatched_role_record_leaves_call_alone(tmp_path, kind):
    if kind == "invalid":
        _record(tmp_path, "sample-session", "Lead").write_text("{")
    elif kind == "missing_fields":
        _record(tmp_path, "sample-session", "Lead").write_text(json.dumps({
            "session_id": "sample-session", "record": RECORD_ID,
        }))
    elif kind == "mismatched":
        path = _record(tmp_path, "sample-session", "Lead")
        rec = json.loads(path.read_text())
        rec["session_id"] = "different-session"
        path.write_text(json.dumps(rec))
    elif kind == "oversized":
        from reinject_working_method import _MAX_RECORD_BYTES

        path = _record(tmp_path, "sample-session", "Lead")
        path.write_text(" " * (_MAX_RECORD_BYTES + 1))
    elif kind == "unreadable":
        _record(tmp_path, "sample-session", "Lead").unlink()
        state = tmp_path / ".claude" / ".session_state"
        (state / "sample-session-role.json").mkdir()
    result = _run(tmp_path, _event())
    assert result.returncode == 0
    assert result.stdout == ""


def test_unrelated_tool_is_allowed(tmp_path):
    _record(tmp_path, "sample-session", "Lead")
    result = _run(tmp_path, {**_event(), "tool_name": "Bash"})
    assert result.returncode == 0


def test_title_cannot_claim_desk_role(tmp_path):
    _record(tmp_path, "sample-session", "Lead")
    result = _run(tmp_path, {**_event(), "title": "Decisions desk"})
    assert result.returncode == 2


@pytest.mark.parametrize("stdin_text", ["{", "", "[]", "null"])
def test_malformed_input_is_denied(tmp_path, stdin_text):
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=dict(os.environ, CLAUDE_PROJECT_DIR=str(tmp_path)),
    )
    assert result.returncode == 2
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert "Could not parse hook stdin" in output["permissionDecisionReason"]


def test_missing_tool_name_is_denied(tmp_path):
    result = _run(tmp_path, {"session_id": "sample-session"})
    assert result.returncode == 2
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert "no tool name" in output["permissionDecisionReason"]


@pytest.mark.parametrize("role", [
    "Decisions desk liaison", "Decisions desk: Lead",
    "You are the Decisions desk for Lead", "decisions desk",
    "DECISIONS DESK", "Deciſions desk", " Decisions desk ",
])
def test_desk_prefix_does_not_authorize_another_role(tmp_path, role):
    _record(tmp_path, "sample-session", role)
    result = _run(tmp_path, _event())
    assert result.returncode == 2
