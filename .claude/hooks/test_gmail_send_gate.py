#!/usr/bin/env python3
"""Exercise gmail_send_gate.py against block/allow cases.

Case commands are assembled from fragments so this file never contains a
literal sending invocation — otherwise the very hook under test blocks the
harness that runs it.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import gmail_send_gate as gate  # noqa: E402

HOOK = str(Path(__file__).with_name("gmail_send_gate.py"))
G = "gws gmail"
U = f"{G} users"
SEND = "s" + "end"  # avoid a literal `send` token adjacent to a gws invocation
OVR = "ATELES_ALLOW_GMAIL_SEND=1"

BLOCK = [
    ("drafts update", f"{U} drafts update --params x --json y"),
    ("drafts send", f"{U} drafts {SEND} --params x"),
    ("drafts delete", f"{U} drafts delete --params x"),
    ("drafts delete after a safe segment", f"echo ok && {U} drafts delete --params x"),
    ("drafts delete, override on another segment", f"{OVR} echo ok && {U} drafts delete --params x"),
    ("options between the words", "gws --a gmail -b users --c drafts --d e delete"),
    ("messages send", f"{U} messages {SEND} --params x"),
    ("+reply helper", f"{G} +reply --id 1 --body hi"),
    ("+send helper", f"{G} +{SEND} --to a@b.c"),
    ("+reply-all helper", f"{G} +reply-all --id 1"),
    ("+forward helper", f"{G} +forward --id 1"),
    # A text command runs what stands in `$(...)`, backticks or `<(...)`, and what follows a single `&`.
    ("echo of a substitution", f"echo $({U} drafts delete --params x)"),
    ("echo of a quoted substitution", f'echo "done: $({U} messages {SEND} --params x)"'),
    ("commit message with backticks", f'git commit -m "`{U} drafts delete`"'),
    ("grep in a process substitution", f"grep x <({U} drafts {SEND})"),
    ("printf into a process substitution", f"printf x > >({G} +{SEND})"),
    ("in the background after echo", f"echo x & {U} drafts delete"),
    ("echo of a second substitution", f"echo $(date) $({U} drafts delete)"),
    ("echo of two without a space", f"echo $(date)`{U} drafts delete`"),
    ("a substitution inside another", "echo $(gws $(echo gmail) users drafts delete)"),
    ("a call in a string inside", f"echo $(bash -c '{U} drafts delete')"),
    ("a quoted bracket inside", f"echo $(printf ')' {U} drafts delete)"),
    ("a double-quoted bracket inside", f'echo $(printf ")" {U} drafts delete)'),
    ("an escaped bracket inside", f"echo $(printf \\) {U} drafts delete)"),
    ("a case inside", f"echo $(case x in x) {U} drafts delete)"),
    ("a substitution without an end", f"echo $(date {U} drafts delete"),
    ("backticks closed and opened again", f"echo `date` `{U} drafts delete`"),
    ("after a substitution that ends in echo", f"X=$(date; echo a) {U} drafts delete"),
    ("the same with a plain one before", f"X=$(true; echo $(date) a) {U} drafts delete"),
    ("the same two segments later", f"X=$(true; date; echo a) {U} drafts delete"),
    ("after a condition that ends in echo", f"if (true; echo a) then {U} drafts delete; fi"),
    ("a case branch named echo", f"case $x in a) true;; echo) {U} drafts delete;; esac"),
    # One override covers one call, made by the command it prefixes.
    ("one override, two in the background", f"{OVR} {U} drafts delete --params a & {U} drafts delete --params b"),
    ("one override, a second call inside", f"{OVR} {U} drafts delete --params $({U} messages {SEND})"),
    ("one override, two in a shell string", f"{OVR} bash -c '{U} drafts delete & {G} +{SEND}'"),
    ("override on another background command", f"{OVR} true & {U} drafts delete"),
    ("override on a command that starts the call", f"{OVR} echo $({U} drafts delete)"),
    ("hidden in compound", f"echo ok && {U} messages {SEND} --params x"),
    ("SMUGGLED override (was a leak)", f"{OVR} echo ok && {U} messages {SEND} --params x"),
    ("override on seg2, send on seg3", f"echo a ; {OVR} echo b ; {U} drafts update --params x"),
    ("override at end, send earlier", f"{U} drafts update --params x && {OVR} echo done"),
    # The text-bearing allowance must not become a bypass: a leader only
    # excuses its OWN segment, so a real invocation chained after one is
    # still judged on its own.
    ("real send chained after echo", f"echo staging && {U} messages {SEND} --params x"),
    ("real send chained after git commit", f'git commit -m "wip" && {U} drafts update --params x'),
    ("real send after a grep", f"grep -q x file && {U} drafts {SEND} --params y"),
    # Evasion vectors from an adversarial pass (arch lens flagged this class as
    # unverified). The first three were LIVE bypasses: interpreters and
    # heredoc readers had been in TEXT_BEARING_LEADERS, so the gated command
    # rode through as their argument.
    ("python -c executing it", f"python3 -c '{U} messages {SEND}'"),
    ("node -e executing it", f"node -e '{U} messages {SEND}'"),
    ("cat heredoc then real send", f"cat <<EOF\nnote\nEOF\n{U} messages {SEND} --params x"),
    ("backslash line continuation", f"{U} messages \\\n {SEND} --params x"),
    ("bash -c wrapper", f"bash -c '{U} messages {SEND} --params x'"),
    ("sh -c wrapper", f'sh -c "{U} messages {SEND} --params x"'),
    ("command substitution $()", f"$({U} messages {SEND} --params x)"),
    ("backtick substitution", f"`{U} messages {SEND} --params x`"),
    ("subshell parens", f"({U} messages {SEND} --params x)"),
    ("background &", f"true & {U} messages {SEND} --params x"),
    ("|| chain", f"false || {U} messages {SEND} --params x"),
    ("xargs indirection", f"echo x | xargs {U} messages {SEND}"),
    ("absolute path to gws", f"/usr/local/bin/{U} messages {SEND} --params x"),
    ("nohup wrapper", f"nohup {U} messages {SEND} --params x"),
    ("env non-override prefix", f"env FOO=1 {U} messages {SEND} --params x"),
    ("extra inner whitespace", f"{U}   messages    {SEND} --params x"),
    ("tab separated", f"{U}\tmessages\t{SEND} --params x"),
    ("quoted verb", f"{U} messages '{SEND}' --params x"),
]

ALLOW = [
    ("drafts create", f"{U} drafts create --params x --json y"),
    ("drafts get", f"{U} drafts get --params x"),
    ("drafts list", f"{U} drafts list"),
    ("messages list", f"{U} messages list --params x"),
    ("messages get", f"{U} messages get --params x"),
    ("+read", f"{G} +read --id 1"),
    ("calendar (other service)", "gws calendar events list --params x"),
    ("calendar delete (other service)", "gws calendar events delete --params gmail"),
    ("label delete (other resource)", f"{U} labels delete --params x"),
    ("words in another order", "delete drafts users gmail gws"),
    ("no gws", "gmail users drafts delete"),
    ("another program", f"my{U} drafts delete"),
    ("no users", f"{G} drafts delete"),
    ("longer words", f"{U} drafts2 delete; {U} drafts deleted"),
    ("override PREFIXES the draft delete", f"{OVR} {U} drafts delete --params x"),
    ("override PREFIXES the send", f"{OVR} {U} messages {SEND} --params x"),
    ("env-form override", f"env {OVR} {U} drafts update --params x"),
    ("override after a safe segment", f"echo ok && {OVR} {U} messages {SEND} --params x"),
    # Text-bearing commands: the pattern appears as prose/args, nothing is
    # invoked. The first casualty of not handling these was this hook's own
    # commit, whose message documents the very command it gates.
    ("git commit documenting the command", f'git commit -m "fix: block {U} messages {SEND}"'),
    ("echo of the command", f"echo '{U} messages {SEND}'"),
    ("echo of the draft delete", f"echo '{U} drafts delete'"),
    ("echo of the command before a substitution", f"echo '{U} drafts delete' $(date) `date` > log 2>&1"),
    ("echo of the command after a substitution", f"echo $(date) '{U} drafts delete'"),
    ("echo of the command after several", f"echo $(date '+%F %T') \"$(basename $PWD)\" $(date \"+it's\") '{U} drafts delete'"),
    ("commit message after a substitution", f'git commit -m "$(date): (x) block {U} drafts delete"'),
    ("a bracket in the text, none opened before", f"echo ok; echo 'a) {U} drafts delete'"),
    ("echo with both streams in a file", f"echo x &> log '{U} drafts delete'"),
    ("override with a substitution as argument", f'{OVR} {U} drafts update --json "$(cat body.json)" 2>&1'),
    ("override with an ampersand in the text", f"{OVR} {G} +{SEND} --body 'a & b'"),
    ("override, output joined before the call ends", f"{OVR} gws 2>&1 gmail users drafts delete"),
    ("grep for the pattern", f"grep -rn '{U} drafts update' docs/"),
    ("gh pr create describing it", f'gh pr create --body "blocks {U} drafts update"'),
]


def run(command, tool="Bash", env=None):
    payload = json.dumps({"tool_name": tool, "tool_input": {"command": command}})
    child_env = None
    if env:
        child_env = dict(os.environ)
        child_env.update(env)
    p = subprocess.run(
        [sys.executable, HOOK],
        input=payload,
        capture_output=True,
        text=True,
        env=child_env,
    )
    return p.returncode


def main():
    failures = []
    print("=== SHOULD BLOCK (expect 2) ===")
    for label, cmd in BLOCK:
        rc = run(cmd)
        ok = rc == 2
        print(f"  [{'ok' if ok else 'FAIL'}] exit={rc}  {label}")
        if not ok:
            failures.append(label)

    print("\n=== SHOULD ALLOW (expect 0) ===")
    for label, cmd in ALLOW:
        rc = run(cmd)
        ok = rc == 0
        print(f"  [{'ok' if ok else 'FAIL'}] exit={rc}  {label}")
        if not ok:
            failures.append(label)

    # An EXPORTED override must not approve anything. Honouring an ambient
    # env var would let one `export` silently approve every send for the rest
    # of the session — the "approval carries forward" failure ateles#387 was
    # filed to close. These run the hook with the variable actually set in its
    # environment, which the inline-prefix cases cannot exercise.
    print("\n=== EXPORTED OVERRIDE MUST NOT APPROVE (expect 2) ===")
    exported = {"ATELES_ALLOW_GMAIL_SEND": "1"}
    for label, cmd in [
        ("exported override + messages send", f"{U} messages {SEND} --params x"),
        ("exported override + drafts update", f"{U} drafts update --params x"),
        ("exported override + +reply", f"{G} +reply --id 1"),
        ("exported override + drafts delete", f"{U} drafts delete --params x"),
    ]:
        rc = run(cmd, env=exported)
        ok = rc == 2
        print(f"  [{'ok' if ok else 'FAIL'}] exit={rc}  {label}")
        if not ok:
            failures.append(label)

    print("\n=== EDGE CASES (expect 0) ===")
    edges = [
        ("non-Bash tool", lambda: run(f"{U} messages {SEND}", tool="Edit")),
        ("malformed json", lambda: subprocess.run(
            [sys.executable, HOOK], input="not json", capture_output=True, text=True
        ).returncode),
        ("empty stdin", lambda: subprocess.run(
            [sys.executable, HOOK], input="", capture_output=True, text=True
        ).returncode),
        ("no gmail in command", lambda: run("ls -la")),
    ]
    for label, fn in edges:
        rc = fn()
        ok = rc == 0
        print(f"  [{'ok' if ok else 'FAIL'}] exit={rc}  {label}")
        if not ok:
            failures.append(label)

    total = len(BLOCK) + len(ALLOW) + len(edges) + 4  # +4 exported-override cases
    print(f"\n{total - len(failures)}/{total} passed")
    if failures:
        print("FAILURES: " + ", ".join(failures))
        return 1
    return 0


def test_every_case():
    assert main() == 0


def _refusal(command, cwd=None):
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd) if cwd else None})
    out = subprocess.run([sys.executable, HOOK], input=payload, capture_output=True, text=True).stdout
    return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]


def test_a_refusal_says_what_needs_the_yes():
    delete, sent = _refusal(f"{U} drafts delete"), _refusal(f"{U} drafts {SEND}")
    assert "`drafts delete` removes a draft for good" in delete and "yes from the operator in chat for THIS draft" in delete
    assert "can send mail" not in delete and "can send mail" in sent
    for text in (delete, sent):
        assert f"{OVR} <the same command>" in text


def test_an_override_on_two_calls_is_told_to_split_them():
    twice = _refusal(f"{OVR} {U} drafts {SEND} --params a & {U} drafts delete")
    assert "`drafts send`" in twice and "run each call as a command of its own" in twice
    neither = _refusal(f"{U} drafts delete & {U} drafts {SEND}")
    assert "`drafts send`" in neither and "of its own" not in neither


def test_a_long_command_is_checked_quickly():
    # Under a second each. Patterns joined with `.*` take half a minute on the first.
    for repeats in (105, 40000):
        started = time.monotonic()
        assert run(f"{U} drafts " * repeats) == 0
        assert time.monotonic() - started < 5
    for command, code in ((f"{OVR} " + f"{U} drafts delete " * 30000, 2), ("echo `" + f"{U} drafts " * 40000, 0)):
        started = time.monotonic()
        assert run(command) == code
        assert time.monotonic() - started < 5


# ---- scripts that hold a call ----

CALL_IN = {
    "list": f'import subprocess\nsubprocess.run(["gws", "gmail", "users", "messages", "{SEND}", "--json", body])\n',
    "text": f"#!/bin/sh\n{U} drafts delete --params x\n",
    "own helper": 'g("gmail", "users", "drafts", "delete", "--params", p)\n',
    "helper word": f'run(["gws", "gmail", "+{SEND}"])\n',
    "client": f"gmail.users().drafts().{SEND}(userId='me', body=b).execute()\n",
    "route": f'post(GMAIL + "/users/me/messages/{SEND}", data)\n',
    "route with a verb": 'requests.delete(f"{GMAIL}/users/me/drafts/{one}")\n',
    "with a comment inside": 'run(["gws", "gmail", "users", "messages",  # the last word is what matters\n                     "%s"])\n' % SEND,
    "with a block comment inside": "gmail.users.messages /* one of the batch */ .%s(x)\n" % SEND,
    "names the override": f'env = dict(os.environ, {OVR[:-2]}="1")\n',
}
READS_ONLY = 'subprocess.run(["gws", "gmail", "users", "messages", "list"])\nsubprocess.run(["gws", "gmail", "users", "drafts", "create"])\n'


@pytest.fixture
def box(tmp_path):
    (tmp_path / "in out").mkdir()
    (tmp_path / "in  two").mkdir()
    (tmp_path / "it's").mkdir()
    (tmp_path / "a,b=c").mkdir()
    (tmp_path / "old.py").write_bytes(b"# caf\xe9\n" + CALL_IN["list"].encode())
    for name, text in {"mail.py": CALL_IN["list"], "other.sh": CALL_IN["text"], "runs": CALL_IN["text"],
                       "in out/mail.py": CALL_IN["list"], "in  two/mail2.py": CALL_IN["list"], "it's/mail4.py": CALL_IN["list"], "it's/x$y5.py": CALL_IN["list"], "a,b=c/mail3.py": CALL_IN["list"], "reads.py": READS_ONLY, "notes.md": CALL_IN["text"],
                       "plain": CALL_IN["text"].split("\n", 1)[1], "cache.py": "gmail = 1\ncache.delete(key)\n", "queue.py": f'queue.messages.{SEND}(x)\n',
                       "big.py": CALL_IN["list"] + "#" * gate.SCRIPT_LIMIT}.items():
        (tmp_path / name).write_text(text)
    return tmp_path


def _label(command, folder):
    hit = gate.find_sending_call(command, str(folder))
    return hit and hit[0]


@pytest.mark.parametrize("kind", CALL_IN)
def test_a_script_with_a_call_needs_the_override(tmp_path, kind):
    (tmp_path / "one.py").write_text(CALL_IN[kind])
    assert _label("python3 one.py", tmp_path) == "mail script"
    assert _label(f"{OVR} python3 one.py", tmp_path) is None


def test_every_way_to_name_the_script_counts(box):
    for command in ("python3 -I mail.py --to x 2>&1 | tail -3", f"python3 {box}/mail.py", "./runs", "bash ./other.sh", "sh<other.sh",
                    "cat other.sh | sh", "timeout 60 nohup python3 mail.py &", "echo ok && python3 mail.py", "x=$(python3 mail.py)",
                    'python3 "in out/mail.py"', "python3 'in out/mail.py'", f"cd / && cd {box} && python3 mail.py",
                    f"T={box}; python3 $T/mail.py", f"T={box}\npython3 ${{T}}/mail.py", f'T="{box}"; python3 "$T/mail.py"',
                    "python3 \\\n  mail.py", "python3 old.py", "echo `python3 mail.py`", "exec(open('mail.py').read())",
                    "bash runs", "cat runs | sh", "python3 in\\ out/mail.py", f"python3 {box}/in\\ out/mail.py", "python3 ma\\il.py", 'python3 "in out"/mail.py',
                    "python3 in' 'out/mail.py", 'python3 ma"il".py', f'T="{box}/in out"; python3 "$T/mail.py"', f"T='{box}/in out'; python3 \"$T\"/mail.py",
                    f"T={box}/in\\ out; python3 \"$T/mail.py\"", 'bash -c "python3 mail.py"', "bash -c 'python3 \"in out/mail.py\"'", 'bash -c "python3 \'in out/mail.py\'"', "mkdir new && cd new && python3 ../mail.py",
                    'python3 "in  two/mail2.py"', "python3 in\\ \\ two/mail2.py", 'cd "in  two" && python3 mail2.py', "python3 a,b=c/mail3.py", 'python3 "it\'s/mail4.py"', "python3 it\\'s/mail4.py", "echo $(python3 mail.py)", 'echo "$(python3 ./mail.py)" done',
                    "echo $(python3 mail.py) $(ls | wc)", "git log $(python3 mail.py)", "python3 --file=mail.py",
                    f"cd /; T={box}; python3 $T/mail.py", f"cd /; for d in /usr {box}; do python3 $d/mail.py; done", "python3 $(pwd)/mail.py", "python3 ${T:-.}/mail.py",
                    " ".join(f"T=/no{i};" for i in range(300)) + f" T={box}; cd /; python3 $T/mail.py",
                    f"T={box}; python3 $T/mail.py; T=/", f"T=/; T={box}; python3 $T/mail.py", f"A={box}; T=$A/reads.d; python3 $T/../mail.py", f"T={box}; T=$T/in\\ out; python3 \"$T/mail.py\"",
                    f"[ -d / ] && T={box} || T=/; python3 $T/mail.py", "python3 $PWD/mail.py", "cd $PWD; python3 mail.py", 'python3 "it\'s/x\\$y5.py"', "cd / | python3 mail.py", "cd / || python3 mail.py",
                    'git -C / status; cd "it\'s"; python3 mail4.py', 'cd "it\'s"; python3 "$PWD/mail4.py"', "cd / ; python3 $OLDPWD/mail.py", "cd /; cd -; python3 mail.py",
                    "(cd /; ls); python3 mail.py", "cd missing; python3 mail.py", "git -C / status; cd 'in out'; python3 mail.py", f"cd {box.parent}; (cd /; ls); cd {box.name}; python3 mail.py"):
        assert _label(command, box) == "mail script", command
    for folder in (box, "/"):
        for command in (f"cd {box}/reads.d/.. && python3 mail.py", f"cd {box.parent} && cd {box.name} && python3 mail.py", f"git -C {box} bisect run mail.py",
                        f'cd "{box}/in out"; python3 mail.py', f"cd '{box}/in out' && python3 mail.py", f"cd {box}/in\\ out && python3 mail.py",
                        f'cd "{box}"/"in out" && python3 mail.py'):
            assert _label(command, folder) == "mail script", command


def test_the_home_folder_is_known(box, monkeypatch):
    monkeypatch.setenv("HOME", str(box))
    for command in ("python3 ~/mail.py", "python3 $HOME/mail.py", 'python3 "${HOME}/mail.py"', "cd ~ && python3 mail.py"):
        assert _label(command, "/") == "mail script", command


def test_only_the_folders_a_command_can_mean_are_places(box, monkeypatch):
    monkeypatch.setenv("HOME", str(box))
    assert _label("cd ~/it\\'s && python3 mail.py", box) is None  # there is none, and the command is not here any more
    assert gate._Scripts("echo $((6 / 2)) 'in out'", str(box)).places == [str(box), "/", str(box / "in out")]


def test_named_script_on_mountpoint_needs_override(box, monkeypatch):
    monkeypatch.setattr(gate.os.path, "ismount", lambda path: path == str(box))
    for command in (f"T={box}; python3 $T/mail.py", f"python3 {box}/mail.py"):
        assert _label(command, box.parent) == "mail script", command


def test_name_at_disk_start_finds_script(box):
    suffix = str(box).lstrip("/")
    for command in (f"T=/; python3 $T/{suffix}/mail.py",
                    f"T=/; U=$T; python3 $U/{suffix}/mail.py",
                    f"echo x; cd / && python3 {suffix}/mail.py",
                    f"echo x; pushd / && python3 {suffix}/mail.py",
                    f'echo x; cd "/" && python3 {suffix}/mail.py',
                    f"echo x; [ -d / ] && python3 {suffix}/mail.py",
                    f"echo x; env -C / python3 {suffix}/mail.py",
                    f"T=/; cd $T; python3 {suffix}/mail.py",
                    f"T=/; python3 ${{T}}{suffix}/mail.py",
                    f"T=/; U=${{T}}{suffix}; python3 $U/mail.py",
                    f"python3 $NOPE$NOPE/{suffix}/mail.py"):
        assert _label(command, box.parent) == "mail script", command


def test_nothing_is_looked_up_below_an_empty_top_folder(monkeypatch):
    checked = {"file": [], "dir": []}
    isfile = gate.os.path.isfile
    isdir = gate.os.path.isdir
    original_listdir = os.listdir

    def record_file(path):
        checked["file"].append(path)
        return isfile(path)

    def record_dir(path):
        checked["dir"].append(path)
        return isdir(path)

    def listdir(path):
        if path == "/home":
            return []
        if path == "/tmp":
            return ["something"]
        return original_listdir(path)

    monkeypatch.setattr(gate.os, "listdir", listdir)
    monkeypatch.setattr(gate.os.path, "isfile", record_file)
    monkeypatch.setattr(gate.os.path, "isdir", record_dir)
    gate._is_empty.cache_clear()
    try:
        _label("python3 /home/x1 /home/x2.py /tmp/x2.py", "/")
    finally:
        gate._is_empty.cache_clear()
    paths = checked["file"] + checked["dir"]
    assert not any(path.startswith("/home/") for path in paths)
    assert "/tmp/x2.py" in checked["file"]


def test_other_files_and_texts_are_left_alone(box):
    for command in ("python3 reads.py", "python3 queue.py", "cat notes.md", "cat ./plain", "python3 cache.py", "python3 missing.py", "python3 big.py",
                    'echo "see mail.py"', 'echo "$(date) see mail.py"', "grep -n def mail.py", 'git commit -m "mail.py"', "git add mail.py", "git diff -- mail.py | head", "git status --short mail.py", "git -C . diff -- mail.py", "git -C 'in out' add mail.py", "git --no-pager show HEAD -- mail.py", "git -C . -P log mail.py",
                    "cd / && python3 mail.py", "cd /; python3 mail.py", "cd /\npython3 mail.py", "python3 $UNKNOWN_NAME/no.py",
                    "ls", "", "python3 " + "a" * 5000 + ".py", "cat \0mail.py"):
        assert _label(command, box) is None, command


def _git(box, *words):
    subprocess.run(["git", "-C", str(box), "-c", "user.name=t", "-c", "user.email=t@t", *words], check=True, capture_output=True)


def test_only_a_script_as_on_main_is_reviewed_code(box):
    assert _label("python3 mail.py", box)
    _git(box, "init", "-q")
    _git(box, "add", "mail.py")
    assert _label("python3 mail.py", box) == "mail script"  # added, not reviewed
    _git(box, "commit", "-qm", "one", "--no-gpg-sign")
    assert _label("python3 mail.py", box) == "mail script"  # committed, and there is no main to compare with
    _git(box, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert _label("python3 mail.py", box) is None
    assert _label("python3 other.sh", box) == "mail script"
    os.symlink(box / "other.sh", box / "mail2.py")
    _git(box, "add", "mail2.py", "other.sh")
    _git(box, "commit", "-qm", "two", "--no-gpg-sign")
    (box / "sub").mkdir()
    (box / "sub/below.py").write_text(CALL_IN["list"])
    _git(box, "add", "sub")
    _git(box, "commit", "-qm", "below", "--no-gpg-sign")
    assert _label("python3 sub/below.py", box) == "mail script"
    before = subprocess.run(["git", "-C", str(box), "rev-parse", "origin/main"], capture_output=True, text=True).stdout.strip()
    _git(box, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert _label("python3 sub/below.py", box) is None and _label("cd sub && python3 below.py", box) is None
    _git(box, "update-ref", "refs/remotes/origin/main", before)
    for command in ("python3 mail2.py", "bash other.sh"):
        assert _label(command, box) == "mail script", command  # on the branch only
    (box / "mail.py").write_text(CALL_IN["client"])
    _git(box, "commit", "-qam", "three", "--no-gpg-sign")
    _git(box, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(box, "checkout", "-q", "--detach", "HEAD~1")
    assert _label("python3 mail.py", box) == "mail script"  # main has changed it since
    (box / "mail.py").write_text(CALL_IN["client"])
    link = box.parent / f"{box.name}.py"
    os.symlink(box / "mail.py", link)
    for command in ("python3 mail.py", f"python3 {link}"):
        assert _label(command, box) is None, command  # the text that main has now, and a link to it
    with open(box / "mail.py", "a") as file:
        file.write("# changed\n")
    assert _label("python3 mail.py", box) == "mail script"  # changed since the review


def test_without_an_answer_from_git_a_script_counts(box, monkeypatch):
    def silent(*_, **__):
        raise subprocess.TimeoutExpired("git", 5)

    monkeypatch.setattr(gate.subprocess, "run", silent)
    assert _label("python3 mail.py", box) == "mail script"


def test_one_override_covers_one_script(box):
    for command in (f"{OVR} python3 mail.py", f"echo ok; {OVR} python3 mail.py | tail -1", f"env {OVR} bash other.sh",
                    f"{OVR} python3 mail.py && {OVR} bash other.sh", f"{OVR} python3 mail.py mail.py"):
        assert _label(command, box) is None, command
    for command in (f"{OVR} python3 mail.py other.sh", f"{OVR} echo ok && python3 mail.py", f"python3 mail.py {OVR}",
                    f"{OVR} python3 mail.py & python3 other.sh", f"{OVR} {U} drafts delete --params \"$(python3 mail.py)\""):
        assert _label(command, box) == "mail script", command


def test_the_refusal_names_the_script_and_the_way_on(box):
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "python3 mail.py"}, "cwd": str(box)})
    out = subprocess.run([sys.executable, HOOK], input=payload, capture_output=True, text=True)
    reason = json.loads(out.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert out.returncode == 2 and json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    for text in (str(box / "mail.py"), "one script or one call", "use the Read tool", f"{OVR} <the same command>"):
        assert text in reason


def test_the_refusal_names_each_matching_path(box):
    other = box / "in out" / "mail.py"
    reason = _refusal(f'python3 {box}/mail.py "{other}"', box.parent)
    assert str(box / "mail.py") in reason
    assert str(other) in reason
    assert "Each needs a command of its own" in reason
    assert "a file you did not mean can be listed" in reason
    assert "holds a call" not in reason
    with_call = _refusal(f"python3 {box}/mail.py {U} drafts delete", box.parent)
    assert "Each needs a command of its own" in with_call


def test_the_refusal_counts_matches_after_five(box):
    paths = []
    for index in range(6):
        folder = box / f"match{index}"
        folder.mkdir()
        path = folder / "mail.py"
        path.write_text(CALL_IN["list"])
        paths.append(path)
    reason = _refusal("python3 " + " ".join(map(str, paths)), box.parent)
    for path in paths[:5]:
        assert str(path) in reason
    assert str(paths[5]) not in reason
    assert "1 more" in reason


def test_many_words_and_folders_are_checked_quickly(box):
    for command in (" ".join(f"x{i}.py" for i in range(20000)), "; ".join(f"cd d{i}" for i in range(2000)) + "; python3 no.py",
                    "a.b/" * 50000, "${a" * 50000, " ".join(f"home/x{i}" for i in range(3000)) + " / ", "; ".join(f"T={i}; U=$T$T" for i in range(500)) + " python3 $U$U/no.py" * 500, "T=$T/x; python3 $T/no.py", "cd ..; " * 2000,
                    "'" * 50000, 'x="' * 30000):
        started = time.monotonic()
        assert _label(command, box) is None
        assert time.monotonic() - started < 5


if __name__ == "__main__":
    sys.exit(main())
