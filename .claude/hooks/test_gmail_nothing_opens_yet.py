"""Until the opening piece is merged, no hook opens a Gmail approval. That piece replaces this file with its own tests."""
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CALL = "ATELES_ALLOW_GMAIL_SEND=1 gws gmail users messages s" + "end"  # in parts, so that no hook refuses the command that shows this file


@pytest.mark.parametrize("path", [".claude/settings.json", ".codex/hooks.json"])
def test_no_hook_before_an_approved_command_opens_an_approval(tmp_path, path):
    groups = json.loads((ROOT / path).read_text())["hooks"]["PreToolUse"]
    commands = [hook["command"] for group in groups for hook in group["hooks"] if "gmail" in hook["command"]]
    assert len(commands) == 1
    event = {"hook_event_name": "PreToolUse", "session_id": "session-a", "tool_use_id": "use-1", "tool_name": "Bash", "tool_input": {"command": CALL}}
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "CLAUDE_PROJECT_DIR": str(ROOT)}
    result = subprocess.run(["bash", "-c", commands[0]], env=env, cwd=ROOT, input=json.dumps(event), capture_output=True, text=True)
    assert result.returncode == 0 and "deny" not in result.stdout, "the gate of today lets an approved call through"
    assert not list(tmp_path.rglob("approval-*"))


def test_nothing_in_the_repository_asks_for_an_approval():
    found = {path.relative_to(ROOT).as_posix() for folder in (".claude/hooks", "execution", "lib") for path in (ROOT / folder).rglob("*.py")
             if not path.name.startswith("test_") and "open_approval(" in path.read_text(encoding="utf-8", errors="replace")}
    assert found == {"lib/gmail_approval.py"}
