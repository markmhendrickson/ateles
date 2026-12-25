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
    _record(tmp_path, "sample-session", "Decisions desk: collect operator choices")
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


@pytest.mark.parametrize("kind", ["missing", "invalid", "mismatched"])
def test_unreadable_or_unmatched_role_record_fails_open(tmp_path, kind):
    if kind == "invalid":
        _record(tmp_path, "sample-session", "Lead").write_text("{")
    elif kind == "mismatched":
        path = _record(tmp_path, "sample-session", "Lead")
        rec = json.loads(path.read_text())
        rec["session_id"] = "different-session"
        path.write_text(json.dumps(rec))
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


def test_malformed_input_fails_open(tmp_path):
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input="{",
        capture_output=True,
        text=True,
        env=dict(os.environ, CLAUDE_PROJECT_DIR=str(tmp_path)),
    )
    assert result.returncode == 0
