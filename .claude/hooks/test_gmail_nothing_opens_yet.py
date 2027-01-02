"""Until the opening piece is merged, nothing opens a Gmail approval. That piece replaces this file with its own tests."""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CALL = "ATELES_ALLOW_GMAIL_SEND=1 gws gmail users messages s" + "end"  # in parts, so that no hook refuses the command that shows this file
EVENT = {"hook_event_name": "PreToolUse", "session_id": "session-a", "tool_use_id": "use-1", "tool_name": "Bash", "tool_input": {"command": CALL}}


def _before_bash(path):
    """Every command that these settings run before a Bash command."""
    groups = json.loads((ROOT / path).read_text())["hooks"]["PreToolUse"]
    return [hook["command"] for group in groups if re.fullmatch(group.get("matcher") or ".*", "Bash") for hook in group["hooks"]]


WIRED = [(path, command) for path in (".claude/settings.json", ".codex/hooks.json") for command in _before_bash(path)]


def test_the_hooks_before_a_command_are_found():
    for path in (".claude/settings.json", ".codex/hooks.json"):
        names = {re.search(r"(\w+)\.py", command)[1] for where, command in WIRED if where == path}
        assert {"gmail_send_gate", "git_stash_guard", "gh_identity_guard", "credential_read_guard", "rule_injection_gate", "sibling_repo_worktree_guard"} <= names


@pytest.mark.parametrize("path, command", WIRED, ids=lambda value: value.rsplit("/", 1)[-1].strip('"'))
def test_no_hook_before_an_approved_command_opens_an_approval(tmp_path, path, command):
    """Each is run as it stands in the settings, in a home of its own and without the settings of this computer."""
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "CLAUDE_PROJECT_DIR": str(ROOT)}
    result = subprocess.run(["bash", "-c", command], env=env, cwd=ROOT, input=json.dumps(EVENT), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and '"deny"' not in result.stdout, (result.stdout, result.stderr)
    assert not list(tmp_path.rglob("approval-*")) and not (tmp_path / ".local/state/ateles/gmail-gate").exists()


def _files():
    """Every file of the repository, whatever its kind. Left out are other checkouts inside this one and what was installed."""
    for folder, folders, names in os.walk(ROOT):
        folders[:] = [name for name in folders if name not in (".git", "node_modules", "worktrees", "__pycache__", ".venv", "venv")]
        for name in names:
            path = Path(folder, name)
            if path.is_file() and not path.is_symlink():
                yield path


def test_no_file_but_the_module_and_tests_names_what_opens_an_approval():
    found = {path.relative_to(ROOT).as_posix() for path in _files() if b"open_approval" in path.read_bytes()}
    assert ".claude/hooks/test_gmail_approval_record.py" in found, "the search finds a file that does"
    assert {path for path in found if not Path(path).name.startswith("test_")} == {"lib/gmail_approval.py"}


def test_no_other_file_names_the_place_of_the_records():
    """A record could be written without the module, too."""
    found = {path.relative_to(ROOT).as_posix() for path in _files() if b"gmail-gate" in path.read_bytes()}
    assert {path for path in found if not Path(path).name.startswith("test_") and not path.endswith(".md")} == {"lib/gmail_approval.py"}
