"""Tests of the launcher in front of gws. The real gws can neither be found nor started from here."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "lib"))
import gmail_approval  # noqa: E402

SEND = ["gmail", "users", "messages", "send"]
MODULES = ("lib/gmail_call_check.py", "lib/gmail_calls.py", "lib/gmail_approval.py")
FAKE = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_RECORD"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["--version"]:
    sys.exit(print("gws 1.2.3"))
print("fake-output")
if "--return-seven" in sys.argv:
    print(sys.stdin.read(), end="")
    sys.exit(7)
"""


class Setup:
    """A home and folders of their own. Nothing of the outer environment comes in, and PATH names only these folders.

    So nothing here can find the gws of this computer. An earlier version kept
    the outer PATH behind its own folder. A launcher that could not be started
    was then skipped by the search along PATH, and the next gws was the real one.
    """

    def __init__(self, tmp_path):
        self.real = tmp_path / "node_modules/@googleworkspace/cli/run-gws.js"  # the layout of npm
        self.bin = tmp_path / "its bin"  # a name that a command must quote
        self.decoy = tmp_path / "decoy"  # stands for the real gws: on the PATH of the test process, never on ours
        tools = tmp_path / "tools"
        for folder in (self.real.parent, self.bin, self.decoy, tools, tmp_path / "home"):
            folder.mkdir(parents=True)
        self.program(self.real, FAKE)
        (self.bin / "gws").symlink_to(self.real)
        self.program(tools / "python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        self.program(self.decoy / "gws", f"#!/bin/sh\n: node\ntouch '{self.decoy}/started'\n")
        self.outside = f"{self.decoy}{os.pathsep}{tools}"
        self.record = tmp_path / "record"
        self.env = {"HOME": str(tmp_path / "home"), "PATH": f"{self.bin}{os.pathsep}{tools}",
                    "FAKE_RECORD": str(self.record), "CLAUDE_CODE_SESSION_ID": "session-a"}

    @staticmethod
    def program(path, text):
        path.write_text(text)
        path.chmod(0o755)

    def names(self):
        return {path.name for path in self.bin.iterdir()}

    def put_in_place(self):
        """The launcher, its three modules and the original beside it."""
        (self.bin / "gws").rename(self.bin / "gws.ateles-original")
        for path in MODULES:
            shutil.copy(ROOT / path, self.bin)
        shutil.copy(ROOT / "execution/scripts/gws_gate.py", self.bin / "gws")
        (self.bin / "gws").chmod(0o755)

    def call(self, args=SEND, input_text="", **settings):
        """Call gws; a setting of None is taken out."""
        merged = {key: value for key, value in {**self.env, **settings}.items() if value is not None}
        return subprocess.run([str(self.bin / "gws"), *args], env=merged, input=input_text, capture_output=True, text=True)

    def approved(self, args=SEND, **settings):
        return self.call(args, **{"ATELES_ALLOW_GMAIL_SEND": "1", **settings})

    def started(self):
        """The calls that reached gws."""
        return [json.loads(line) for line in self.record.read_text().splitlines()] if self.record.exists() else []


def isolated(setup, monkeypatch):
    """The body of a fixture: this process sees only the folders of the setup too, and the decoy stays untouched."""
    for name in ("HOME", "FAKE_RECORD"):
        monkeypatch.setenv(name, setup.env[name])
    monkeypatch.setenv("PATH", setup.outside)
    before = (setup.decoy / "gws").read_bytes()
    yield setup
    assert [path.name for path in setup.decoy.iterdir()] == ["gws"], "a test reached the gws outside its own folder"
    assert (setup.decoy / "gws").read_bytes() == before


@pytest.fixture
def gate(tmp_path, monkeypatch):
    setup = Setup(tmp_path)
    setup.put_in_place()
    yield from isolated(setup, monkeypatch)


def refused(result, *words):
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.count("\n") == 1, "one line, no traceback"
    for word in (*words, "This call was not run. Calls before it in the same command or script may have been."):
        assert word in result.stderr



def reinstall(gate):
    return f"In the main folder of an ateles checkout, run again: python3 execution/scripts/install_gws_gate.py --dir '{gate.bin.resolve()}'"

def test_no_other_gws_can_be_found_from_here(gate, tmp_path):
    folders = gate.env["PATH"].split(os.pathsep)
    assert all(tmp_path in Path(folder).parents for folder in (*folders, gate.env["HOME"]))
    assert shutil.which("gws", path=gate.env["PATH"]) == str(gate.bin / "gws")
    (gate.bin / "gws").unlink()
    assert shutil.which("gws", path=gate.env["PATH"]) is None


def test_a_call_leaves_nothing_beside_the_programs(gate):
    before = gate.names()
    refused(gate.approved())
    assert gate.call(["drive"]).returncode == 0
    assert gate.names() == before == {"gws", "gws.ateles-original", *(Path(path).name for path in MODULES)}


@pytest.mark.parametrize("service", [["drive", "files"], ["gmail", "users", "messages"]])
def test_other_calls_and_gmail_reads_reach_gws_as_they_are(gate, service):
    args = [*service, "list", "--query", "a b", "--return-seven"]
    result = gate.call(args, input_text="same input\n")
    assert (result.returncode, result.stdout, result.stderr) == (7, "fake-output\nsame input\n", "")
    assert gate.started() == [args]


@pytest.mark.parametrize("args", [
    ["gmail", "users", "messages", "list", "--page-all"], ["gmail", "+read", "--id", "1"], ["gmail", "+send", "--dry-run"],
    ["gmail", "users", "drafts", "create", "--body", "+send"], [*SEND, "--help"], [],
    ["--format", "gmail", "json", "users", "messages", "list"], ["--api-version", "v1", "gmail", "users", "messages", "list"],
    ["drive", *SEND], ["--api-version", "v3", "drive", *SEND], ["drive", "files", "list", "--query", *SEND]])
def test_reads_drafts_previews_and_other_services_need_no_approval(gate, args):
    assert gate.call(args).returncode == 0
    assert gate.started() == [args]


@pytest.mark.parametrize("args, name", [
    (SEND, "messages send"), (["gmail:v1", *SEND[1:]], "messages send"),
    (["gmail", "users", "drafts", "update"], "drafts update"), (["gmail", "users", "drafts", "delete", "--format", "json"], "drafts delete"),
    ([*SEND, "--body", "--dry-run"], "messages send"), (["gmail", "+reply", "--body", "x"], "gmail helper send"),
    # gws takes the word after an option as the service, except after --api-version
    (["--format", *SEND], "messages send"), (["--format", "gmail", "json", *SEND[1:]], "messages send"),
    (["--output", "gmail:v1", "f", "users", "drafts", "delete"], "drafts delete"), (["--format", "gmail", "json", "+send"], "gmail helper send"),
    (["--api-version", "v1", *SEND], "messages send")])
def test_guarded_call_without_approval_says_what_to_do(gate, args, name):
    refused(gate.call(args), f"({name})", "Show the operator", "ATELES_ALLOW_GMAIL_SEND=1 in front of it")
    assert gate.started() == []


@pytest.mark.parametrize("value", ["", "0", "true", "1 "])
def test_only_the_exact_value_counts_as_approved(gate, value):
    gmail_approval.open_approval("session-a", "command", ["messages send"])
    refused(gate.call(ATELES_ALLOW_GMAIL_SEND=value), "needs its own approval")
    assert gate.approved().returncode == 0


def test_one_approval_gives_one_call(gate):
    refused(gate.approved(), "No open approval covers")
    gmail_approval.open_approval("session-a", "command", ["messages send"])
    refused(gate.approved(CLAUDE_CODE_SESSION_ID="session-b"), "No open approval covers")
    refused(gate.approved(["gmail", "users", "drafts", "delete"]), "No open approval covers", "(drafts delete)")
    assert gate.approved().returncode == 0
    refused(gate.approved(), "No open approval covers", "one call of the kind", "ten minutes")
    assert gate.started() == [SEND]


def test_a_script_gets_one_call_and_the_message_does_not_deny_the_first(gate, tmp_path):
    script = tmp_path / "two_calls.py"
    script.write_text(f"import subprocess\nfor _ in range(2): subprocess.run(['gws', *{SEND}])\n")
    gmail_approval.open_approval("session-a", "command", [gmail_approval.ANY_ACTION])
    result = subprocess.run([sys.executable, str(script)], env={**gate.env, "ATELES_ALLOW_GMAIL_SEND": "1"}, check=True, capture_output=True, text=True)
    assert gate.started() == [SEND] and result.stdout == "fake-output\n"
    assert result.stderr.count("\n") == 1 and "This call was not run. Calls before it in the same command or script may have been." in result.stderr
    assert "Nothing" not in result.stderr


def test_session_of_the_other_harness(gate):
    gmail_approval.open_approval("session-c", "command", ["messages send"])
    refused(gate.approved(CODEX_THREAD_ID="session-c"), "No open approval covers")
    assert gate.approved(CODEX_THREAD_ID="session-c", CLAUDE_CODE_SESSION_ID="").returncode == 0


def test_call_outside_a_session_is_refused(gate):
    refused(gate.approved(CLAUDE_CODE_SESSION_ID=None), "has no session", "Claude or Codex session")


def test_damaged_record_is_refused(gate):
    gmail_approval.open_approval("session-a", "command", ["messages send"]).write_text("{")
    refused(gate.approved(), "damaged", "Wait ten minutes")
    assert gate.call(["drive", "files", "list"]).returncode == 0


def test_approval_folder_that_cannot_be_used_is_refused(gate):
    gmail_approval.open_approval("session-a", "command", ["messages send"])
    lock = gmail_approval.state_dir() / "lock"
    lock.unlink()
    lock.mkdir()
    refused(gate.approved(), "cannot be used", "gmail-gate")
    assert gate.call(["drive", "files", "list"]).returncode == 0


@pytest.mark.parametrize("name", [Path(path).name for path in MODULES])
@pytest.mark.parametrize("text", [None, "(", "raise OSError('x')\n", "use = 1\n"], ids=["missing", "syntax", "error", "empty"])
def test_without_a_working_check_every_gmail_call_stops_and_nothing_else(gate, name, text):
    module = gate.bin / name
    module.unlink() if text is None else module.write_text(text)
    # The last one is a Gmail call to gws: it takes the word after --format as the service.
    for args in (SEND, ["gmail:v1", "users", "messages", "list"], ["--dry-run", *SEND], ["--", *SEND], ["--api-version", "v1", *SEND],
                 ["--api-version=v1", *SEND], ["--api-version", "drive", *SEND], ["--format", "gmail", "drive", "files", "list"]):
        refused(gate.approved(args), "stops every Gmail call", reinstall(gate))
    others = [["drive", "files", "list"], ["drive", "files", "list", "--query", "gmail"], ["calendar", "gmail:v1", "gmail"],
              ["--api-version", "gmail", "drive", "files", "list"], ["--api-version", "gmail:v1", "drive", "files", "list"],
              ["--api-version=gmail", "drive", "files", "list"], ["--page-all", "drive", "files", "list", "gmail"],
              ["schema", "gmail.users.messages.send"], ["--api-version"], ["--version"], []]
    for args in others:
        assert gate.call(args).returncode == 0
    assert gate.started() == others


def test_missing_gws_is_reported_and_keeps_the_approval(gate):
    gmail_approval.open_approval("session-a", "command", ["messages send"])
    original = gate.bin / "gws.ateles-original"
    original.rename(gate.bin / "aside")
    for result in (gate.approved(), gate.call(), gate.approved(CLAUDE_CODE_SESSION_ID=None), gate.call(["drive"])):
        assert result.returncode == 127 and result.stderr.count("\n") == 1
        assert f"Move {gate.bin / 'gws'} away and install gws again with `npm install -g @googleworkspace/cli`" in result.stderr and reinstall(gate) in result.stderr
    (gate.bin / "aside").rename(original)
    assert gate.approved().returncode == 0


def test_gws_that_cannot_be_started_is_reported_without_a_traceback(gate):
    gate.program(gate.real, "#!/nowhere/node\n")
    result = gate.call(["drive"])
    assert result.returncode == 127 and result.stderr.count("\n") == 1
    assert "cannot be started" in result.stderr and "install gws again with `npm install" in result.stderr


def test_approved_call_that_cannot_be_started_says_that_its_approval_is_gone(gate):
    gmail_approval.open_approval("session-a", "command", ["messages send"])
    gate.program(gate.real, "#!/nowhere/node\n")
    result = gate.approved()
    assert result.returncode == 127 and result.stderr.count("\n") == 1
    for words in ("cannot be started", reinstall(gate), "is used up: after the repair, ask the operator for a new one"):
        assert words in result.stderr
    assert "used up" not in gate.call(["drive"]).stderr
    gate.program(gate.real, FAKE)
    refused(gate.approved(), "No open approval covers")
    gmail_approval.close_approval("session-a", None)
    gmail_approval.open_approval("session-a", "command", ["messages send"])
    assert gate.approved().returncode == 0
    assert gate.started() == [SEND]
