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
import tempfile
from pathlib import Path

HOOK = str(Path(__file__).with_name("gmail_send_gate.py"))
G = "gws gmail"
U = f"{G} users"
SEND = "s" + "end"  # avoid a literal `send` token adjacent to a gws invocation
OVR = "ATELES_ALLOW_GMAIL_SEND=1"

BLOCK = [
    ("override decimal", f"ATELES_ALLOW_GMAIL_SEND=1.5 {U} messages {SEND}"),
    ("override suffix", f"ATELES_ALLOW_GMAIL_SEND=1-x {U} messages {SEND}"),
    ("override slash", f"ATELES_ALLOW_GMAIL_SEND=1/x {U} messages {SEND}"),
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
    payload = json.dumps({"tool_name": tool, "session_id": "test", "tool_input": {"command": command}})
    with tempfile.TemporaryDirectory() as home:
        child_env = dict(os.environ, HOME=home)
        child_env.update(env or {})
        p = subprocess.run(
            [sys.executable, HOOK], input=payload, capture_output=True,
            text=True, env=child_env,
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


def _refusal(command):
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    with tempfile.TemporaryDirectory() as home:
        out = subprocess.run([sys.executable, HOOK], input=payload, capture_output=True,
                             text=True, env=dict(os.environ, HOME=home)).stdout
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


def test_text_leaders_do_not_hide_later_calls():
    prefixes = ("# don't\n", "echo done # it's fine\n",
                "git commit -F - <<EOF\ndon't\nEOF\n", "echo $'it\\'s' ; ")
    for prefix in prefixes:
        for _, command in BLOCK:
            assert run(prefix + command) == 2, (prefix, command)
        assert run(prefix + f"{OVR} {U} messages {SEND} --params x") == 0
    assert run(f'{OVR} echo "x\n{U} messages {SEND}') == 2
    assert "command of its own" in _refusal(f'echo "x\n{OVR} {U} messages {SEND}"')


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


if __name__ == "__main__":
    sys.exit(main())
