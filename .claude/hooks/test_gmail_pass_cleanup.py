"""The hook that closes a Gmail approval when its command has ended. Nothing outside a temporary home is read or changed."""
import json
import os
import re
import shlex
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
        self.hook = HOOK
        self.env = {"HOME": str(path), "PATH": os.defpath, "CLAUDE_CODE_SESSION_ID": "session-a"}

    def open(self, session="session-a", number="use-1"):
        open_approval(session, number, [ANY_ACTION], folder=self.state)

    def records(self):
        return sorted(json.loads(path.read_text())["tool_use_id"] for path in self.state.glob("approval-*"))

    def run(self, event="", args=(), **settings):
        env = {key: value for key, value in {**self.env, **settings}.items() if value is not None}
        return subprocess.run([sys.executable, str(self.hook), *args], env=env, capture_output=True, text=True,
                              input=event if isinstance(event, str) else json.dumps(event))

    def warning(self, event):
        """What the reader is shown when this event comes. The command that ended is not disturbed."""
        result = self.run(event)
        assert result.returncode == 0 and "gmail_pass_cleanup" not in result.stderr  # a broken event is also noted there by what reads it
        if not result.stdout:
            return ""
        answer = json.loads(result.stdout)
        assert list(answer) == ["systemMessage"]
        return answer["systemMessage"]

    def checkout(self, folder, *more):
        """The hook runs from a copy, whose path a command has to quote."""
        root = folder / "a checkout"
        for path in (".claude/hooks/gmail_pass_cleanup.py", "lib/gmail_approval.py", *more):
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / path, root / path)
        self.hook = root / ".claude/hooks/gmail_pass_cleanup.py"
        return root

    def shell(self, command):
        """A command from a message, as a shell of this session runs it. Only python3 is replaced, by the one of these tests."""
        command = command.replace("python3", shlex.quote(sys.executable), 1)
        return subprocess.run([BASH, "-c", command], env=self.env, capture_output=True, text=True)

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


@pytest.mark.parametrize("event", ["", "[]", "{", {"session_id": "session-a"}, {"tool_name": "Bash"}, {"tool_name": "Bash", "session_id": "session-a"},
                                   {"tool_name": "Bash", "tool_use_id": "use-1"}, {"tool_name": "Bash", "session_id": "session-a", "tool_use_id": None},
                                   {"tool_name": "Bash", "session_id": "session-a", "tool_use_id": ""}, {"tool_name": "Bash", "session_id": "session-a", "tool_use_id": 1},
                                   {"tool_name": "Bash", "session_id": ["session-a"], "tool_use_id": "use-1"}])
def test_an_end_that_names_no_command_closes_nothing_and_says_so(home, event):
    assert home.warning(event) == "" and not home.state.exists(), "nothing is open, so nothing is said"
    home.open()
    said = home.warning(event)
    assert "its event does not say which one, so no approval was closed" in said and "ten minutes after it was opened" in said
    assert "put right" not in said and home.records() == ["use-1"]
    assert home.shell(_advised(said)).returncode == 0 and not home.records()
    assert home.warning(event) == ""


def test_an_old_record_gives_no_warning(home):
    home.open()
    old = next(home.state.glob("approval-*"))
    os.utime(old, (0, 0))
    assert home.warning({"tool_name": "Bash"}) == ""


def test_the_end_of_another_tool_gives_no_warning(home):
    home.open()
    assert home.warning({"tool_name": "Read"}) == "" and home.records() == ["use-1"]


@pytest.mark.parametrize("name", [{}, {"tool_name": None}])
def test_matching_ids_without_tool_name_close_only_their_approval(home, name):
    """The id of the command says which one ended. These settings send only the end of Bash commands here."""
    home.open(number="first")
    home.open(session="session-b", number="other")
    assert home.warning({"session_id": "session-a", "tool_use_id": "first", **name}) == ""
    assert home.records() == ["other"]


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


def _advised(text):
    """The one command that a message gives."""
    (command,) = re.findall(r"`(python3 .+? --close)`", text)
    return command


@pytest.mark.parametrize("args, settings", [(["--close"], {"CLAUDE_CODE_SESSION_ID": None}), (["--help"], {}), (["--close", "x"], {})])
def test_closing_by_hand_says_if_it_closed_nothing_and_its_advice_works(home, args, settings):
    home.open()
    result = home.run(args=args, **settings)
    assert result.returncode == 1 and not result.stdout and result.stderr.startswith("Nothing was closed.") and home.records()
    assert home.shell(_advised(result.stderr)).returncode == 0 and not home.records()


def _lock_is_a_folder(home, _root):
    lock = home.state / "lock"
    lock.unlink()
    lock.mkdir()
    return lock.rmdir, str(lock)


def _lock_is_closed_to_us(home, _root):
    lock = home.state / "lock"
    lock.chmod(0)
    return lambda: lock.chmod(0o600), str(lock)


def _folder_is_read_only(home, _root):
    home.state.chmod(0o500)
    return lambda: home.state.chmod(0o700), str(home.state)


def _module_is_gone(_home, root):
    module = root / "lib/gmail_approval.py"
    away = module.rename(root / "away")
    return lambda: away.rename(module), "gmail_approval"


@pytest.mark.parametrize("obstruct", [_lock_is_a_folder, _lock_is_closed_to_us, _folder_is_read_only, _module_is_gone])
def test_each_message_is_true_while_the_cause_is_there_and_its_advice_works_once_it_is_gone(home, tmp_path, obstruct):
    if os.geteuid() == 0 and obstruct in (_lock_is_closed_to_us, _folder_is_read_only):
        pytest.skip("root may write everywhere")
    root = home.checkout(tmp_path, ".claude/hooks/_session_integrity.py")
    home.open()
    clear, named = obstruct(home, root)
    try:
        said = home.warning({"session_id": "session-a", "tool_name": "Bash", "tool_use_id": "use-1"})
        assert home.records() == ["use-1"]
        assert "not closed: " in said and named in said and "ten minutes after it was opened" in said and "first put right what this error says, then run" in said
        command = _advised(said)
        early = home.shell(command)  # the reader runs it without putting anything right
        assert early.returncode == 1 and not early.stdout and home.records() == ["use-1"]
        assert early.stderr.startswith("Not closed: ") and named in early.stderr and "ten minutes after it was opened" in early.stderr
        assert "put right what this error says, then run this command again" in early.stderr
    finally:
        clear()
    done = home.shell(command)
    assert (done.returncode, done.stdout) == (0, "This session has no open Gmail approval now.\n") and not home.records()


def test_closing_by_hand_works_where_the_hook_itself_cannot_read_its_event(home, tmp_path):
    home.checkout(tmp_path)  # without the module that reads the event
    home.open()
    said = home.warning({"session_id": "session-a", "tool_name": "Bash", "tool_use_id": "use-1"})
    assert "_session_integrity" in said and home.records()
    assert home.shell(_advised(said)).returncode == 0 and not home.records()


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
