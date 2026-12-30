"""Behavioral tests for the installed Gmail launcher and approval lifecycle."""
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
def test_refusal_and_one_use(setup_gate, tmp_path):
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
    assert hook(POST, env, "done").returncode == 0
    script = tmp_path / "sent_from_script.py"
    script.write_text("import subprocess\nsubprocess.run(['gws','gmail','users','messages','send'])\n")
    command = "ATELES_ALLOW_GMAIL_SEND=1 python3 " + str(script)
    assert hook(PRE, env, command).returncode == 0
    assert subprocess.run(command, shell=True, env=env).returncode == 0
    assert hook(POST, env, command).returncode == 0
    assert len(record.read_text().splitlines()) == 2
    assert not list(gmail_gate.state_dir().glob("pass-*"))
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
    assert hook(PRE, env, command, tool_id="first").returncode == 0
    assert hook(PRE, env, command, tool_id="second").returncode == 2
    subprocess.run(["python3", str(script)], env=approved(env), check=True)
    assert len(record.read_text().splitlines()) == 1
@pytest.mark.parametrize("launcher", ["python", "bash", "node", "attached"])
def test_script_wrappers_use_same_gate(setup_gate, tmp_path, launcher):
    if launcher == "node" and not shutil.which("node"):
        pytest.skip("node is unavailable")
    env, record, _ = setup_gate
    if launcher == "attached":
        source = "import subprocess\nsubprocess.run(['gws','gmail','users','messages','send'])\n"
        encoded = base64.b64encode(source.encode()).decode()
        script = tmp_path / "new_worker.py"
        bootstrap = ("import base64,pathlib,subprocess; "
                     f"pathlib.Path({str(script)!r}).write_bytes(base64.b64decode({encoded!r})); "
                     f"subprocess.run(['python3','-Wignore',{str(script)!r}])")
        command = ["python3", "-c" + bootstrap]
        command_text = "python3 -c" + repr(bootstrap)
    elif launcher == "node":
        script = tmp_path / "worker.js"
        script.write_text("require('child_process').spawnSync('gws', ['gmail','users','messages','send'], {stdio:'inherit'});")
        command = ["node", str(script)]
    else:
        script = tmp_path / "worker.py"
        script.write_text("import subprocess\nsubprocess.run(['gws','gmail','users','messages','send'])\n")
        command = ["python3", str(script)] if launcher == "python" else ["bash", "-c", "python3 " + str(script)]
    if launcher != "attached":
        command_text = " ".join(command)
    assert hook(PRE, env, command_text).returncode == 0
    subprocess.run(command, env=env, cwd=tmp_path, check=True)
    assert not record.exists()
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 " + command_text).returncode == 0
    subprocess.run(command, env=approved(env), cwd=tmp_path, check=True)
    assert len(record.read_text().splitlines()) == 1
def test_actions_lifetime_values_and_sessions(setup_gate):
    env, record, _ = setup_gate
    folder = gmail_gate.state_dir()
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 gws gmail +send").returncode == 0
    assert call(approved(env), ["gmail", "users", "drafts", "delete"]).returncode == 2
    for value in ("", "0", "true", "1 "):
        assert call(dict(env, ATELES_ALLOW_GMAIL_SEND=value), ["gmail", "+send"]).returncode == 2
    assert call(approved(dict(env, CLAUDE_CODE_SESSION_ID="other")), ["gmail", "+send"]).returncode == 2
    assert call(approved(env), ["gmail", "+send"]).returncode == 0
    assert call(approved(env), ["gmail", "+send"]).returncode == 2
    assert len(record.read_text().splitlines()) == 1
    assert hook(POST, env, "done").returncode == 0
    assert not list(folder.glob("approval-*"))
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 python3 worker.py", session=None).returncode == 0
    assert not list(folder.glob("approval-*"))
    gmail_gate.open_approval("session-a", None, ["messages send"])
    assert call(approved(dict(env, CLAUDE_CODE_SESSION_ID="session-b"))).returncode == 2
    assert call(approved(env)).returncode == 0
    gmail_gate.close_approval("session-a", None)
    gmail_gate.open_approval("session-c", None, ["messages send"])
    assert call(approved(dict(env, CODEX_THREAD_ID="session-c", CLAUDE_CODE_SESSION_ID=""))).returncode == 0
    assert call(approved(dict(env, CLAUDE_CODE_SESSION_ID="wrong", CODEX_THREAD_ID="session-c"))).returncode == 2
def test_open_race_and_independent_sessions(tmp_path):
    folder = tmp_path / "passes"
    for expired, repetitions in ((False, 20), (True, 100)):
        for _ in range(repetitions):
            gmail_gate.close_approval("one", None, folder)
            if expired:
                approval = gmail_gate.open_approval("one", None, ["messages send"], folder)
                old = json.loads(approval.read_text())
                old["time"] -= gmail_gate.MAX_AGE + 1
                approval.write_text(json.dumps(old))
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(lambda _: _try_open("one", folder), range(2)))
            assert sorted(outcomes) == [False, True]
            record = gmail_gate._read_approval(gmail_gate._approval_path(folder, "one"), "one")
            assert [path.name for path in folder.glob("pass-*")] == ["pass-" + record["token"]]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(pool.map(lambda session: _try_open(session, folder), ("two", "three")))
    assert gmail_gate.use_approval(SEND, "two", "1", folder)
    assert gmail_gate.use_approval(SEND, "three", "1", folder)
def _try_open(session, folder):
    try:
        gmail_gate.open_approval(session, None, ["messages send"], folder)
        return True
    except gmail_gate.ApprovalOpen:
        return False
def test_record_published_only_after_write(tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()
    original = gmail_gate.os.replace
    def paused(source, target):
        started.set()
        assert release.wait(5)
        original(source, target)
    monkeypatch.setattr(gmail_gate.os, "replace", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        written = pool.submit(gmail_gate.open_approval, "one", None, ["messages send"], tmp_path)
        assert started.wait(5)
        assert not list(tmp_path.glob("approval-*"))
        release.set()
        approval = written.result()
    assert approval.exists()
    assert gmail_gate.use_approval(SEND, "one", "1", tmp_path)
def test_reopened_window_does_not_lose_its_pass(tmp_path, monkeypatch):
    gmail_gate.open_approval("s", None, ["messages send"], tmp_path)
    original = gmail_gate._read_approval
    def replaced(path, session):
        old = original(path, session)
        monkeypatch.setattr(gmail_gate, "_read_approval", original)
        gmail_gate.close_approval("s", None, tmp_path)
        gmail_gate.open_approval("s", None, ["messages send"], tmp_path)
        return old
    monkeypatch.setattr(gmail_gate, "_read_approval", replaced)
    assert not gmail_gate.use_approval(SEND, "s", "1", tmp_path)
    monkeypatch.setattr(gmail_gate, "_read_approval", original)
    assert gmail_gate.use_approval(SEND, "s", "1", tmp_path)
@pytest.mark.parametrize("damage", ["json", "array", "object", "mode", "directory", "time", "nan",
                                      "negative", "nested", "field", "actions", "token", "session",
                                      "missing_time", "missing_actions", "missing_token", "missing_tool_id"])
def test_damaged_record_refuses_only_its_session(setup_gate, damage):
    env, record, _ = setup_gate
    folder = gmail_gate.state_dir()
    bad = gmail_gate.open_approval("session-a", "bad", ["messages send"], folder)
    gmail_gate.open_approval("other", "good", ["messages send"], folder)
    edits = {"time": ("time", time.time() + 60), "nan": ("time", float("nan")),
             "negative": ("time", -1), "field": ("tool_use_id", 7),
             "actions": ("actions", [7]), "token": ("token", "../bad"),
             "session": ("session_id", "other")}
    if damage in edits:
        value = json.loads(bad.read_text())
        key, replacement = edits[damage]
        value[key] = replacement
        bad.write_text(json.dumps(value))
    elif damage.startswith("missing_"):
        value = json.loads(bad.read_text())
        value.pop(damage.removeprefix("missing_").replace("tool_id", "tool_use_id"))
        bad.write_text(json.dumps(value))
    elif damage == "directory":
        bad.unlink()
        bad.mkdir()
        (bad / "partial").write_text("unreadable")
    elif damage == "mode":
        bad.chmod(0o644)
    elif damage == "nested":
        bad.write_text("[" * 200000)
    else:
        bad.write_text({"json": "{", "array": "[]", "object": "{}"}[damage])
    refused = call(approved(env))
    assert refused.returncode == 2 and "damaged" in refused.stderr
    assert not record.exists()
    assert call(approved(dict(env, CLAUDE_CODE_SESSION_ID="other"))).returncode == 0
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 python3 w.py").returncode == 2
    assert hook(POST, env, "done", tool_id="bad").returncode == 0
    assert not bad.exists()
def test_unreadable_record_fails_closed_and_closes(tmp_path, monkeypatch):
    approval = gmail_gate.open_approval("s", None, ["messages send"], tmp_path)
    original = Path.open
    def unreadable(path, *args, **kwargs):
        if path == approval:
            raise PermissionError("synthetic read failure")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", unreadable)
    with pytest.raises(gmail_gate.DamagedPassError):
        gmail_gate.use_approval(SEND, "s", "1", tmp_path)
    gmail_gate.close_approval("s", None, tmp_path)
    assert not approval.exists()
def test_old_approval_expires_and_is_replaced(setup_gate):
    env, _, _ = setup_gate
    folder = gmail_gate.state_dir()
    approval = gmail_gate.open_approval("session-a", None, ["messages send"], folder)
    value = json.loads(approval.read_text())
    old_token = value["token"]
    value["time"] -= gmail_gate.MAX_AGE + 1
    approval.write_text(json.dumps(value))
    assert not gmail_gate.use_approval(SEND, "session-a", "1", folder)
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 python3 w.py").returncode == 0
    assert not (folder / ("pass-" + old_token)).exists()
    assert call(approved(env)).returncode == 0
def test_approved_call_after_noncommand_text_gets_one_pass(setup_gate):
    env, _, _ = setup_gate
    for prefix in ("# don't\n", "echo done # it's fine\n",
                   "git commit -F - <<EOF\ndon't\nEOF\n", "echo $'it\\'s' ; "):
        command = prefix + "ATELES_ALLOW_GMAIL_SEND=1 gws gmail users messages send"
        assert hook(PRE, env, command).returncode == 0
        assert call(approved(env)).returncode == 0
        assert hook(POST, env, command).returncode == 0
def test_cleanup_stale_files(tmp_path):
    folder = tmp_path / "passes"
    folder.mkdir()
    for prefix in ("approval-", "pass-", "new-", "claimed-"):
        path = folder / (prefix + "stale")
        path.write_text("partial")
        old = time.time() - gmail_gate.MAX_AGE - 1
        os.utime(path, (old, old))
    gmail_gate.close_approval("one", None, folder)
    assert [path.name for path in folder.iterdir()] == ["lock"]
def test_expired_record_interleaving_has_one_winner(tmp_path, monkeypatch):
    approval = gmail_gate.open_approval("one", None, ["messages send"], tmp_path)
    old = json.loads(approval.read_text())
    old["time"] -= gmail_gate.MAX_AGE + 1
    approval.write_text(json.dumps(old))
    read, proceed = threading.Event(), threading.Event()
    original = gmail_gate._read_approval
    def paused(path, session):
        record = original(path, session)
        if threading.current_thread().name == "first":
            read.set()
            assert proceed.wait(5)
        return record
    monkeypatch.setattr(gmail_gate, "_read_approval", paused)
    first_result = []
    first = threading.Thread(target=lambda: first_result.append(_try_open("one", tmp_path)), name="first")
    first.start()
    assert read.wait(5)
    with ThreadPoolExecutor(max_workers=1) as pool:
        second = pool.submit(_try_open, "one", tmp_path)
        with pytest.raises(TimeoutError):
            second.result(timeout=0.1)
        proceed.set()
        first.join(5)
        assert not first.is_alive()
        assert second.result(timeout=5) is False
    assert first_result == [True]
    assert len(list(tmp_path.glob("pass-*"))) == 1
def test_manual_close_releases_only_current_session(setup_gate):
    env, _, _ = setup_gate
    command = "ATELES_ALLOW_GMAIL_SEND=1 python3 worker.py"
    assert hook(PRE, env, command).returncode == 0
    retry = hook(PRE, env, command)
    assert retry.returncode == 2 and "--close" in retry.stdout
    folder = gmail_gate.state_dir()
    for inactive in (dict(env, CLAUDE_CODE_SESSION_ID="other"), dict(env, CLAUDE_CODE_SESSION_ID="")):
        assert subprocess.run([sys.executable, str(POST), "--close"], env=inactive).returncode == 0
        assert len(list(folder.glob("approval-*"))) == 1
    assert subprocess.run([sys.executable, str(POST), "--close"], env=env).returncode == 0
    assert not list(folder.glob("approval-*"))
    assert hook(PRE, env, command).returncode == 0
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
    ["gmail", "users", "messages", "list", "--page-all"], ["gmail", "users", "messages", "list", "--page-limit", "3"],
    ["gmail", "+triage", "--max", "5", "--query", "x", "--labels"], ["gmail", "+read", "--id", "1", "--headers", "--html"],
    ["gmail", "users", "messages", "attachments", "get", "--output", "f"], ["gmail", "users", "messages", "attachments", "get", "-o", "f"],
    ["gmail", "users", "drafts", "create", "--upload", "f"], ["gmail", "users", "drafts", "create", "--raw", "f"], ["gmail", "+watch", "--project", "p"],
    ["gmail", "+send", "--html", "--dry-run"], ["gmail:v1", "users", "messages", "list", "--page-all"], ["gmail", "users", "drafts", "create", "--mystery", "value"],
])
def test_read_table(setup_gate, args):
    env, _, _ = setup_gate
    assert not gmail_gate.is_gated_call(args)
    assert call(env, args).returncode == 0
@pytest.mark.parametrize("args", [
    ["gmail:v1", "users", "messages", "send"], ["gmail", "users", "messages", "send", "--body", "--dry-run"], ["gmail", "users", "messages", "send", "--body", "--help"],
    ["gmail", "users", "messages", "send", "--unknown", "--dry-run"], ["gmail", "users", "messages", "send", "--unknown", "--help"],
    ["gmail", "users", "messages", "send", "--mystery", "value"], ["gmail", "users", "drafts", "delete", "--format", "json"],
])
def test_gated_table(setup_gate, args):
    env, _, _ = setup_gate
    assert gmail_gate.is_gated_call(args)
    assert call(env, args).returncode == 2
def test_window_closes_on_success_failure_and_wrong_tool_id(setup_gate):
    env, _, _ = setup_gate
    folder = gmail_gate.state_dir()
    command = "ATELES_ALLOW_GMAIL_SEND=1 python3 worker.py"
    for ending in ("success", "failure"):
        assert hook(PRE, env, command, tool_id=ending).returncode == 0
        assert hook(PRE, env, command, tool_id="next").returncode == 2
        assert hook(POST, env, command, tool_id="other").returncode == 0
        assert list(folder.glob("approval-*"))
        assert hook(POST, env, command, tool_id=ending).returncode == 0
        assert not list(folder.glob("approval-*"))
    assert hook(PRE, env, command, tool_id="old").returncode == 0
    assert hook(POST, env, command).returncode == 0
    assert not list(folder.glob("approval-*"))
    settings = json.loads((ROOT / ".claude/settings.json").read_text())
    assert any("gmail_pass_cleanup.py" in hook["command"] for row in settings["hooks"]["PostToolUseFailure"]
               for hook in row["hooks"])
@pytest.mark.parametrize("command, background, ambient, advice", [
    ("ATELES_ALLOW_GMAIL_SEND=1 python3 w.py && ATELES_ALLOW_GMAIL_SEND=1 python3 x.py", False, None, "one approval per command"),
    ("ATELES_ALLOW_GMAIL_SEND=1 python3 w.py && echo ATELES_ALLOW_GMAIL_SEND", False, None, "one approval per command"),
    ("ATELES_ALLOW_GMAIL_SEND=1 python3 w.py --body 'ATELES_ALLOW_GMAIL_SEND'", False, None, "one approval per command"),
    ("export ATELES_ALLOW_GMAIL_SEND=1 && ATELES_ALLOW_GMAIL_SEND=1 python3 w.py", False, None, "one approval per command"),
    ("ATELES_ALLOW_GMAIL_SEND=1 python3 w.py", True, None, "foreground"), ("ATELES_ALLOW_GMAIL_SEND=1 python3 w.py & echo x", False, None, "foreground"),
    ("python3 other.py & ATELES_ALLOW_GMAIL_SEND=1 python3 w.py", False, None, "foreground"), ("ATELES_ALLOW_GMAIL_SEND=1 python3 w.py", False, "", "remove the exported variable"),
])
def test_approval_command_restrictions(setup_gate, command, background, ambient, advice):
    env, _, _ = setup_gate
    if ambient is not None:
        env = dict(env, ATELES_ALLOW_GMAIL_SEND=ambient)
    result = hook(PRE, env, command, background=background)
    assert result.returncode == 2 and advice in result.stdout
    assert not list(gmail_gate.state_dir().glob("approval-*"))
@pytest.mark.parametrize("suffix", [" 2>&1", " && echo x", " &> log", " --body 'a & b'"])
def test_foreground_shell_ampersands_are_allowed(setup_gate, suffix):
    env, _, _ = setup_gate
    assert hook(PRE, env, "ATELES_ALLOW_GMAIL_SEND=1 python3 w.py" + suffix).returncode == 0
    assert call(approved(env)).returncode == 0
@pytest.mark.parametrize("command", [
    "(ATELES_ALLOW_GMAIL_SEND=1 python3 w.py)", "if true; then ATELES_ALLOW_GMAIL_SEND=1 python3 w.py; fi", "X=1 ATELES_ALLOW_GMAIL_SEND=1 python3 w.py", "time ATELES_ALLOW_GMAIL_SEND=1 python3 w.py",
])
def test_one_pass_for_approved_command(setup_gate, command):
    env, _, _ = setup_gate
    assert hook(PRE, env, command).returncode == 0
    assert len(list(gmail_gate.state_dir().glob("pass-*"))) == 1
    assert call(approved(env)).returncode == 0
    assert call(env).returncode == 2
@pytest.mark.parametrize("body, before, after", [
    ("'a; b && c'", "", ""), ('"line one\nit\'s; line two | done"', "", ""), ('"$(cat f.html)"', "", ""), ("'<p>a &amp; b</p>\n<p>c</p>'", "", ""),
    ('"5 o\'clock # not a comment\nnext"', "", ""), (r"$'it\'s\nfine; ok'", "", ""), ("\"$(cat <<'EOF'\nit's; fine\nEOF\n)\"", "", ""),
    ('"it\'s; fine"', "cat > f.html <<'EOF'\n<p>it's; fine</p>\nEOF\n", ""), ("'a; b'", "", " | jq .id"), ("'a; b'", "", " 2>&1 && echo ok"),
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
