#!/usr/bin/env python3
"""Exercise gmail_send_gate.py against block/allow cases.

Case commands are assembled from fragments so this file never contains a
literal sending invocation — otherwise the very hook under test blocks the
harness that runs it.
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HOOK = str(Path(__file__).resolve().with_name("gmail_send_gate.py"))
G = "gws gmail"
U = f"{G} users"
SEND = "s" + "end"  # avoid a literal `send` token adjacent to a gws invocation
OVR = "ATELES_ALLOW_GMAIL_SEND=1"

BLOCK = [
    ("drafts update", f"{U} drafts update --params x --json y"),
    ("drafts send", f"{U} drafts {SEND} --params x"),
    ("messages send", f"{U} messages {SEND} --params x"),
    ("+reply helper", f"{G} +reply --id 1 --body hi"),
    ("+send helper", f"{G} +{SEND} --to a@b.c"),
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
    ("override PREFIXES the send", f"{OVR} {U} messages {SEND} --params x"),
    ("env-form override", f"env {OVR} {U} drafts update --params x"),
    ("override after a safe segment", f"echo ok && {OVR} {U} messages {SEND} --params x"),
    # Text-bearing commands: the pattern appears as prose/args, nothing is
    # invoked. The first casualty of not handling these was this hook's own
    # commit, whose message documents the very command it gates.
    ("git commit documenting the command", f'git commit -m "fix: block {U} messages {SEND}"'),
    ("echo of the command", f"echo '{U} messages {SEND}'"),
    ("grep for the pattern", f"grep -rn '{U} drafts update' docs/"),
    ("gh pr create describing it", f'gh pr create --body "blocks {U} drafts update"'),
]


def run(command, tool="Bash", env=None, cwd=None):
    payload = json.dumps(
        {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(cwd) if cwd else None}
    )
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
        cwd=cwd,
    )
    return p.returncode


def test_draft_delete_requires_inline_override():
    for command in [f"{U} drafts delete --params x", f"echo ok && {U} drafts delete --params x"]:
        assert run(command) == 2, command
    assert run(f"{OVR} {U} drafts delete --params x") == 0


SCRIPT_INDICATORS = [
    f"subprocess.run('{U} messages {SEND}', shell=True)",
    f"subprocess.run('{U} drafts delete', shell=True)",
    "requests.delete('https://gmail.googleapis.com/gmail/v1/users/me/drafts/abc')",
    "requests.post('https://gmail.googleapis.com/gmail/v1/users/me/messages/send')",
    "requests.post('https://gmail.googleapis.com/gmail/v1/users/me/drafts/send')",
    "service.users().drafts().delete(userId='me', id='abc')",
    "service.users().drafts().send(userId='me')",
    "service.users().messages().send(userId='me')",
    "client.drafts.delete({id: 'abc'})",
    "client.messages.send({raw: 'abc'})",
]
SCRIPT_RUNNERS = ["python", "python3 -I", "node", "ruby", "perl", "bash", "sh", "zsh", "./"]


def test_script_indicators_are_blocked(tmp_path):
    script = tmp_path / "mail_task"
    for source in SCRIPT_INDICATORS:
        for runner in SCRIPT_RUNNERS:
            script.write_text(f"#!/usr/bin/env python3\n{source}" if runner == "./" else source)
            if runner == "./":
                script.chmod(0o755)
            command = f"./{script.name}" if runner == "./" else f"{runner} {script.name}"
            assert run(command, cwd=tmp_path) == 2, (source, runner)
            assert run(f"{OVR} {command}", cwd=tmp_path) == 0, (source, runner)


def test_safe_scripts_staging_and_compounds(tmp_path):
    script = tmp_path / "read.py"
    script.write_text("service.users().messages().list(userId='me')")
    assert run(f"python3 {script.name}", cwd=tmp_path) == 0
    script.write_text(f"{U} drafts create\n{U} drafts get\n{U} drafts list\n{U} messages list")
    assert run(f"echo ok && python3 {script.name}", cwd=tmp_path) == 0
    script.write_text(f"{U} drafts delete")
    assert run(f"echo ok && python3 {script.name}", cwd=tmp_path) == 2


def test_script_uses_payload_directory(tmp_path):
    (tmp_path / "action.py").write_text("client.messages.send({raw: 'abc'})")
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "python3 action.py"}, "cwd": str(tmp_path)})
    result = subprocess.run(
        [sys.executable, HOOK], input=payload, capture_output=True, text=True, cwd=Path(__file__).parent
    )
    assert result.returncode == 2


def test_missing_script_warns_and_allows(tmp_path):
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "python3 absent.py"}, "cwd": str(tmp_path)})
    result = subprocess.run([sys.executable, HOOK], input=payload, capture_output=True, text=True)
    assert result.returncode == 0
    assert "warning" in result.stderr.lower()


def test_script_symlink_is_followed(tmp_path):
    target = tmp_path / "actual.py"
    target.write_text("client.messages.send({raw: 'abc'})")
    (tmp_path / "link.py").symlink_to(target)
    assert run("python3 link.py", cwd=tmp_path) == 2


def test_argument_lists_and_same_call_only(tmp_path):
    script = tmp_path / "action.py"
    for action in ("drafts update", "drafts delete", f"drafts {SEND}", f"messages {SEND}",
                   f"+{SEND}", "+reply", "+reply-all", "+forward"):
        parts = ["gws", "gmail", *([] if action.startswith("+") else ["users"]), *action.split()]
        for quote, separator in (("'", ", "), ('"', ",\n  ")):
            script.write_text("command = [" + separator.join(quote + word + quote for word in parts) + "]")
            assert run("python3 action.py", cwd=tmp_path) == 2, (action, quote)
    for source in (f"command = ['gws', 'gmail', 'users', 'drafts', 'list']; note = '{SEND}'",
                   "command = ['gws', 'gmail', 'users', 'drafts', 'get']; note = 'delete'",
                   f"{U} drafts list; note = '{SEND}'",
                   f"{U} drafts get; note = 'delete'"):
        script.write_text(source)
        assert run("python3 action.py", cwd=tmp_path) == 0, source
    # A script that names one draft and holds a DELETE anywhere is refused, whichever call it belongs to.
    for source in ("requests.get('https://gmail.googleapis.com/gmail/v1/users/me/drafts/abc'); method = 'DELETE'",
                   "requests.delete('https://example.test/other')\nrequests.get('https://gmail.googleapis.com/gmail/v1/users/me/drafts/abc')"):
        script.write_text(source)
        assert run("python3 action.py", cwd=tmp_path) == 2, source


def test_main_block_cases_and_comment_apostrophe():
    for label, command in BLOCK:
        assert run(command) == 2, label
    assert run(f"echo hi # don't\n{U} drafts {SEND}") == 2
    assert run(f"cat <<EOF\ndon't\nEOF\n{U} drafts {SEND}") == 2


def test_script_runners_and_wrappers(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    script = folder / "action.py"
    script.write_text("#!/usr/bin/env python3\nclient.messages.send({raw: 'abc'})")
    script.chmod(0o755)
    commands = [
        "cd work && python3 action.py", "python3.12 work/action.py",
        "nohup python3 work/action.py", "time python3 work/action.py",
        "timeout 5 python3 work/action.py", "caffeinate python3 work/action.py",
        "uv run python3 work/action.py", "env FOO=1 python3 work/action.py",
        "python3 -W ignore work/action.py", "python3 -X dev work/action.py",
        "work/action.py", str(script), "source work/action.py", ". work/action.py",
    ]
    for command in commands:
        assert run(command, cwd=tmp_path) == 2, command
        approved = command.replace(" && ", f" && {OVR} ") if command.startswith("cd ") else f"{OVR} {command}"
        assert run(approved, cwd=tmp_path) == 0, command


def test_large_script_scan_is_linear(tmp_path):
    script = tmp_path / "action.py"
    for source in ("gws gmail users drafts " * 50000, "print('ordinary')\n" * 60000,
                   (" " * 300 + "#'\n") * 3400, (" " * 300 + "\n") * 3400):
        script.write_text(source[:1024 * 1024])
        started = time.monotonic()
        assert run("python3 action.py", cwd=tmp_path) == 0
        assert time.monotonic() - started < 1.0


def _main_refuses(command):
    # Frozen from main commit 51c27ba65ed88ad4c005d59b33db0cc5ca58ae3f.
    patterns = [
        r"\bgws\b.*\bgmail\b.*\busers\b.*\bdrafts\b.*\bupdate\b",
        r"\bgws\b.*\bgmail\b.*\busers\b.*\bdrafts\b.*\bsend\b",
        r"\bgws\b.*\bgmail\b.*\busers\b.*\bmessages\b.*\bsend\b",
        r"\bgws\b.*\bgmail\b.*\+(send|reply-all|reply|forward)\b",
    ]
    segment_split = re.compile(r"&&|[;\n|]")
    text_leaders = re.compile(r"^(?:git\s+(?:commit|tag|notes)|echo|printf|grep|rg|gh\s+(?:pr|issue|release))\b")
    override = re.compile(r"^(?:env\s+)?ATELES_ALLOW_GMAIL_SEND=1\b")
    for segment in segment_split.split(re.sub(r"\\[ \t]*\n", " ", command)):
        normalized = " ".join(segment.split())
        if not normalized or text_leaders.match(normalized):
            continue
        for pattern in patterns:
            if re.search(pattern, normalized):
                if override.match(normalized):
                    break
                return True
    return False


def test_main_refusals_are_monotonic():
    calls = [
        f"{U} drafts {SEND} --params x",
        f"gws --format json gmail users drafts {SEND} --params x",
        f"gws gmail --format json users drafts {SEND} --params x",
        f"{U} drafts --format json {SEND} --params x",
        f"{U} messages --format json {SEND} --params x",
        f"{U} drafts --params x {SEND}",
        f"{G} --dry-run=false +{SEND}",
        f"{U} drafts \\{SEND}",
        f"{U} drafts $UNSET {SEND}",
        f"{U} drafts --format json update",
    ]
    contexts = [
        lambda call: call,
        lambda call: f"echo a; {call}",
        lambda call: f'echo "$(true; {call})"',
        lambda call: f'echo "$(true && {call})"',
        lambda call: f'echo "$(true | {call})"',
        lambda call: f'echo "$(true\n{call})"',
        lambda call: f'git commit -m "$(true; {call})"',
        lambda call: f"echo it's; {call}",
        lambda call: f"bash -c 'true; {call}'",
        lambda call: f"bash <<EOF\n{call}\nEOF",
        lambda call: f"echo it's; bash <<EOF\n{call}\nEOF",
    ]
    commands = [context(call) for call in calls for context in contexts]
    commands.extend([
        f"sh -s <<EOF\n{U} drafts {SEND}\nEOF",
        f"python3 - <<EOF\n{U} drafts update\nEOF",
        f"cat <<< word\n{U} drafts {SEND}",
        f"{OVR} echo ok && {U} drafts update",
    ])
    for command in commands:
        if _main_refuses(command):
            assert run(command) == 2, command


def test_rest_delete_request_method(tmp_path):
    script = tmp_path / "action.py"
    path = "https://gmail.googleapis.com/gmail/v1/users/me/drafts/synthetic"
    for source in (
        f'urllib.request.Request("{path}", method="DELETE")',
        f'urllib.request.Request(method="DELETE", url="{path}")',
    ):
        script.write_text(source)
        assert run("python3 action.py", cwd=tmp_path) == 2
    script.write_text(f'urllib.request.Request("{path}", method="GET")')
    assert run("python3 action.py", cwd=tmp_path) == 0


def test_command_check_scales_on_long_lines():
    repeated = "gws gmail users drafts "
    for command in (repeated * 105, (repeated * 50000)[:1024 * 1024]):
        started = time.monotonic()
        assert run(command) == 0
        assert time.monotonic() - started < 1.0


def test_helper_calls_in_scripts(tmp_path):
    script = tmp_path / "action.py"
    helper = 'def gws(args):\n    subprocess.run(["gws"] + args)\n'
    calls = [
        f'gws(["gmail", "users", "drafts", "{SEND}"])',
        'gws("gmail", "users", "drafts", "update")',
        'gws("gmail", "users", "drafts", "delete")',
        f'gws("gmail", "users", "messages", "{SEND}")',
        f'gws("gmail", "+{SEND}")',
        'gws("gmail", "+reply")',
    ]
    for call in calls:
        script.write_text(helper + call)
        assert run("python3 action.py", cwd=tmp_path) == 2, call
    script.write_text('# gws("gmail", "users", "drafts", "delete")\nprint("read")')
    assert run("python3 action.py", cwd=tmp_path) == 0


def test_nested_script_launches_and_wrapper_options(tmp_path):
    script = tmp_path / "action.py"
    script.write_text("client.messages.send({raw: 'synthetic'})")
    commands = [
        "(python3 action.py)", "$(python3 action.py)", "`python3 action.py`",
        "if python3 action.py", "then python3 action.py", "do python3 action.py",
        "else python3 action.py", "! python3 action.py", "{ python3 action.py; }",
        "timeout -k 5 60 python3 action.py", "caffeinate -i python3 action.py",
        "env -u NAME python3 action.py", "uv run action.py",
    ]
    for command in commands:
        assert run(command, cwd=tmp_path) == 2, command


def test_docstring_and_print_may_show_the_command(tmp_path):
    script = tmp_path / "action.py"
    script.write_text('"""Type ATELES_ALLOW_GMAIL_SEND=1 before an approved command."""\n'
                      '# gws gmail users drafts delete\n'
                      'print("gws gmail users drafts send or delete")')
    assert run("python3 action.py", cwd=tmp_path) == 0


def test_script_active_text_keeps_executed_calls(tmp_path):
    script = tmp_path / "action.py"
    delete = 'gws("gmail", "users", "drafts", "delete", id="synthetic")'
    shell_delete = f"{U} drafts delete --params synthetic"
    cases = [
        ("print with helper call", f'print("deleted:", {delete})', 2),
        ("print with subprocess", f'print(subprocess.run(["gws", "gmail", "users", "drafts", "delete"]))', 2),
        ("print with popen", f"print(os.popen('{shell_delete}').read())", 2),
        ("multiline print", f'print(\n    "deleted:", {delete}\n)', 2),
        ("single-line triple-quoted shell", f'subprocess.run("""{shell_delete}""", shell=True)', 2),
        ("multiline triple-quoted shell", f'subprocess.run("""\n{shell_delete}\n""", shell=True)', 2),
        ("assigned triple-quoted shell", f'cmd = """{shell_delete}"""\nos.system(cmd)', 2),
        ("print then subprocess", f'print("x"); subprocess.run(["gws", "gmail", "users", "drafts", "delete"])', 2),
        ("between templates", f'a = """template"""\n{delete}\nb = """template"""', 2),
        ("between docstring and template", f'"""documentation"""\n{delete}\nb = """template"""', 2),
        ("unclosed triple quote", f'x = """\n{delete}', 2),
        ("comment quote before call", f'# """\n{delete}\n"""documentation"""', 2),
        ("plain print", f'print("never run {shell_delete}")', 0),
        ("plain f-string print", f'print(f"never run {shell_delete}")', 0),
        ("single-line docstring", f'"""never run {shell_delete}"""', 0),
        ("multiline docstring", f'"""\nnever run {shell_delete}\n"""', 0),
        ("raw function docstring", f'a = """template"""\ndef f():\n    r"""never run {shell_delete}"""', 0),
        ("plain f-string print with a name", f'print(f"never run {shell_delete} {{name}}")', 0),
        ("f-string print with a call", """print(f"deleted {gws('gmail', 'users', 'drafts', 'delete')}")""", 2),
        ("second string is an f-string", """print("a", f"{gws('gmail', 'users', 'drafts', 'delete')}")""", 2),
        ("argument on its own line", f'run(\n"""{shell_delete}"""\n)', 2),
        ("list item on its own line", f'for c in [\n"""{shell_delete}"""\n]:\n    os.system(c)', 2),
        ("joined text on its own line", f'c = (\n"""{shell_delete}"""\n)\nos.system(c)', 2),
        ("quotes inside a string", f"x = 'a\\\n\"\"\"'\n{delete}\n\"\"\"\n\"\"\"", 2),
        ("call after a docstring", f'"""a"""; {delete}', 2),
        ("shell script", f"echo ready\n{shell_delete}", 2),
        ("comment line", f'# never run {shell_delete}', 0),
        ("comment line in a shell text", f'run("""\n# never run {shell_delete}\nls""")', 0),
        ("call after a text that ends on a # line", f'x = """\n# """; {delete}', 2),
        ("comment between the words", 'run(["gws", "gmail",  # a\n    # b\n    "users", "drafts", "delete"])', 2),
    ]
    for label, source, expected in cases:
        script.write_text(source)
        assert run("python3 action.py", cwd=tmp_path) == expected, label


def test_triple_quote_scan_scales_on_large_scripts(tmp_path):
    script = tmp_path / "action.py"
    delete = 'print(gws("gmail", "users", "drafts", "delete", id="synthetic"))'
    for source in ('"""' + "x" * (1024 * 1024 - 100) + '"""', ('"""x\n' * 220000)[:1024 * 1024 - 100]):
        script.write_text(source + "\n" + delete)
        started = time.monotonic()
        assert run("python3 action.py", cwd=tmp_path) == 2
        assert time.monotonic() - started < 2.0


def test_rest_delete_call_shape(tmp_path):
    script = tmp_path / "action.py"
    path = "https://gmail.googleapis.com/gmail/v1/users/me/drafts/synthetic"
    for source in (
        f'requests.delete(\n    "{path}")',
        f'requests.request(\n    method="DELETE",\n    url="{path}")',
    ):
        script.write_text(source)
        assert run("python3 action.py", cwd=tmp_path) == 2, source
    script.write_text(f'requests.get("{path}")')
    assert run("python3 action.py", cwd=tmp_path) == 0


BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
WRITES = [
    # client libraries
    "service.users().drafts().update(userId='me', id=i, body=b)",
    "service.users().drafts().update(...)",
    "service.users().drafts( ).update(id=i)",
    "service.users()\\\n    .drafts()\\\n    .delete(userId='me', id=i)",
    "(gmail.users()\n .drafts()\n .update(userId='me', id=i, body=b))",
    "const g = google.gmail('v1'); g.users.drafts.update({id})",
    # REST, whichever client sends it
    f"requests.put('{BASE}/drafts/' + i, json=b)",
    f"session.delete(f'{BASE}/drafts/{{i}}')",
    f"httpx.request('DELETE', f'{BASE}/drafts/{{i}}')",
    f"url = '{BASE}/drafts/abc'\nclient.put(url, json=b)",
    f"API = '{BASE}'\nrequests.delete(API + '/drafts/' + i)",
    f"API = '{BASE}'\nrequests.post(f'{{API}}/messages/{SEND}', json=b)",
    f"API = '{BASE}/'\nrequests.post(API + 'drafts/{SEND}', json=b)",
    f"fetch(`{BASE}/drafts/${{i}}`, {{method: 'DELETE'}})",
    f"conn.request('PUT', '/gmail/v1/users/me/drafts/abc', b)",
    f"curl -X DELETE {BASE}/drafts/abc",
    f"curl --request=PUT -d @b {BASE}/drafts/abc",
    f"curl -d @b https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/{SEND}",
    # gws with options between the words, or over several lines
    f"gws --format json gmail users drafts {SEND} --params x",
    f"{U} --dry-run=false messages --format json {SEND}",
    f"{U} drafts \\\n  {SEND} --params x",
    f"{G} \\\n  +{SEND} --to a",
    f"run(['gws', '--format', 'json', 'gmail', 'users', 'drafts', '--params', p, '{SEND}'])",
    "gws('gmail', '--format', 'json', 'users', 'drafts', 'delete')",
    f"run(['gws', 'gmail', 'users', 'drafts', '-a', '-b', '1', '-c', '-d', '2', '--e', '--f=3', '-g', '{SEND}'])",
    f"{U} drafts " + "--page x --all " * 50 + SEND,
    f"{U} drafts --params '{{\"userId\": \"me\", \"id\": \"a, b\"}}' {SEND}",
    f"run(['gws', 'gmail', 'users', 'drafts', '--params', json.dumps(dict(a=f(1), b=2)), '{SEND}'])",
    f"run(['gws', 'gmail', 'users', '--params', {{'a': 1, 'b': 2}}, '-x', args[0], f'{{a}} {{b}}', 'messages', '{SEND}'])"
    .replace("args[0], ", "args[0], '--y', "),
    f"os.system(\"gws gmail users drafts --params \\\"$P\\\" {SEND}\")",
    f"gws(['gmail', '--params', p, 'users', 'messages', '{SEND}'])",
]
NO_WRITES = [
    f"requests.get(f'{BASE}/drafts/{{i}}')",
    f"requests.get('{BASE}/drafts'); requests.delete('https://example.test/1')",
    f"requests.post('{BASE}/drafts', json=b)",
    "service.users().drafts().get(userId='me', id=i)",
    "drafts = {}\ndrafts.update(more)\nprint('gmail')",
    "self.drafts.update(more)",
    "requests.delete('https://example.test/drafts/1')",
    f"{U} drafts --format json list; note = '{SEND}'",
    f"x = 1  # {U} drafts delete",
    f"x = 'a'  # {U} drafts delete",
    "run(\n    a,  # not 'gws gmail users drafts delete'\n    b)",
    f"{U} drafts list --params '{{}}' && echo {SEND}",
    f"{U} drafts --params '{{}}' get --note {SEND}",
    f"run(['gws', 'gmail', 'users', 'drafts', '--a', b, 'list']); x = ['{SEND}']",
]


def test_every_client_shape_in_a_script(tmp_path):
    script = tmp_path / "action.py"
    for expected, sources in ((2, WRITES), (0, NO_WRITES)):
        for source in sources:
            script.write_text(source)
            assert run("python3 action.py", cwd=tmp_path) == expected, source


def test_text_that_runs_is_not_a_comment(tmp_path):
    script = tmp_path / "action.sh"
    for source in (
        f"echo 'a # b'; {U} drafts {SEND}",
        f"x='\na # b'; {U} drafts {SEND}",
        f"echo ${{#x}} && {U} drafts {SEND}",
        f"# a comment \\\n{U} drafts {SEND}",
        f"echo a#b; {U} drafts {SEND}",
        f"echo \"a # b\"; {U} drafts {SEND}",
        f"echo a\\ # b; {U} drafts {SEND}",
        f"echo \"$(cat \"a # b\")\"; {U} drafts {SEND}",
        f"echo `cat ' # '`; {U} drafts {SEND}",
        f"x=\"\n# $({U} drafts {SEND})\"",
        f"echo 'it' # don't\n{U} drafts {SEND}",
        f"cat <<EOF\nit's\nEOF\necho ' # '; {U} drafts {SEND}",
        f"echo a ${{x/ #/}}; {U} drafts {SEND}",
        f"echo $'it\\' # '; {U} drafts {SEND}",
        f"echo \"${{x# #}}\" # a; {U} drafts {SEND}",
        f"\"$({U} drafts {SEND})\"",
        f"echo a >#b; {U} drafts {SEND}",
        f"echo \"`cat \" # \"`\"; {U} drafts {SEND}",
        f"echo `ls # a`; {U} drafts {SEND}",
        f"x=$'\n# '; {U} drafts {SEND}",
    ):
        script.write_text(source)
        assert run("bash action.sh", cwd=tmp_path) == 2, source


def test_comments_are_left_out_as_the_language_reads_them(tmp_path):
    call = f"{U} drafts {SEND}"
    tail, line, private = f"echo ready #{call}", f"# don't {call}\nls", f"class A {{\n#send = () => exec('{call}')\n}}"
    for runner, source, expected in (
        ("bash", tail, 0), ("sh", f"ls;# {call}", 0), ("zsh", f"ls &#{call}", 0), ("source", f"ls 'a' \"b\" #{call}", 0), ("bash", line, 0), ("bash", f"x=$(ls 'a') #{call}", 0),
        ("ruby", tail, 2), ("ruby", line, 0), ("perl", tail, 2), ("node", tail, 2), ("node", line, 2), ("node", private, 2), ("python3", tail, 2),
        ("python3", f"x = 1 #{call}", 0), ("", f"#!/bin/bash\n{tail}", 0), ("", f"#!/usr/bin/env node\n{private}", 2),
        ("", f"#!/usr/bin/env python3\nx = 1 #{call}", 0), ("", f"#!/usr/bin/env -S uv run\nx = 1 #{call}", 0), ("", f"#!/usr/bin/ruby\n{tail}", 2),
        *(("bash", text, 0) for text in (
            f"if true; then\n  ls  # {U} drafts delete\nfi",
            f"echo \"ready\" # {U} drafts delete",
            f"echo \"$x\" '#' ${{y}} # don't: {U} drafts delete",
            f"if a; then echo \"b\n# c\"; fi\nls # {U} drafts delete\n  # it's {U} drafts delete",
        )),
    ):
        (tmp_path / "action").write_text(source)
        assert run(f"{runner} ./action", cwd=tmp_path) == expected, (runner, source)
    (tmp_path / "action.py").write_text(f"x = 1 #{call}")
    assert run("uv run action.py", cwd=tmp_path) == 0
    assert run(f"bash -c 'ls #{OVR}'") == 0 and run(f"python3 -c 'print(\"{OVR}\")'") == 0
    assert run(f"bash -c 'echo ready #{call}'", cwd=tmp_path) == 2  # the command check reads this first, as on main


def test_what_a_text_command_runs_is_inspected(tmp_path):
    (tmp_path / "send.py").write_text(f"os.system('{U} drafts {SEND}')")
    (tmp_path / "read.py").write_text(f"os.system('{U} drafts list')")
    note = "$(cat <<'EOF'\ndon't run $(python3 send.py) (or `python3 send.py`)\npython3 send.py & x\nEOF\n)"
    forms = [
        'git commit -m "$({})"', "git commit -m \"`{}`\"", "gh pr create --body \"a 'b' $(echo $({}))\"",
        "gh issue comment 1 --body-file <({})", "grep x <(cat a <({}))", "echo a & {}", "echo a 2>&1 & {}",
        'printf %s "it\'s (a" "$(a "b)" "$({})")"', "echo \\' $({})", 'echo "$(cat <<EOF\nit\'s $({}) "a"\nEOF\n)"',
        "echo x $(cd . && {})", 'curl -d "$({})" x', 'X="$({})"', 'python3 read.py "a $({})"', 'echo "$(' + "echo $(" * 20 + "{}" + ")" * 21 + '"',
    ]
    for form in forms:
        for command, expected in (("python3 send.py", 2), ("python3 read.py", 0), (f"{U} drafts {SEND}", 2),
                                  (f"{OVR} python3 send.py", 2 if "cat a" in form else 0)):
            line = form.replace("{}", command)
            assert run(line, cwd=tmp_path) == expected, line
    assert run(f'{OVR} curl -d "$(python3 send.py)" x', cwd=tmp_path) == 0
    assert run("echo " + "a & " * 5000 + "python3 send.py", cwd=tmp_path) == 2
    assert run("echo " + "$(echo " * 200 + "a" + ")" * 200, cwd=tmp_path) == 2
    for text in ("echo '$(python3 send.py)'", "echo python3 send.py", 'git commit -m "run \\`python3 send.py\\` & wait"',
                 "echo \\$(python3 send.py\\)".replace("(", "\\("), "echo 'a & python3 send.py' &> log",
                 f'git commit -m "{note}"', f'gh pr create --title a --body "{note}"'):
        assert run(text, cwd=tmp_path) == 0, text


def test_every_use_of_the_override_name_is_self_approval(tmp_path):
    script, name = tmp_path / "action.py", OVR[:-2]
    forms = [
        "os.environ['{n}'] = {v}", "env = {{'{n}': {v}}}", "env = {{'{n}':\n    {v}}}", "env.update({n}={v})", "os.environ.update({{'{n}': {v}}})",
        "env = dict(os.environ, {n}={v})", "env = dict(\n    {n}={v},\n)", "env.setdefault('{n}', {v})", "os.putenv('{n}', {v})", "setenv('{n}', {v})",
        "process.env.{n} = {v};", "process.env.{n} =\n  {v}", "const o = {{env: {{{n}: {v}}}}}", "ENV['{n}'] = {v}", "$ENV{{{n}}} = {v};",
        "subprocess.run(['true'], env={{'{n}': {v}}})", "export {n}={v}", "{n}={v} true",
    ]
    # An off value counts as well: what follows it may turn it into an on value.
    values = ("'1'", "'0'", "''", '"false"', "str(1)", "'' || '1'", "'0' or '1'", "'' ?? '1'", "'0'\n  || '1'", "'0' if a else '1'", "'' + 1")
    sources = [(form.format(n=name, v=value), 2) for form in forms for value in values]
    sources += [
        (f"os.environ.__setitem__('{name}', '1')", 2), (f"os.environ |= {{'{name}': '1'}}", 2), (f"env['{name}'] += '1'", 2),
        (f"env = dict([('{name}', '1')])", 2), (f"env = dict(zip(['{name}'], ['1']))", 2), (f"NAME = '{name}'\nenv[NAME] = '1'", 2),
        (f"declare -x {name}=1", 2), (f"printf -v {name} 1", 2),
        (f"read {name} < f", 2), (f"for {name} in 1; do true; done", 2), (f": ${{{name}:=1}}", 2), (f": ${{{name}=1}}", 2),
        (f"{name}+=1", 2), (f"run(['env', '{name}=1', 'x'])", 2), (f"x = 'add {name}=1 before it'", 2), (f"env['{name}'] == '0'", 2),
        (f"echo ${name}", 0), (f"echo ${{{name}:-none}}", 0), (f"unset {name}", 0), (f"os.environ.pop('{name}', None)", 0), (f"env -u {name} true", 0),
        (f"x = os.environ.get('{name}')", 0), (f"x = os.getenv(\"{name}\")", 0), (f"{name}_NOTE = 1", 0), (f"# {OVR}\nprint(\"{name}\")", 0),
    ]
    for source, expected in sources:
        script.write_text(source)
        assert run("python3 action.py", cwd=tmp_path) == expected, source
        assert "'0'" not in source or run(f"{OVR} python3 action.py", cwd=tmp_path) == 2, source
    inline = f"python3 -c 'import os; os.environ[\"{name}\"] = \"1\"'"
    assert run(inline) == 2 and run(f"{OVR} {inline}") == 2


SENDS = "client.messages.send({raw: 1})"
LAUNCHES = [
    # `@` is where the approval goes
    f"@python3 - <<'EOF'\nx = 1\n{SENDS}\nEOF", f"@python3 <<\\EOF\n{SENDS}\nEOF", f"@node <<-X\n{SENDS}\n\tX", f"@bash -s a <<EOF\n{SENDS}\nEOF",
    f"cat <<'EOF' | @python3\n{SENDS}\nEOF", f"@python3 - <<EOF | tee log\n{SENDS}\nEOF", f"cat <<A; @python3 - a 2>/dev/null <<B\nx\nA\n{SENDS}\nB",
    f"cat <<A\n1 <<B\nA\n@python3 - <<C\n{SENDS}\nC", f"cd . && @env A=1 python3.12 - <<EOF\n{SENDS}\nEOF", f"x=$(python3 - <<EOF\n{SENDS}\nEOF\n)", f"@uv run --with a - <<EOF\n{SENDS}\nEOF", f"@. /dev/stdin <<EOF\n{SENDS}\nEOF",
    f'@python3 <<< "{SENDS}"', f"echo a; echo '{SENDS}' | cat | @node", f"printf '%s' '{SENDS}' |& @bash", f"@bash <(echo '{SENDS}')", f"@source <(echo '{SENDS}')",
    "cat send.py | @python3", "@python3 < send.py", "@python3 /dev/stdin <send.py", "@bash <(cat send.py)", '@python3 -c "$(cat send.py)"', "@bash -c '`cat send.py`'",
    f"cat > new.py <<'EOF'\n{SENDS}\nEOF\n@python3 new.py", f"tee new.py <<EOF\n{SENDS}\nEOF\n@python3 ./new.py", f"echo '{SENDS}' > new.py && @python3 new.py",
    f"cat > new <<EOF\n#!/usr/bin/env node\n{SENDS}\nEOF\n@./new", f"echo '{SENDS}' | tee new.py; @python3 new.py",
    "@bash -euo pipefail send.py", "@node -r x send.py", "@perl -I lib send.py", "@python3 -Xdev -- send.py", "2>/dev/null python3 send.py", "@uv run --with a -q send.py",
    f"@bash -lc '{SENDS}'", f"@bash -o pipefail -ec '{SENDS}'", f"@python3 -Ic '{SENDS}'", f"@node -p '{SENDS}'", f"@node -pe '{SENDS}'", f"python3 -c \"{U} messages {SEND}\"", f"@node --eval '{SENDS}'", f"@perl -ne '{SENDS}'",
    f"@node --eval='{SENDS}'", f"@python3 -c'{SENDS}'", "@bash -c 'python3 send.py'", "@sh -c \"bash -c 'cd . && python3 send.py'\"",
]
NO_LAUNCHES = [
    "python3 - <<EOF\nprint(1)\nEOF", f"python3 - <<EOF\n# {SENDS}\nEOF", f"echo '{SENDS}' | python3 read.py", f"python3 read.py <<EOF\n{SENDS}\nEOF", f"echo '{SENDS}' | cat",
    f"git commit -F - <<EOF\n{SENDS}\nEOF", f"cat > a/notes.md <<EOF\n{SENDS}\nEOF\npython3 read.py; cat a/notes.md", f"echo '{SENDS}' > a/notes.md; cat a/notes.md",
    f"echo '{SENDS}'; python3 --version", "python3 - send.py <<EOF\nprint(1)\nEOF", "cat read.py | python3", "python3 < read.py", "bash -euo pipefail -c 'python3 read.py'", "python3 -m send.py",
    f"node <<-X\n1\n\tX\ngit commit -m '{SENDS}'", f"git commit -F - <<A; python3 - <<B\n{SENDS}\nA\nprint(1)\nB", f"cat <<A\n{SENDS}\nA\npython3 --version", f"python3 --version; cat <<A\n{SENDS}\nA",
]


def test_code_is_checked_however_it_reaches_the_interpreter(tmp_path):
    (tmp_path / "send.py").write_text(SENDS)
    (tmp_path / "read.py").write_text("print(1)")
    for command in LAUNCHES:
        assert run(command.replace("@", ""), cwd=tmp_path) == 2, command
        if "@" in command:
            assert run(command.replace("@", OVR + " "), cwd=tmp_path) == 0, command
        name = command.replace(SENDS, f'process.env.{OVR[:-2]} = "0"')
        assert name == command or run(name.replace("@", OVR + " "), cwd=tmp_path) == 2, name
    for command in NO_LAUNCHES:
        assert run(command, cwd=tmp_path) == 0, command
    for number in range(7):
        (tmp_path / f"{number}.py").write_text(f"x = {number}\n" * 170000)
    assert run("python3 0.py; " * 9, cwd=tmp_path) == 0 and run("; ".join(f"python3 {n}.py" for n in range(7)), cwd=tmp_path) == 2


# `@` marks the segment that starts the script. in.py is in work, deep.py in work/sub, h.py in w at home, root.py here.
FOLDER_FORMS = [
    "cd nowhere; @python3 root.py", "cd nowhere || @python3 root.py", "cd nowhere 2>/dev/null\n@python3 root.py", "cd nowhere; @./root.py",
    "cd nowhere; @source root.py", "cd nowhere; @python3 < root.py", "cd nowhere; cat root.py | @python3", "cd nowhere; @bash -c 'python3 root.py'",
    'cd nowhere; @echo "$(python3 root.py)"', "cd empty; cd nowhere; cd ..; @python3 root.py", "(cd work && ls); @python3 root.py",
    "cd work | cat; @python3 root.py", "cd work/ && cd - && @python3 root.py", "pushd work; popd; @python3 root.py", "cd work && cd .. && @python3 root.py",
    "cd work && ls; @python3 in.py", "(cd work && python3 in.py)", "{ cd work; @python3 in.py; }", "if cd work; then python3 in.py; fi",
    "for d in a; do cd work; @python3 in.py; done", "cd -- work && @python3 in.py", "cd -P work && @python3 in.py", "\tcd\t'work' && @python3 in.py",
    "pushd work >/dev/null; @python3 in.py; popd", "builtin cd work && @python3 in.py", "X=1 cd work && @python3 in.py", "D=work; cd $D; @python3 in.py",
    "D='work'; cd \"${D}/sub\" && @python3 deep.py", "cd work; cd sub; @python3 deep.py", "cd work && (cd sub && ls) && @python3 in.py",
    "export D=work; @python3 $D/in.py", "D=work E=$D/sub; @python3 $E/deep.py", "@python3 $PWD/work/in.py", "D=work; @bash -c 'python3 $D/in.py'",
    "@env -C work python3 in.py", "@env -i -u A -C work python3 in.py", "@env --chdir=work python3 in.py", "@uv run --directory work in.py",
    "cd ~/w && @python3 h.py", "cd $HOME/w && @python3 h.py", 'cd "${HOME}/w" && @python3 h.py', "cd && cd w && @python3 h.py", "cd; cd w; @python3 h.py",
    "@python3 ~/w/h.py", "@~/w/h.py", "@python3 < ~/w/h.py",
    "cd ${HOME}/w && @python3 h.py", "cd empty && ls; @python3 < root.py", "cd empty && ls; @bash -c 'python3 root.py'",
    'cd empty && ls; @echo "$(python3 root.py)"',
]


def test_a_script_is_looked_up_in_every_folder_the_command_can_be_in(tmp_path):
    for name in ("work/sub", "empty", "home/w", *(f"many/{n}" for n in range(60))):
        (tmp_path / name).mkdir(parents=True)
    for name in ("root.py", "work/in.py", "work/sub/deep.py", "home/w/h.py"):
        (tmp_path / name).write_text(f"#!/usr/bin/env python3\n{SENDS}")
        (tmp_path / name).chmod(0o755)
    (tmp_path / "ok.py").write_text("print(1)")
    (tmp_path / "work/ok.py").write_text("print(2)")
    env = {"HOME": str(tmp_path / "home")}
    for form in FOLDER_FORMS:
        assert run(form.replace("@", ""), env=env, cwd=tmp_path) == 2, form
        if "@" in form:
            assert run(form.replace("@", OVR + " "), env=env, cwd=tmp_path) == 0, form
    for form in ("cd work; python3 ok.py", "cd nowhere; python3 ok.py", "cd work && python3 none.py", "cd nowhere; cat root.py", "cd ./work", "cd",
                 "cd empty && python3 ./in.py", "D=empty; python3 $D/in.py", "git commit -m 'cd work'; python3 in.py",
                 "cd -; python3 w/h.py", "./cd work; python3 in.py"):
        assert run(form, env=env, cwd=tmp_path) == 0, form
    many = "".join(f"cd {tmp_path}/many/{n}; " for n in range(60))
    assert run(many + "python3 root.py", env=env, cwd=tmp_path) == 2  # the first folder is never dropped
    started = time.monotonic()
    for text in ("env -C a ", "cd many/1; cd ..; ", "A=$A$A; ", 'cd "a '):
        assert run("A=aaaa; " + text * (200000 // len(text)) + "; python3 ok.py", env=env, cwd=tmp_path) == 0, text
    assert time.monotonic() - started < 10


def test_environment_files_are_never_opened(tmp_path):
    (tmp_path / "settings").mkdir()
    for name in ("settings/.env", "settings/prod.env", "settings/.env.local"):
        (tmp_path / name).write_text(f"A='{U} drafts {SEND}'")
    (tmp_path / "link").symlink_to(tmp_path / "settings/.env")
    (tmp_path / "env.sh").write_text(f"{U} drafts {SEND}")
    env = {"HOME": str(tmp_path)}
    for command in ("set -a; source ~/settings/.env; set +a; ls", ". settings/.env", "source $HOME/settings/prod.env && ls", "source settings/.env.local",
                    "cd settings && . ./.env", "source link", "python3 - < settings/.env", "cat settings/.env | bash"):
        assert run(command, env=env, cwd=tmp_path) == 0, command
    assert run("source env.sh", env=env, cwd=tmp_path) == 2


def test_the_refusal_of_a_deletion_speaks_of_the_deletion(tmp_path):
    (tmp_path / "x.sh").write_text(f"{U} drafts delete --params x")
    for command, words, others in ((f"{U} drafts delete --params x", "Deleting a draft for good", "Sending requires"),
                                   ("bash x.sh", "Deleting a draft for good", "Sending requires"),
                                   (f"{U} drafts update --params x", "Sending requires", "Deleting a draft")):
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path)})
        done = subprocess.run([sys.executable, HOOK], input=payload, capture_output=True, text=True)
        said = done.stdout + done.stderr
        assert done.returncode == 2 and words in said and others not in said and f"{OVR} <the same command>" in said, command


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

    total = len(BLOCK) + len(ALLOW) + len(edges) + 3  # +3 exported-override cases
    print(f"\n{total - len(failures)}/{total} passed")
    if failures:
        print("FAILURES: " + ", ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
