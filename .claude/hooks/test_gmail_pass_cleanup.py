"""The hook that closes a Gmail approval when its command has ended. Nothing outside a temporary home is read or changed."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "execution/scripts"), str(ROOT / "lib")]
import install_codex_hooks  # noqa: E402
from gmail_approval import ANY_ACTION, open_approval, use_approval  # noqa: E402

HOOK = ROOT / ".claude/hooks/gmail_pass_cleanup.py"
BASH = shutil.which("bash")


class Home:
    def __init__(self, path):
        self.state = path / ".local/state/ateles/gmail-gate"
        self.env = {"HOME": str(path), "PATH": os.defpath, "CLAUDE_CODE_SESSION_ID": "session-a"}

    def open(self, session="session-a", number="use-1"):
        open_approval(session, number, [ANY_ACTION], folder=self.state)

    def records(self):
        return sorted(json.loads(path.read_text())["tool_use_id"] for path in self.state.glob("approval-*"))

    def run(self, event="", args=(), **settings):
        env = {key: value for key, value in {**self.env, **settings}.items() if value is not None}
        return subprocess.run([sys.executable, str(HOOK), *args], env=env, capture_output=True, text=True,
                              input=event if isinstance(event, str) else json.dumps(event))

    def end(self, number="use-1", session="session-a", event="PostToolUse", tool="Bash"):
        result = self.run({"hook_event_name": event, "session_id": session, "tool_name": tool, "tool_use_id": number})
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path)


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
@pytest.mark.parametrize("used", [True, False])
def test_an_approval_ends_with_its_command(home, event, used):
    home.open()
    assert not used or use_approval("send", "session-a", "1", folder=home.state)
    home.end(event=event)
    assert not home.records() and not use_approval("send", "session-a", "1", folder=home.state)


def test_only_its_own_command_closes_an_approval(home):
    home.open(number="first")
    home.open(session="session-b", number="other")
    home.end("second")
    home.end("first", tool="Read")
    home.end("first", session="session-b")
    assert home.records() == ["first", "other"]
    home.end("first")
    assert home.records() == ["other"]


@pytest.mark.parametrize("event", ["", "[]", "{", {"tool_name": "Bash"}, {"tool_name": "Bash", "session_id": "session-a"},
                                   {"tool_name": "Bash", "session_id": "session-a", "tool_use_id": None}])
def test_an_end_without_ids_closes_nothing_and_disturbs_nothing(home, event):
    home.open()
    assert home.run(event).returncode == 0 and home.records() == ["use-1"]


def test_an_end_without_an_approval_leaves_no_trace(home):
    home.end()
    assert not home.state.exists()


@pytest.mark.parametrize("session, settings", [
    ("session-a", {}), ("thread", {"CLAUDE_CODE_SESSION_ID": None, "CODEX_THREAD_ID": "thread"})])
@pytest.mark.parametrize("damaged", [True, False])
def test_closing_by_hand_ends_the_approval_in_any_state(home, session, settings, damaged):
    home.open(session=session)
    if damaged:
        next(home.state.glob("approval-*")).write_text("{")
        home.end(session=session)  # a damaged record names no command, so the end of one does not close it
        assert list(home.state.glob("approval-*"))
    result = home.run(args=["--close"], **settings)
    assert (result.returncode, result.stdout) == (0, "This session has no open Gmail approval now.\n")
    assert not list(home.state.glob("approval-*"))


@pytest.mark.parametrize("args, settings", [(["--close"], {"CLAUDE_CODE_SESSION_ID": None}), (["--help"], {}), (["--close", "x"], {})])
def test_closing_by_hand_says_if_it_closed_nothing(home, args, settings):
    home.open()
    result = home.run(args=args, **settings)
    assert result.returncode == 1 and not result.stdout and "gmail_pass_cleanup.py --close" in result.stderr and home.records()


def test_a_failed_closing_says_when_the_approval_ends_and_how_to_end_it(home):
    home.open()
    lock = next(path for path in home.state.iterdir() if not path.name.startswith("approval-"))
    lock.unlink()
    lock.mkdir()  # the lock cannot be taken
    result = home.run({"session_id": "session-a", "tool_name": "Bash", "tool_use_id": "use-1"})
    assert result.returncode == 0 and not result.stdout and home.records() == ["use-1"]
    assert "the approval was not closed" in result.stderr and "ten minutes after it was opened" in result.stderr
    lock.rmdir()
    command = re.search(r"`(python3 .+ --close)`", result.stderr)[1].replace("python3", f'"{sys.executable}"', 1)
    assert subprocess.run([BASH, "-c", command], env=home.env, capture_output=True).returncode == 0 and not home.records()


def _wired(path, event):
    groups = json.loads((ROOT / path).read_text())["hooks"].get(event, [])
    return [hook["command"] for group in groups if re.fullmatch(group.get("matcher", ".*"), "Bash") for hook in group["hooks"]
            if HOOK.name in hook["command"]]


@pytest.mark.parametrize("path, event", [
    (".claude/settings.json", "PostToolUse"), (".claude/settings.json", "PostToolUseFailure"), (".codex/hooks.json", "PostToolUse")])
def test_the_command_in_the_settings_closes_an_approval(home, path, event):
    """Codex reports a command that failed as PostToolUse too."""
    home.open()
    (command,) = _wired(path, event)
    env = {**home.env, "CLAUDE_PROJECT_DIR": str(ROOT), "PATH": os.environ["PATH"]}
    result = subprocess.run([BASH, "-c", command], env=env, cwd=ROOT, capture_output=True, text=True,
                            input=json.dumps({"session_id": "session-a", "tool_use_id": "use-1", "tool_name": "Bash"}))
    assert result.returncode == 0 and not home.records(), result


def test_the_codex_installer_knows_the_closing_hook():
    installed = install_codex_hooks.desired_document({}, ROOT)["hooks"]["PostToolUse"]
    assert str(HOOK) in installed[0]["hooks"][0]["command"]
    assert install_codex_hooks.desired_document({"hooks": {"PostToolUse": installed}}, ROOT)["hooks"]["PostToolUse"] == installed
