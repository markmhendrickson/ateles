"""Behavioral tests for the installed Gmail launcher and approval lifecycle."""
import importlib.util
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "lib"))
import gmail_gate  # noqa: E402

INSTALLER = ROOT / "execution/scripts/install_gws_gate.py"
PRE = ROOT / ".claude/hooks/gmail_send_gate.py"
POST = ROOT / ".claude/hooks/gmail_pass_cleanup.py"
SEND = ["gmail", "users", "messages", "send"]


@pytest.fixture
def setup_gate(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    package = tmp_path / "node_modules" / "gws-package"
    package.mkdir(parents=True)
    real = package / "real-gws"
    real.write_text("#!/usr/bin/env python3\nimport json,os,sys\n"
                    "from pathlib import Path\n"
                    "with Path(os.environ['FAKE_RECORD']).open('a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')\n"
                    "print('fake-output')\n"
                    "if '--return-seven' in sys.argv: print(sys.stdin.read(), end='')\n"
                    "sys.exit(7 if '--return-seven' in sys.argv else 0)\n")
    real.chmod(0o755)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "gws").symlink_to(real)
    record = tmp_path / "record"
    env = dict(os.environ, HOME=str(home), PATH=str(bindir) + os.pathsep + os.environ["PATH"],
               FAKE_RECORD=str(record))
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env.pop("CODEX_THREAD_ID", None)
    env.pop("ATELES_ALLOW_GMAIL_SEND", None)
    env["CLAUDE_CODE_SESSION_ID"] = "session-a"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", env["PATH"])
    assert subprocess.run([sys.executable, str(INSTALLER)], env=env, capture_output=True).returncode == 0
    return env, record, bindir


def call(env, args=SEND, input_text=""):
    return subprocess.run(["gws"] + list(args), env=env, input=input_text, capture_output=True, text=True)


def approved(env):
    return dict(env, ATELES_ALLOW_GMAIL_SEND="1")


def hook(path, env, command, session="session-a", tool_id=None, background=False):
    payload = {"tool_name": "Bash", "session_id": session, "tool_use_id": tool_id,
               "tool_input": {"command": command, "run_in_background": background}}
    return subprocess.run([sys.executable, str(path)], input=json.dumps(payload), env=env,
                          capture_output=True, text=True)


def test_refusal_and_one_use(setup_gate):
    env, record, _ = setup_gate
    refused = call(env)
    assert refused.returncode == 2 and "one call" in refused.stderr
    assert not record.exists()
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 python3 worker.py").returncode == 0
    assert call(env).returncode == 2
    assert list(gmail_gate.state_dir().glob("pass-*"))
    for value in ("", "0", "true", "1 "):
        assert call(dict(env, ATELES_ALLOW_GMAIL_SEND=value)).returncode == 2
    assert call(approved(env)).returncode == 0
    assert call(env).returncode == 2
    assert len(record.read_text().splitlines()) == 1
    for approval in (None, "1"):
        altered = dict(env)
        if approval:
            altered["ATELES_ALLOW_GMAIL_SEND"] = approval
        assert call(altered).returncode == 2


def test_written_script_and_attached_interpreter_option(setup_gate, tmp_path):
    env, record, _ = setup_gate
    source = "import subprocess\nsubprocess.run(['gws','gmail','users','messages','send'])\n"
    encoded = base64.b64encode(source.encode()).decode()
    script = tmp_path / "new_worker.py"
    bootstrap = ("import base64,pathlib,subprocess; "
                 f"pathlib.Path({str(script)!r}).write_bytes(base64.b64decode({encoded!r})); "
                 f"subprocess.run(['python3','-Wignore',{str(script)!r}])")
    command = "python3 -c" + repr(bootstrap)
    assert hook(PRE, env, command).returncode == 0
    subprocess.run(["python3", "-c" + bootstrap], env=env, cwd=tmp_path, check=True)
    assert not record.exists()
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 " + command).returncode == 0
    subprocess.run(["python3", "-c" + bootstrap], env=approved(env), cwd=tmp_path, check=True)
    assert len(record.read_text().splitlines()) == 1


def test_denied_part_never_writes_pass(setup_gate):
    env, _, _ = setup_gate
    command = "ATELES_ALLOW_GMAIL_SEND=1 python3 worker.py && gws gmail users drafts delete"
    assert hook(PRE, env, command).returncode == 2
    assert not gmail_gate.state_dir().exists()


def test_one_script_two_calls_gets_one_execution(setup_gate, tmp_path):
    env, record, _ = setup_gate
    script = tmp_path / "two_calls.py"
    script.write_text("import subprocess\n"
                      "for action in ('send','delete'): subprocess.run(['gws','gmail','users',"
                      "'messages' if action == 'send' else 'drafts',action])\n")
    command = "ATELES_ALLOW_GMAIL_SEND=1 python3 " + str(script)
    assert hook(PRE, env, command).returncode == 0
    subprocess.run(["python3", str(script)], env=approved(env), check=True)
    assert len(record.read_text().splitlines()) == 1


@pytest.mark.parametrize("launcher", ["python", "bash", "node"])
def test_script_wrappers_use_same_gate(setup_gate, tmp_path, launcher):
    if launcher == "node" and not shutil.which("node"):
        pytest.skip("node is unavailable")
    env, record, _ = setup_gate
    if launcher == "node":
        script = tmp_path / "worker.js"
        script.write_text("require('child_process').spawnSync('gws', ['gmail','users','messages','send'], {stdio:'inherit'});")
        command = ["node", str(script)]
    else:
        script = tmp_path / "worker.py"
        script.write_text("import subprocess\nsubprocess.run(['gws','gmail','users','messages','send'])\n")
        command = ["python3", str(script)] if launcher == "python" else ["bash", "-c", "python3 " + str(script)]
    subprocess.run(command, env=env, cwd=tmp_path, check=True)
    assert not record.exists()
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 " + " ".join(command)).returncode == 0
    subprocess.run(command, env=approved(env), cwd=tmp_path, check=True)
    assert len(record.read_text().splitlines()) == 1


def test_pass_validation_and_race(setup_gate):
    env, record, _ = setup_gate
    folder = gmail_gate.state_dir()
    assert call(env).returncode == 2  # missing folder
    for age in (-60, 601):
        name = gmail_gate.write_pass(session_id="session-a", folder=folder)
        value = json.loads(name.read_text())
        value["time"] -= age; name.write_text(json.dumps(value))
        assert call(approved(env)).returncode == 2
        gmail_gate.cleanup_session("other", folder=folder)
    name = gmail_gate.write_pass(session_id="another", args=["different"], folder=folder)
    assert call(approved(env)).returncode == 2
    assert name.exists()  # a nonmatching pass remains for its intended call
    name.unlink()
    for _ in range(10):
        gmail_gate.write_pass(session_id="session-a", folder=folder)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: call(approved(env)).returncode, range(2)))
        assert sorted(results) == [0, 2]
    assert len(record.read_text().splitlines()) == 10
def test_action_session_digest_and_lifetime(setup_gate):
    env, record, _ = setup_gate
    folder = gmail_gate.state_dir()
    drafts = ["gmail", "users", "drafts", "delete"]
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 gws gmail +send", background=True).returncode == 0
    assert call(approved(env), drafts).returncode == call(env, ["gmail", "+send"]).returncode == 2
    assert len(list(folder.glob("pass-*"))) == 1 and not record.exists()
    assert (call(approved(env), ["gmail", "+send"]).returncode,
            call(approved(env), ["gmail", "+send"]).returncode) == (0, 2)
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 echo done", session=None).returncode == 0
    assert not list(folder.glob("pass-*"))
    name = gmail_gate.write_pass(session_id="session-a", folder=folder)
    for session in ("", "other"):
        assert call(approved(dict(env, CLAUDE_CODE_SESSION_ID=session))).returncode == 2
    assert name.exists()
    gmail_gate.write_pass(args=SEND, folder=folder)
    assert call(env, SEND + ["--id", "other"]).returncode == 2
    assert call(dict(env, CLAUDE_CODE_SESSION_ID=""), SEND).returncode == 0
    assert name.exists()
    named = gmail_gate.write_pass(session_id="session-a", args=SEND, folder=folder)
    assert call(dict(env, CLAUDE_CODE_SESSION_ID="other"), SEND).returncode == 2
    assert named.exists()
@pytest.mark.parametrize("damage", ["json", "array", "object", "mode", "unreadable", "directory", "time", "nan", "negative_infinity", "nested", "field", "actions", "digest"])
def test_damaged_pass_blocks_valid_pass(setup_gate, damage):
    env, record, _ = setup_gate
    folder = gmail_gate.state_dir()
    valid = gmail_gate.write_pass(session_id="session-a", folder=folder)
    bad = gmail_gate.write_pass(session_id="session-a", folder=folder)
    edits = {"time": ("time", time.time() + 6), "nan": ("time", float("nan")),
             "negative_infinity": ("time", -float("inf")), "field": ("session_id", 7),
             "actions": ("actions", [7]), "digest": ("digest", "broken")}
    if damage in edits:
        value = json.loads(bad.read_text()); key, replacement = edits[damage]
        value[key] = replacement; bad.write_text(json.dumps(value))
    elif damage == "directory":
        bad.unlink(); bad.mkdir(); (bad / "partial").write_text("unreadable")
    elif damage in ("mode", "unreadable"):
        bad.chmod(0o644 if damage == "mode" else 0)
    elif damage == "nested":
        bad.write_text("[" * 200000)
    else:
        bad.write_text({"json": "{", "array": "[]", "object": "{}"}[damage])
    refused = call(approved(env))
    assert refused.returncode == 2 and "damaged" in refused.stderr
    assert valid.exists() and not record.exists()
    gmail_gate.cleanup_session("other", folder=folder)
    if damage == "nested": assert not bad.exists()
    assert call(approved(env)).returncode == 0

def test_vanished_pass_is_not_damage(tmp_path, monkeypatch):
    valid = gmail_gate.write_pass(session_id="s", folder=tmp_path)
    vanished = gmail_gate.write_pass(session_id="s", folder=tmp_path)
    original = gmail_gate._read_pass
    def disappear(path):
        if path == vanished: path.unlink()
        return original(path)
    monkeypatch.setattr(gmail_gate, "_read_pass", disappear)
    assert gmail_gate.consume_pass(SEND, session_id="s", folder=tmp_path, approval_value="1")
    assert not valid.exists()


def test_two_sessions_keep_their_own_passes(tmp_path):
    folder = tmp_path / "passes"
    def worker(session):
        args = SEND + ["--id", session]
        count = 0
        until = time.monotonic() + 1.2
        while time.monotonic() < until:
            gmail_gate.write_pass(session_id=session, args=args, folder=folder, background=True)
            assert gmail_gate.consume_pass(args, session_id=session, folder=folder)
            assert not gmail_gate.consume_pass(args, session_id=session, folder=folder)
            gmail_gate.cleanup_session(session, folder=folder)
            count += 1
        return count
    with ThreadPoolExecutor(max_workers=2) as pool:
        counts = list(pool.map(worker, ("one", "two")))
    assert min(counts) > 0
    assert not list(folder.glob("pass-*"))
def test_pass_is_published_after_complete_write(tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()
    original = gmail_gate.json.dump
    def paused_dump(record, stream, **kwargs):
        started.set()
        assert release.wait(5)
        original(record, stream, **kwargs)
    monkeypatch.setattr(gmail_gate.json, "dump", paused_dump)
    with ThreadPoolExecutor(max_workers=1) as pool:
        written = pool.submit(gmail_gate.write_pass, session_id="one", folder=tmp_path)
        assert started.wait(5)
        assert not list(tmp_path.glob("pass-*"))
        release.set()
        name = written.result()
    assert gmail_gate.consume_pass(SEND, session_id="one", folder=tmp_path, approval_value="1")
    assert not name.exists()

def test_approved_call_after_noncommand_text_gets_one_pass(setup_gate):
    env, _, _ = setup_gate
    prefixes = ("# don't\n", "echo done # it's fine\n",
                "git commit -F - <<EOF\ndon't\nEOF\n", "echo $'it\\'s' ; ")
    for prefix in prefixes:
        command = prefix + "ATELES_ALLOW_GMAIL_SEND=1 gws gmail users messages send"
        assert hook(PRE, env, command).returncode == 0
        folder = gmail_gate.state_dir()
        assert len(list(folder.glob("pass-*"))) == 1
        assert call(approved(env)).returncode == 0
        assert call(env).returncode == 2


def test_cleanup_stale_incomplete_passes(tmp_path):
    folder = tmp_path / "passes"
    folder.mkdir()
    for prefix in ("new-", "claimed-"):
        path = folder / (prefix + "stale")
        path.write_text("partial")
        old = time.time() - gmail_gate.MAX_AGE - 1
        os.utime(path, (old, old))
    gmail_gate.cleanup_session("one", folder=folder)
    assert not list(folder.iterdir())


def test_cleanup_and_background(setup_gate):
    env, _, _ = setup_gate
    folder = gmail_gate.state_dir()
    hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 echo done")
    assert list(folder.glob("pass-*"))
    hook(POST, env, "ATELES_ALLOW_GMAIL_SEND=1 echo done")
    assert not list(folder.glob("pass-*"))
    hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 python3 worker.py &")
    hook(POST, env, "ATELES_ALLOW_GMAIL_SEND=1 python3 worker.py &")
    assert len(list(folder.glob("pass-*"))) == 1
    assert call(approved(env)).returncode == 0


def test_classifier_and_passthrough(setup_gate):
    env, record, _ = setup_gate
    assert gmail_gate.is_gated_call(["--verbose", "gmail", "users", "--format", "x", "drafts", "delete"])
    assert not gmail_gate.is_gated_call(["gmail", "--unknown", "users", "drafts", "create"])
    assert gmail_gate.is_gated_call(["--unknown", "value", "gmail", "users", "drafts", "send"])
    assert not gmail_gate.is_gated_call(["gmail", "users", "drafts", "create", "--body", "+send"])
    assert not gmail_gate.is_gated_call(SEND + ["--help"])
    assert not gmail_gate.is_gated_call(SEND + ["--dry-run"])
    assert gmail_gate.is_gated_call(SEND + ["--body", "--help"])
    assert gmail_gate.is_gated_call(SEND + ["--", "--help"])
    assert gmail_gate.is_gated_call(SEND + ["--", "--dry-run"])
    assert not gmail_gate.is_gated_call(["drive", "files", "list"])
    result = call(env, ["drive", "files", "list", "--return-seven"], input_text="same input\n")
    assert result.returncode == 7 and result.stdout == "fake-output\nsame input\n"
    assert json.loads(record.read_text().splitlines()[0]) == ["drive", "files", "list", "--return-seven"]


@pytest.mark.parametrize("args", [
    ["gmail", "users", "messages", "list", "--page-all"],
    ["gmail", "users", "messages", "list", "--page-limit", "3"],
    ["gmail", "+triage", "--max", "5", "--query", "x", "--labels"],
    ["gmail", "+read", "--id", "1", "--headers", "--html"],
    ["gmail", "users", "messages", "attachments", "get", "--output", "f"],
    ["gmail", "users", "messages", "attachments", "get", "-o", "f"],
    ["gmail", "users", "drafts", "create", "--upload", "f"],
    ["gmail", "users", "drafts", "create", "--raw", "f"],
    ["gmail", "+watch", "--project", "p"],
    ["gmail", "+send", "--html", "--dry-run"],
    ["gmail:v1", "users", "messages", "list", "--page-all"],
    ["gmail", "users", "drafts", "create", "--mystery", "value"],
])
def test_read_table(setup_gate, args):
    env, _, _ = setup_gate
    assert not gmail_gate.is_gated_call(args)
    assert call(env, args).returncode == 0


@pytest.mark.parametrize("args", [
    ["gmail:v1", "users", "messages", "send"],
    ["gmail", "users", "messages", "send", "--body", "--dry-run"],
    ["gmail", "users", "messages", "send", "--body", "--help"],
    ["gmail", "users", "messages", "send", "--unknown", "--dry-run"],
    ["gmail", "users", "messages", "send", "--unknown", "--help"],
    ["gmail", "users", "messages", "send", "--mystery", "value"],
    ["gmail", "users", "drafts", "delete", "--format", "json"],
])
def test_gated_table(setup_gate, args):
    env, _, _ = setup_gate
    assert gmail_gate.is_gated_call(args)
    assert call(env, args).returncode == 2


def test_session_match_through_launcher(setup_gate):
    env, _, _ = setup_gate
    name = gmail_gate.write_pass(session_id="session-a")
    assert call(dict(env, CLAUDE_CODE_SESSION_ID="session-b")).returncode == 2
    assert name.exists()
    assert call(approved(dict(env, CLAUDE_CODE_SESSION_ID="session-a"))).returncode == 0
    name = gmail_gate.write_pass(session_id="session-c")
    assert call(approved(dict(env, CODEX_THREAD_ID="session-c", CLAUDE_CODE_SESSION_ID=""))).returncode == 0
    assert call(dict(env, CLAUDE_CODE_SESSION_ID="wrong", CODEX_THREAD_ID="session-c")).returncode == 2
    name.unlink(missing_ok=True)


def test_pass_lifetime_and_tool_identity(setup_gate):
    env, _, _ = setup_gate
    folder = gmail_gate.state_dir()
    prefix = "ATELES_ALLOW_GMAIL_SEND=1 python3 worker.py"
    for command, background in ((prefix, True), (prefix + " & echo x", False)):
        assert hook(PRE, env, command, tool_id="slow", background=background).returncode == 0
        assert hook(POST, env, command, tool_id="slow").returncode == 0
        assert len(list(folder.glob("pass-*"))) == 1
        assert call(approved(env)).returncode == 0
    for suffix in (" 2>&1", " &> log", " && echo x"):
        assert hook(PRE, env, prefix + suffix, tool_id="slow").returncode == 0
        assert hook(POST, env, prefix + suffix, tool_id="slow").returncode == 0
        assert not list(folder.glob("pass-*"))
    hook(PRE, env, prefix, tool_id="slow")
    hook(PRE, env, prefix, tool_id="quick")
    malformed = folder / "pass-malformed"
    malformed.write_text("[]")
    hook(POST, env, prefix, tool_id="quick")
    assert len(list(folder.glob("pass-*"))) == 1
    assert call(approved(env)).returncode == 0
    hook(PRE, env, prefix, tool_id="old")
    hook(POST, env, prefix)  # a missing id falls back to the session
    assert not list(folder.glob("pass-*"))
    hook(PRE, env, prefix)
    hook(POST, env, prefix, tool_id="new")  # likewise when only PostToolUse has an id
    assert not list(folder.glob("pass-*"))


def test_failure_cleanup_is_wired_and_removes_pass(setup_gate):
    env, _, _ = setup_gate
    settings = json.loads((ROOT / ".claude/settings.json").read_text())
    failures = settings["hooks"]["PostToolUseFailure"]
    assert any("Bash" in row["matcher"] and any("gmail_pass_cleanup.py" in hook["command"]
               for hook in row["hooks"]) for row in failures)
    command = "ATELES_ALLOW_GMAIL_SEND=1 python3 worker.py"
    hook(PRE, env, command, tool_id="failed")
    assert list(gmail_gate.state_dir().glob("pass-*"))
    hook(POST, env, command, tool_id="failed")
    assert not list(gmail_gate.state_dir().glob("pass-*"))


@pytest.mark.parametrize("command", [
    "(ATELES_ALLOW_GMAIL_SEND=1 python3 w.py)",
    "if true; then ATELES_ALLOW_GMAIL_SEND=1 python3 w.py; fi",
    "X=1 ATELES_ALLOW_GMAIL_SEND=1 python3 w.py",
    "time ATELES_ALLOW_GMAIL_SEND=1 python3 w.py",
    "ATELES_ALLOW_GMAIL_SEND=1 python3 w.py --body 'hello\nATELES_ALLOW_GMAIL_SEND=1 here'",
])
def test_one_pass_for_approved_command(setup_gate, command):
    env, _, _ = setup_gate
    assert hook(PRE, env, command).returncode == 0
    assert len(list(gmail_gate.state_dir().glob("pass-*"))) == 1
    assert call(approved(env)).returncode == 0
    assert call(env).returncode == 2


@pytest.mark.parametrize("body, before, after", [
    ("'a; b && c'", "", ""),
    ('"line one\nit\'s; line two | done"', "", ""),
    ('"$(cat f.html)"', "", ""),
    ("'<p>a &amp; b</p>\n<p>c</p>'", "", ""),
    ('"5 o\'clock # not a comment\nnext"', "", ""),
    (r"$'it\'s\nfine; ok'", "", ""),
    ("\"$(cat <<'EOF'\nit's; fine\nEOF\n)\"", "", ""),
    ('"it\'s; fine"', "cat > f.html <<'EOF'\n<p>it's; fine</p>\nEOF\n", ""),
    ("'a; b'", "", " | jq .id"),
    ("'a; b'", "", " 2>&1 && echo ok"),
])
def test_approved_mail_with_shell_text_gets_one_pass(setup_gate, body, before, after):
    env, _, _ = setup_gate
    command = before + "ATELES_ALLOW_GMAIL_SEND=1 gws gmail +send --subject 'S; t' --body " + body + after
    result = hook(PRE, env, command)
    assert result.returncode == 0, result.stdout
    assert len(list(gmail_gate.state_dir().glob("pass-*"))) == 1
    assert call(approved(env), ["gmail", "+send"]).returncode == 0
    assert call(env, ["gmail", "+send"]).returncode == 2


def test_missing_hook_helper_refuses(setup_gate, tmp_path):
    env, _, _ = setup_gate
    source = PRE.read_text()
    isolated = tmp_path / ".claude" / "hooks"
    isolated.mkdir(parents=True)
    (isolated / "gmail_send_gate.py").write_text(source)
    (isolated / "_session_integrity.py").write_bytes((PRE.parent / "_session_integrity.py").read_bytes())
    path = isolated / "gmail_send_gate.py"
    for command in ("gws gmail:v1 users messages send", "ATELES_ALLOW_GMAIL_SEND=1 python3 w.py"):
        result = hook(path, env, command)
        assert result.returncode == 2
        assert "gmail_gate.py" in result.stdout


def test_non_gated_when_state_unwritable(setup_gate):
    env, record, _ = setup_gate
    gate_path = gmail_gate.state_dir()
    gate_path.parent.mkdir(parents=True)
    gate_path.write_text("not a directory")
    assert call(env, ["drive", "files", "list"]).returncode == 0
    assert call(env).returncode == 2
    assert len(record.read_text().splitlines()) == 1


def test_missing_helper_fails_closed_only_for_gmail(setup_gate):
    env, record, bindir = setup_gate
    (bindir / "gmail_gate.py").unlink()
    assert call(env).returncode == 2
    assert call(env, ["gmail:v1", "users", "messages", "send"]).returncode == 2
    assert call(env, ["drive", "files", "list"]).returncode == 0
    assert len(record.read_text().splitlines()) == 1


def test_installer_lifecycle(setup_gate, tmp_path):
    env, _, bindir = setup_gate
    def install(*args):
        return subprocess.run([sys.executable, str(INSTALLER), *args], env=env, capture_output=True, text=True)
    assert install("--check").returncode == 0
    assert install().returncode == 0
    assert install("--uninstall").returncode == 0
    assert install("--check").returncode == 1
    assert install().returncode == 0
    # Simulate npm replacing the command symlink with the package original.
    (bindir / "gws").unlink()
    (bindir / "gws").symlink_to(tmp_path / "node_modules/gws-package/real-gws")
    assert install("--check").returncode == 1
    assert install().returncode == 0
    assert install("--check").returncode == 0


def test_unknown_and_missing_installer(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    env = dict(os.environ, PATH=str(bindir))
    assert subprocess.run([sys.executable, str(INSTALLER)], env=env).returncode == 1
    target = bindir / "gws"
    target.write_text("#!/bin/sh\nexit 0\n")
    target.chmod(0o755)
    assert subprocess.run([sys.executable, str(INSTALLER)], env=env).returncode == 1
    assert target.read_text().endswith("exit 0\n")


def test_end_to_end(setup_gate, tmp_path):
    env, record, _ = setup_gate
    script = tmp_path / "sent_from_script.py"
    script.write_text("import subprocess\nsubprocess.run(['gws','gmail','users','messages','send'])\n")
    command = "ATELES_ALLOW_GMAIL_SEND=1 python3 " + str(script)
    assert hook(PRE, env, command).returncode == 0
    assert subprocess.run(command, shell=True, env=env).returncode == 0
    assert hook(POST, env, command).returncode == 0
    assert len(record.read_text().splitlines()) == 1
    assert not list(gmail_gate.state_dir().glob("pass-*"))
