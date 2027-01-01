"""The approval of a Gmail call from end to end: hook, command, launcher, closing hook. gws is a stand-in; see test_gws_gate.py.

The calls are assembled from fragments, so that the hook under test does not refuse the command that shows this file.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "execution/scripts"), str(ROOT / "lib")]
import gmail_send_gate  # noqa: E402
import install_codex_hooks  # noqa: E402
import test_gws_gate as launcher_tests  # noqa: E402

BASH, ENV = shutil.which("bash"), shutil.which("env")
VAR = "ATELES_ALLOW_GMAIL_SEND"
YES = f"{VAR}=1"
G = "gws gmail"
SEND = f"{G} users messages s" + "end"
DELETE = f"{G} users drafts del" + "ete"
SCRIPT = "import subprocess,sys; sys.exit(max(subprocess.call(['gws','gmail','users','messages','s'+'end',str(n)]) for n in range(int(sys.argv[1]))))"
SCRIPT = f'python3 -c "{SCRIPT}"'


class Session:
    """A session in which every Bash command goes through the hooks, as in the harness."""

    def __init__(self, setup, hooks=ROOT / ".claude/hooks"):
        self.setup, self.hooks, self.count = setup, hooks, 0
        setup.put_in_place()
        (setup.bin / "env").symlink_to(ENV)

    def hook(self, name, event="", args=(), **settings):
        env = {key: value for key, value in {**self.setup.env, **settings}.items() if value is not None}
        return subprocess.run([sys.executable, str(self.hooks / name), *args], env=env, input=json.dumps(event) if event else "",
                              capture_output=True, text=True)

    def before(self, command, session="session-a", tool="Bash", background=None, number=None, **settings):
        """The hook before the command. Returns (refusal, note)."""
        self.count += 1
        tool_input = {"command": command, **({} if background is None else {"run_in_background": background})}
        event = {"hook_event_name": "PreToolUse", "session_id": session, "tool_name": tool, "tool_input": tool_input,
                 "tool_use_id": number or f"use-{self.count}"}
        result = self.hook("gmail_send_gate.py", event, **settings)
        said = json.loads(result.stdout)["hookSpecificOutput"] if result.stdout else {}
        assert said.get("hookEventName", "PreToolUse") == "PreToolUse" and "allow" not in said.values()
        refusal = said.get("permissionDecisionReason")
        assert (result.returncode, said.get("permissionDecision")) == ((2, "deny") if refusal else (0, None)), result
        return refusal, said.get("additionalContext")

    def after(self, number=None, session="session-a", event="PostToolUse", tool="Bash"):
        result = self.hook("gmail_pass_cleanup.py", {"hook_event_name": event, "session_id": session, "tool_name": tool,
                                                     "tool_use_id": number or f"use-{self.count}"})
        assert result.returncode == 0 and not result.stdout and not result.stderr, result

    def run(self, command, **settings):
        """One command as the harness runs it: (refusal by the hook, result of the command)."""
        refusal, _ = self.before(command, **settings)
        if refusal:
            return refusal, None
        result = subprocess.run([BASH, "-c", command], env=self.setup.env, capture_output=True, text=True)
        self.after(event="PostToolUseFailure" if result.returncode else "PostToolUse")
        return None, result

    def records(self):
        return [json.loads(path.read_text()) for path in self.state().glob("approval-*")]

    def state(self):
        return Path(self.setup.env["HOME"]) / ".local/state/ateles/gmail-gate"


@pytest.fixture
def session(tmp_path, monkeypatch):
    for setup in launcher_tests.isolated(launcher_tests.Setup(tmp_path), monkeypatch):
        yield Session(setup)


def test_one_approval_gives_one_call_and_ends_with_its_command(session):
    for done in (1, 2, 3):  # each has its own approval, right after the one before
        refusal, result = session.run(f"{YES} {SEND} --params x")
        assert not refusal and result.returncode == 0 and result.stdout == "fake-output\n"
        assert len(session.setup.started()) == done and not session.records()
    assert session.setup.approved().returncode == 2, "nothing is left over"


@pytest.mark.parametrize("calls, sent", [(1, 1), (3, 1)])
def test_a_script_gets_one_call_too(session, calls, sent):
    refusal, result = session.run(f"{YES} {SCRIPT} {calls}")
    assert not refusal and result.returncode == (2 if calls > sent else 0)
    assert len(session.setup.started()) == sent and not session.records()
    assert ("No open approval covers this Gmail call" in result.stderr) == (calls > sent)


def test_without_an_approval_nothing_is_sent(session):
    refusal, _ = session.run(SEND)
    assert "per-message yes" in refusal
    refusal, result = session.run(f"{SCRIPT} 1")  # the hook cannot see it; the launcher does
    assert not refusal and result.returncode == 2 and "needs its own approval" in result.stderr
    assert not session.setup.started() and not session.state().exists()


def test_an_approval_ends_also_if_its_command_fails(session):
    refusal, result = session.run(f"{YES} {SEND} --return-seven")
    assert not refusal and result.returncode == 7 and not session.records()
    assert session.run(f"{YES} {SEND}")[1].returncode == 0


@pytest.mark.parametrize("command, actions", [
    (f"{YES} {SEND}", ["messages send"]),
    (f"{YES} {DELETE} --params '{{\"id\": \"1\"}}'", ["drafts delete"]),
    (f"{YES} {G} +reply-all --body x", ["gmail helper send"]),
    (f"{YES} {G} 2>&1 users drafts update", ["drafts update"]),
    (f"{YES} python3 -c '{DELETE}'", ["drafts delete"]),
    (f"{YES} {G} \\\n users drafts update", ["drafts update"]),
    (f"{YES} {SEND} |& cat", ["messages send"]),
    (f"{YES} python3 send.py", ["any action"]),
    (f"{YES} python3 send.py 2>&1 | cat; echo '{DELETE}'", ["any action"]),
    (f"{YES} python3 - <<'END'\npass\nEND", ["any action"]),
    (f"echo '{DELETE}'; {YES} python3 send.py", ["any action"]),
])
def test_an_approval_covers_the_kind_of_call_that_its_command_shows(session, command, actions):
    assert session.before(command) == (None, None)
    assert [record["actions"] for record in session.records()] == [actions]
    assert session.records()[0]["tool_use_id"] == "use-1"


def test_an_approval_to_delete_sends_nothing(session):
    assert session.before(f"{YES} {DELETE}") == (None, None)
    assert session.setup.approved().returncode == 2 and not session.setup.started()
    assert session.setup.approved(["gmail", "users", "drafts", "delete"]).returncode == 0


ONE = f"{YES} {SCRIPT} 1"
APPROVED = [
    f"env {ONE}", f"{YES} env {SCRIPT} 1", f"A=b {YES} C=d {SCRIPT} 1", f"cd / && {ONE}", f"cd /\n{ONE}", f"true;{ONE}", f"true | {ONE}", f"# it's a note\n{ONE}\n", f"{ONE} ;\n",
    f"{YES} \\\n {SCRIPT} \\\n 1", f"{YES} $BIN/{SCRIPT} 1".replace("$BIN/python3", sys.executable), f"time {ONE}", f"! {ONE}",
    f"{ONE} | cat; echo done", f"{ONE}|cat", f"({ONE} | cat)", f"{{ {ONE} | cat; }}", f"X=$({ONE} | cat); echo done", f"if true; then {ONE} | cat; fi",
    f"if false; then true; else {ONE} | cat; fi", f"for n in 1; do {YES} {SCRIPT} $n | cat; done", f"{YES} {SEND} 2>&1 | while read x; do :; done",
    f"{YES} {SEND} > log 2>&1", f"{YES} {SEND} &> log", f"{YES} {SEND} >> log 2>&1 | cat", f"{YES} {SEND} < /dev/null", f"{YES} python3 - 1 <<'END' 2>&1\n{SCRIPT[12:-1]} # it's a & b\nEND\n",
    f"{YES} {G} +s" + "end --subject 'Tom & Jerry' --body \"a && b & c; (d)\"", f"{YES} {SEND} --body \"$(cat /dev/null)\" --to $HOME --id ${{HOME}} --date $(date '+%F')",
    f"{YES} {SEND} --body \"it's; (a) & 'b' \\\" \\$(c) $5 #1\" a#b \\& \\#", f"{YES} {SEND} --body 'the setting {VAR} is on' --params '{{\"id\": [1]}}'",
    f"read x <<< 'a & b'; {ONE}", f"echo 'a <<b'\n{ONE}", f"while read x; do :; done <<'END'\nit's a & b\n{YES} twice\nEND\n{ONE}",
    f"while read x; do :; done <<-END\n\tit's a & b\n\tEND\n{ONE}", f"# it's a note\n{YES} {SEND} --body 'a & b'",
]


@pytest.mark.parametrize("command", APPROVED)
def test_approved_mail_goes_out_however_the_command_is_written(session, command, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    refusal, result = session.run(command)
    assert not refusal and len(session.setup.started()) == 1, (refusal, result)
    assert not session.records()


@pytest.mark.parametrize("text", ["nohup", "tmux", "at", "batch", "'&'", '"&"', "'a & b'", "'#1 & more'", "'bash -c \"sleep 30 &\"'"])
def test_literal_arguments_do_not_count_as_background(session, text):
    for option in ("--subject", "--body"):
        assert session.before(f"{YES} {G} +s" + f"end {option} {text}") == (None, None)
        assert [record["actions"] for record in session.records()] == [["gmail helper send"]]
        session.after()


NO_FORM = "has to stand directly in front of gws or python3, and that has to be the last command, or be followed by a pipe"
FORM = [
    *(f"{ONE}{rest}" for rest in ("; true", " && true", " || true", "\ntrue", " # note", " # note\ntrue", " \\ \ntrue", " > >(cat)", " <(true)", " > log; true", " `true`", " $(echo 'x;')",
                                  " $'a'", " | cat", " || cat | cat", " 'a\n'\\''b'; true")[:13]),
    f"({ONE})", f"{{ {ONE}; }}", f"X=$({ONE})", f"if true; then {ONE}; fi", f"for n in 1; do {YES} {SCRIPT} $n; done", f"f() {{ {ONE}; }}; f", f"! {ONE} && true",
    f"{YES} {BASH} -c '{SEND} 2>&1'", f"{YES} {BASH} <<'END'\n{SCRIPT} 1\nEND", f"{YES} {BASH} send.sh", f"{YES} {BASH} send.sh --subject 'Meet at the screen' --body nohup", f"P=python3; {YES} $P send.py", f"{YES} 'python3' send.py", f"{YES} ./send.py", f"{YES} python3.sh",
    f"env -i {YES} {SCRIPT} 1", f"{YES} env -i {SCRIPT} 1", f"env env {ONE}", f"{YES} A=$(true) {SCRIPT} 1", f"{YES} > log {SCRIPT} 1", f"{YES} 2>&1 {SCRIPT} 1", f"{YES}\n{SCRIPT} 1", f"{YES} # {SCRIPT} 1",
    f"{YES} python3 - <<END\n{SCRIPT[12:-1]}\nEND", f"{YES} python3 - <<'END'\npass\nEND\ntrue", f"{YES} python3 - <<'END' 'a\nEND\n'; true", f"{YES} python3 - <<'END'; true\npass\nEND", f"{YES} python3 - <<'END' && true\npass\nEND", f"{YES} python3 - <<'END'\npass", f"{YES} python3 - <<< 'pass'",
    f"{YES} {SEND} --body 'not closed", f"cat <<'END'\n{ONE}\nEND", f"echo 'a; {ONE}'", f"{YES}0 {SCRIPT} 1", f"{YES[:-2]}=0 {SCRIPT} 1 {YES[:-2]}",
]


@pytest.mark.parametrize("command", FORM)
def test_any_other_form_opens_no_approval_and_says_what_to_do(session, command, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    if YES not in command:
        assert session.before(command) == (None, None)
    else:
        refusal, note = session.before(command)
        assert refusal is None and note.startswith("No approval was opened: ") and NO_FORM in note
    assert not session.state().exists()
    session.run(command)
    assert not session.setup.started()


TWO, BEHIND, WHOLE = "two approvals in one command", "does not run in the background", "set for this whole session"
REFUSED = [
    (TWO, {"command": f"{YES} {SEND}; {YES} {SEND}"}),
    (TWO, {"command": f"{YES} {SCRIPT} 1 && {YES} {SCRIPT} 1"}),
    (TWO, {"command": f"{YES} {SEND} --body 'put {YES} in front'"}),
    (BEHIND, {"command": f"{YES} {SEND}", "background": True}),
    (BEHIND, {"command": f"{YES} {SEND} &"}),
    (BEHIND, {"command": f"{YES} {SCRIPT} 1 & wait"}),
    (BEHIND, {"command": f"({YES} {SCRIPT} 1)&"}),
    (BEHIND, {"command": f"sleep 1 & {YES} {SCRIPT} 1"}),
    (BEHIND, {"command": f"{YES} {SEND} | cat &"}),
    (BEHIND, {"command": f"{YES} {SEND} | cat; sleep 30 &"}),
    (BEHIND, {"command": f"{YES} {SEND} 2>&1&"}),
    (BEHIND, {"command": f"{YES} {SEND} > log&"}),
    (BEHIND, {"command": f"{YES} {SCRIPT} 1 > log 2>&1 &\ntrue"}),
    (BEHIND, {"command": f"{YES} {SCRIPT} 1 &# it's quick"}),
    (BEHIND, {"command": f"{YES} {SCRIPT} 1 a#b &"}),
    *((BEHIND, {"command": f"{YES} {run}"}) for run in (
        "bash -c 'sleep 30 >/dev/null 2>&1 &'", "sh -c 'sleep 30 &'", "/bin/bash -lc 'sleep 30& true'", "env bash -c 'sleep 30 &'", "nice -n 5 zsh -c 'sleep 30 &'",
        "bash -c \"bash -c 'sleep 30 &'\"", "bash <<'END'\nsleep 30 &\nEND", "bash <<< 'sleep 30 &'", "dash -c 'sleep 30 &' 2>&1", "nohup sleep 30",
        "/usr/bin/nohup sleep 30", "env setsid sleep 30", "tmux new -d 'sleep 30'", "screen -dm sleep 30", "at now", "batch")),
    (BEHIND, {"command": f"echo 'sleep 30 &' | {YES} bash"}),
    (WHOLE, {"command": f"{YES} {SEND} | cat", VAR: "1"}),
    (WHOLE, {"command": f"{YES} {SEND}", VAR: "1"}),
    (WHOLE, {"command": f"{YES} {SCRIPT} 1", VAR: "0"}),
]


@pytest.mark.parametrize("reason, call", REFUSED)
def test_what_is_refused_opens_no_approval_and_the_advice_works(session, reason, call):
    refusal, _ = session.before(**call)
    assert refusal.startswith("Refused: ") and reason in refusal
    assert not session.state().exists() and not session.setup.started()
    advice = {TWO: "as a command of its own", BEHIND: "in the foreground, without `&` or a program such as `nohup`", WHOLE: "start a new session"}[reason]
    assert advice in refusal
    assert session.run(f"{YES} {SEND}")[1].returncode == 0


@pytest.mark.parametrize("run", [
    "env -S \"bash -c 'sleep 30 &'\"", "env -S 'bash -c \"sleep 30 &\"'", "env A=b bash -c 'sleep 30 &'", "/usr/bin/env bash -c 'sleep 30 &'", "command bash -c 'sleep 30 &'",
    "exec bash -c 'sleep 30 &'", "time bash -c 'sleep 30 &'", "nice bash -c 'sleep 30 &'", "nohup bash -c 'sleep 30'", "xargs -I{} bash -c 'sleep 30 &'", "eval 'sleep 30 &'",
    "'bash' -c 'sleep 30 &'", "\\bash -c 'sleep 30 &'", "b''ash -c 'sleep 30 &'", "$SHELL -c 'sleep 30 &'", "perl -e 'system(\"sleep 30 &\")'", "fish -c 'sleep 30 &'", "gws.sh 'sleep 30 &'",
    "env A=b /usr/bin/nohup python3 send.py", "python3x 'sleep 30 &'"])
def test_wrapped_shell_background_is_refused(session, run):
    for before in ("", "env ", "A=b ", "true; ", "true | "):
        refusal, _ = session.before(f"{before}{YES} {run}")
        assert BEHIND in refusal and NO_FORM in refusal and not session.state().exists()


@pytest.mark.parametrize("command", [f"true & {SCRIPT} 1", f"echo {G} & echo", "ls", f"{G} users messages list &"])
def test_a_command_without_an_approval_is_not_restricted(session, command):
    assert session.before(command, background=True, **{VAR: "1"}) == (None, None) and not session.state().exists()


@pytest.mark.parametrize("command", [f"grep -rn {YES} docs", f'git commit -m "needs {YES}"', f'X="$({YES} {SCRIPT} 1)"', f"export {YES}; {SCRIPT} 1"])
def test_an_approval_that_stands_elsewhere_opens_nothing_and_says_so(session, command):
    refusal, note = session.before(command)
    assert refusal is None and note.startswith("No approval was opened: ") and NO_FORM in note
    assert not session.state().exists()


OUTLIVES = [
    f"{YES} export {VAR}", f"{YES} command export {VAR}", f"{YES} builtin export {VAR}", f"{YES} declare -x {VAR}", f"{YES} typeset -x {VAR}", f"{YES} readonly {VAR}",
    f"{YES}; export {VAR}", f"{YES}\nexport {VAR}", f"set -a; {YES}", f"set -a && {YES} && true", f"{YES} > log; export {VAR}", f"set -o posix; {YES} :",
    f"{YES} 2>&1 export {VAR}", f"{YES} 2> log export {VAR}", f"{YES} > log export {VAR}", f"{YES} &> log export {VAR}", f"{YES} {{fd}}> log export {VAR}", f"{YES} \\export {VAR}", f"{YES} 'export' {VAR}",
    f"A=b {YES} C=d export {VAR}", f"env {YES} true; {YES[:-2]}=1; export {VAR}", f"f() {{ export {VAR}; }}; {YES} f", f"f () {{ export {VAR}; }}\n{YES} f",
    f"function f {{ export {VAR}; }}; {YES} f", f"{{ {YES} export {VAR}; }}", f"if true; then {YES} export {VAR}; fi", f"{YES} eval 'export {VAR}'", f"{YES} exec 2> log; export {VAR}",
    f"{YES} # note\nexport {VAR}", f"{YES} # gws gmail\nexport {VAR}", f"{YES} # python3 send.py\nexport {VAR}", f"{YES} \\\n# gws\nexport {VAR}", f"{YES} gws=1\nexport {VAR}",
    *(f"{defined}{YES} gws{rest}; true" for defined in (f"gws() {{ export {VAR}; }}; ", "source ./functions; ") for rest in ("", " a", " > log", " 2>&1")),
    f"source ./functions\n{YES} send_it", f"{YES} exported_function",
]


@pytest.mark.parametrize("before, after", [("; ", ""), ("; ", " | cat; {}"), (" | ", " | {}"), ("\n", " | cat\n{}"), ("; (", " | cat); ({})"), ("; A=$(", " | cat); B=$({})"), ("; { ", " | cat; }; { {}; }")])
def test_calls_outside_the_approved_command_are_refused(session, before, after):
    """Calls before it, which find the approval open and unused, and calls after it."""
    last = f"{SCRIPT} 1"
    session.run(f"{last}{before}{YES} {SCRIPT.replace('str(n)', repr('approved'))} 1{after.replace('{}', last)}")
    assert [call[-1] for call in session.setup.started()] == ["approved"] and not session.records()


@pytest.mark.parametrize("command", OUTLIVES)
def test_a_setting_that_outlives_its_command_opens_no_approval(session, command, tmp_path, monkeypatch):
    """A later command of the same line would use it. The launcher sends nothing."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "functions").write_text(f"gws() {{ export {VAR}; }}\nsend_it() {{ export {VAR}; }}\n")
    session.setup.env["BASH_FUNC_exported_function%%"] = f"() {{ export {VAR}; }}"
    refusal, said = session.before(f"{command}; {SCRIPT} 1")
    assert (refusal and TWO in refusal) or NO_FORM in said
    assert not session.state().exists()
    session.run(f"{command}; {SCRIPT} 1")
    assert not session.setup.started()


@pytest.mark.parametrize("shell", ["bash", "zsh"])
@pytest.mark.parametrize("calls", [1, 2])
def test_in_the_accepted_form_the_setting_does_not_reach_a_later_command(shell, calls, tmp_path):
    """Not even if the shell has a function of this name that exports the setting: this is why a pipe may follow and nothing else."""
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    (tmp_path / "functions").write_text(f"gws() {{ export {VAR}; echo ran; }}\n")
    approved = f"{YES} gws a"
    assert gmail_send_gate._approved_call(f". ./functions; {approved} | cat; env") and not gmail_send_gate._approved_call(f". ./functions; {approved}; env")
    result = subprocess.run([shutil.which(shell), "-c", f". ./functions; {f'{approved} | cat; ' * calls}env"], cwd=tmp_path, env={"PATH": os.defpath}, capture_output=True, text=True)
    assert result.stdout.count("ran\n") == calls and VAR not in result.stdout, result


def _time(text):
    """The time in the advice, as seconds from now."""
    hour, minute = map(int, re.search(r"at (\d\d):(\d\d)\.", text).groups())
    now = time.localtime()
    return ((hour - now.tm_hour) * 3600 + (minute - now.tm_min) * 60 - now.tm_sec) % 86400


def _close(text):
    """What the advice says, done by a shell of the same session."""
    return re.search(r"`(python3 .+ --close)`", text)[1]


def test_a_second_approval_waits_for_the_first_command(session):
    assert session.before(f"{YES} {SCRIPT} 1", number="first") == (None, None)
    refusal, _ = session.before(f"{YES} {SEND}", number="second")
    assert refusal.startswith("Refused: the approval of an earlier command of this session is still open.") and 600 <= _time(refusal) + 2 <= 664
    session.after("second")  # the refused one closes nothing
    session.after("first", tool="Read")
    session.after("first", session="session-b")
    assert session.records()[0]["tool_use_id"] == "first"
    assert session.before(f"{YES} {SEND}", session="session-b") == (None, None), "another session has its own"
    session.after("first")
    assert session.before(f"{YES} {SEND}") == (None, None)


def test_a_command_that_was_cut_off_is_closed_by_hand(session):
    assert session.before(f"{YES} {SCRIPT} 1") == (None, None)  # and then it was refused, or stopped: no hook runs
    refusal, _ = session.before(f"{YES} {SEND}")
    done = subprocess.run([BASH, "-c", _close(refusal)], env=session.setup.env, capture_output=True, text=True)
    assert done.returncode == 0 and done.stdout == "This session has no open Gmail approval now.\n" and not session.records()
    assert session.run(f"{YES} {SEND}")[1].returncode == 0


@pytest.mark.parametrize("args, settings", [(["--close"], {"CLAUDE_CODE_SESSION_ID": None}), (["--help"], {}), (["--close", "x"], {})])
def test_closing_by_hand_says_if_it_closed_nothing(session, args, settings):
    session.before(f"{YES} {SCRIPT} 1")
    result = session.hook("gmail_pass_cleanup.py", args=args, **settings)
    assert result.returncode == 1 and not result.stdout and "gmail_pass_cleanup.py --close" in result.stderr and session.records()


def test_closing_by_hand_in_a_codex_session(session):
    session.before(f"{YES} {SCRIPT} 1", session="thread")
    assert session.hook("gmail_pass_cleanup.py", args=["--close"], CLAUDE_CODE_SESSION_ID=None, CODEX_THREAD_ID="thread").returncode == 0
    assert not session.records()


def test_a_damaged_record_is_named_and_can_be_closed(session):
    session.before(f"{YES} {SCRIPT} 1")
    next(session.state().glob("approval-*")).write_text("{")
    session.after()  # it names no command, so its end closes nothing
    refusal, _ = session.before(f"{YES} {SEND}")
    assert "the approval record of this session is damaged" in refusal and 600 <= _time(refusal) + 2 <= 664
    assert subprocess.run([BASH, "-c", _close(refusal)], env=session.setup.env, capture_output=True).returncode == 0
    assert session.run(f"{YES} {SEND}")[1].returncode == 0


def test_an_approval_that_cannot_be_recorded_is_said_and_sends_nothing(session):
    session.state().parent.mkdir(parents=True)
    session.state().write_text("in the way")
    refusal, note = session.before(f"{YES} {SEND}")
    assert refusal is None and note.startswith("This approval could not be recorded (") and "the call is refused" in note
    assert session.setup.approved().returncode == 2 and not session.setup.started()
    session.after()
    session.state().unlink()
    refusal, note = session.before(f"{YES} {SEND}", session=None)
    assert refusal is None and "needs the ids of its session and its command" in note and not session.records()


LIST, APPROVAL = "gmail_calls.py", "gmail_approval.py"


@pytest.mark.parametrize("name, text", [
    *((name, text) for name in (LIST, APPROVAL) for text in (None, "(", "", "raise SystemExit(0)")),
    *((LIST, f"GATED_CALLS = {value}") for value in (
        "None", "()", "1", "'gws'", "[]", "{}", "(None,)", "((),)", "(('gws', 'send'),)", "('abc',)", "((None, 'send', 'why'),)", "(((), 'send', 'why'),)",
        "(('gws', 'send', 'why'),)", "((('gws', None), 'send', 'why'),)", "((('gws', ''), 'send', 'why'),)", "((('gws', '('), 'send', 'why'),)",
        "((('gws',), None, 'why'),)", "((('gws',), 'send', None),)", "((('gws',), 'send', ''),)")),
    *((APPROVAL, f"ANY_ACTION = 'any'\n{rest}") for rest in (
        "open_approval = None\nclass ApprovalOpen(Exception): pass", "def open_approval(*args): pass\nApprovalOpen = None",
        "def open_approval(*args): pass\nclass ApprovalOpen: pass"))])
def test_without_the_shared_list_relevant_commands_are_refused(tmp_path, monkeypatch, name, text):
    """The list is missing, cannot be read, or loads and is not such a list."""
    checkout = tmp_path / "checkout"
    shutil.copytree(ROOT / ".claude/hooks", checkout / ".claude/hooks")
    (checkout / "lib").mkdir()
    for module in ("gmail_calls.py", "gmail_approval.py"):
        shutil.copy(ROOT / "lib" / module, checkout / "lib")
    (checkout / "lib" / name).unlink()
    if text is not None:
        (checkout / "lib" / name).write_text(text)
    (tmp_path / "gws").mkdir()
    for setup in launcher_tests.isolated(launcher_tests.Setup(tmp_path / "gws"), monkeypatch):
        session = Session(setup, checkout / ".claude/hooks")
        for command in (SEND, f"{YES} {SEND}", f"{YES} python3 send.py", f"{G} users messages list"):
            refusal, _ = session.before(command)
            assert "cannot be loaded" in refusal and "Repair lib/gmail_calls.py and lib/gmail_approval.py" in refusal
        for command in ("ls", "gws calendar events list", "grep gmail docs"):
            assert session.before(command) == (None, None)
        closed = session.hook("gmail_pass_cleanup.py", {"tool_name": "Bash", "session_id": "session-a", "tool_use_id": "use-1"})
        assert closed.returncode == 0, "a command that already ran is not disturbed"
        assert ("the approval was not closed" in closed.stderr) == (name == APPROVAL and text != "raise SystemExit(0)")


@pytest.mark.parametrize("event", ["", "[]", {"tool_name": "Bash"}, {"tool_name": "Bash", "session_id": "session-a"},
                                   {"tool_name": "Bash", "session_id": "session-a", "tool_use_id": None}])
def test_an_end_without_ids_closes_nothing(session, event):
    session.before(f"{YES} {SCRIPT} 1")
    assert session.hook("gmail_pass_cleanup.py", event).returncode == 0 and session.records()


def test_a_long_approved_command_is_checked_quickly(session):
    for text in ("it's <<a & " * 20000, "a'" * 100001, "<<a\n" * 50000, "(" * 200000, "a " * 100000, "\"$(a) " * 50000, "\\;" * 100000, "$(a " * 50000, " " * 200000 + "x;", "<<'a'\n" * 30000):
        started = time.monotonic()
        session.before(f"{YES} {SCRIPT} 1 {text}")
        assert time.monotonic() - started < 5
        session.after()


def _wired(path, event):
    groups = json.loads((ROOT / path).read_text())["hooks"].get(event, [])
    return [hook["command"] for group in groups if re.fullmatch(group.get("matcher", ".*"), "Bash") for hook in group["hooks"]]


@pytest.mark.parametrize("path, ends", [(".claude/settings.json", ["PostToolUse", "PostToolUseFailure"]), (".codex/hooks.json", ["PostToolUse"])])
def test_a_harness_that_opens_an_approval_also_closes_it(session, path, ends):
    """The commands as they are written in the settings. Codex reports a command that failed as PostToolUse too."""
    env = {**session.setup.env, "CLAUDE_PROJECT_DIR": str(ROOT), "PATH": os.environ["PATH"] + os.pathsep + os.path.dirname(shutil.which("git", path=os.defpath) or "")}
    opens = [command for command in _wired(path, "PreToolUse") if "gmail_send_gate.py" in command]
    for event in ends:
        closes = [command for command in _wired(path, event) if "gmail_pass_cleanup.py" in command]
        assert len(opens) == len(closes) == 1
        for commands, records in ((opens, 1), (closes, 0)):
            payload = {"session_id": "session-a", "tool_use_id": "use-1", "tool_name": "Bash", "tool_input": {"command": f"{YES} {SCRIPT} 1"}}
            result = subprocess.run([BASH, "-c", commands[0]], env=env, cwd=ROOT, input=json.dumps(payload), capture_output=True, text=True)
            assert result.returncode == 0 and len(session.records()) == records, result


def test_the_codex_installer_knows_the_closing_hook():
    installed = install_codex_hooks.desired_document({}, ROOT)["hooks"]["PostToolUse"]
    assert str(ROOT / ".claude/hooks/gmail_pass_cleanup.py") in installed[0]["hooks"][0]["command"]
    assert install_codex_hooks.desired_document({"hooks": {"PostToolUse": installed}}, ROOT)["hooks"]["PostToolUse"] == installed
