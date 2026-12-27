"""Exercise the GitHub write guard with a controlled gh identity resolver."""
import json
import os
import subprocess
import sys
import importlib.util
import io
import contextlib
from pathlib import Path

import pytest

HOOK = Path(__file__).with_name("gh_identity_guard.py")
PR_ACTIONS = ("create", "merge", "review", "close", "reopen", "comment", "edit", "ready")
ISSUE_ACTIONS = ("create", "comment", "edit", "close", "reopen", "delete", "transfer", "lock", "unlock", "pin", "unpin")
API_PATHS = (
    "repos/o/r/pulls/4/merge", "repos/o/r/pulls/4/reviews",
    "repos/o/r/pulls/4/comments", "repos/o/r/pulls/4/reviews/8/events",
    "repos/o/r/pulls/4/reviews/8/dismissals", "repos/o/r/issues", "repos/o/r/issues/4",
    "repos/o/r/issues/4/comments",
)
GRAPHQL_MUTATIONS = (
    "mergePullRequest", "addPullRequestReview", "createIssue", "updateIssue",
    "addComment", "closeIssue", "submitPullRequestReview",
    "updatePullRequestReview", "dismissPullRequestReview", "addPullRequestReviewThread",
)


@pytest.fixture
def fake_gh(tmp_path):
    gh = tmp_path / "gh"
    gh.write_text("""#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
if args[:3] == ['auth', 'token', '--user']:
    if args[3] not in ('operator', 'swarm-bot'):
        sys.exit(1)
    print('tok-operator' if args[3] == 'operator' else 'tok-swarm-bot')
elif 'api' in args and 'user' in args:
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')

    if token not in (None, '', 'tok-operator', 'tok-swarm-bot'):
        sys.exit(1)
    print('operator' if token == 'tok-operator' or not token else 'swarm-bot')
else:
    sys.exit(1)
""")
    gh.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "sitecustomize.py").write_text("""import os, socket
def refuse(*args, **kwargs):
    os._exit(47)
socket.create_connection = refuse
socket.socket.connect = refuse
socket.socket.connect_ex = refuse
""")
    (tmp_path / "q.graphql").write_text("query { viewer { login } }")
    (tmp_path / "m.graphql").write_text("mutation { x }")
    return tmp_path


def run(command, fake_gh, *, token=None, github_token=None, operator="operator", tool="Bash", extra_env=None):
    env = os.environ.copy()
    for key in list(env):
        if "NEOTOMA" in key or key.startswith("APIS_"):
            env.pop(key)
    env["HOME"] = str(fake_gh / "home")
    env["CLAUDE_PROJECT_DIR"] = str(fake_gh / "project")
    env["XDG_STATE_HOME"] = str(fake_gh / "project")
    env["PYTHONPATH"] = str(fake_gh)
    env["PATH"] = str(fake_gh) + os.pathsep + env["PATH"]
    env["APIS_OPERATOR_LOGIN"] = operator
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    if token is not None:
        env["GH_TOKEN"] = token
    if github_token is not None:
        env["GITHUB_TOKEN"] = github_token
    env.update(extra_env or {})
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps({"tool_name": tool, "tool_input": {"command": command}}),
        capture_output=True, text=True, env=env,
    )
    return result.returncode, result.stdout


REFUSE_CASES = (
    'gh pr merge 1', '/opt/homebrew/bin/gh pr merge 1',
    'gh -R a/b pr merge 1', 'gh -Ra/b pr merge 1',
    'gh --repo=a/b issue close 1', 'gh --hostname github.com pr close 1',
    'gh pr frobnicate 1', 'for i in 1 2; do gh pr close $i; done',
    'if true; then gh pr merge 1; fi',
    'while read n; do gh issue close $n; done < f',
    '( gh pr merge 1 )', '(gh pr merge 1)', '{ gh pr merge 1; }',
    '! gh pr merge 1', 'x=`gh pr create -t a -b b`',
    'x=$(gh pr create -t a -b b)', 'echo "$(gh pr create -t a -b b)"',
    'echo "$(gh pr view 1\ngh pr merge 1)"',
    'time gh pr merge 1', 'nohup gh pr merge 1',
    'echo 1 | xargs gh pr close', 'echo 1 | xargs -n1 gh pr close',
    'env gh pr merge 1', 'env -u GH_TOKEN gh pr merge 1',
    "eval 'gh pr merge 1'", "bash -c 'gh pr merge 1'",
    "bash -ec 'gh pr merge 1'", 'exec gh pr merge 1',
    'sudo gh pr merge 1', 'true & gh pr merge 1',
    '>/dev/null gh pr merge 1', 'echo "a << b"\ngh pr merge 1',
    'echo $((1 << n))\ngh pr merge 1', 'cat <<< word\ngh pr merge 1',
    "cat > f <<'EOF'\ntext\nEOF\ngh pr merge 1",
    'bash <<EOF\ngh pr merge 1\nEOF',
    'bash -s <<EOF\ngh pr merge 1\nEOF',
    'cat <<EOF | bash\ngh pr merge 1\nEOF',
    "gh pr comment 1 -F - <<'EOF'\nit's fine\nEOF",
    "# don't\ngh pr merge 1", 'gh api -X PATCH repos/a/b/issues/1',
    'gh api repos/a/b/issues/1/comments -f body=x',
    "gh api -H 'Accept: x' -XPUT repos/a/b/pulls/1/merge",
    'gh api --method=POST https://api.github.com/repos/a/b/pulls',
    'gh api -X POST repos/a/b/%70ulls',
    'gh api /repos/{owner}/{repo}/issues -F title=x',
    "gh api -X DELETE 'repos/a/b/issues/1/labels?x=1'",
    "gh api graphql -f query='mutation { x }'",
    'gh api graphql -F query=@{m}', 'gh api graphql -F query=@/nope',
    'gh api graphql --input -', 'gh api graphql -f query="$Q"',
    'GH_TOKEN="$(gh auth token --user operator)" gh pr merge 1',
    "gh pr comment 1 -b 'GH_TOKEN=tok-operator'",
    'GITHUB_TOKEN=tok-swarm-bot GH_TOKEN=tok-operator gh pr merge 1',
    'GH_TOKEN="" gh pr create -t a', 'GH_TOKEN="" gh release create v1',
)

ALLOW_CASES = (
    'gh api -X POST repos/a/b/merges -f base=main',
    'GH_TOKEN="$(gh auth token --user swarm-bot)" gh pr merge 1',
    'T="$(gh auth token --user swarm-bot)"; GH_TOKEN="$T" gh pr merge 1',
    'T=$(gh auth token --user swarm-bot); GH_TOKEN=$T gh pr merge 1',
    'export GH_TOKEN="$(gh auth token --user swarm-bot)"; gh pr merge 1',
    'export GH_TOKEN="$(gh auth token --user swarm-bot)" && gh pr merge 1',
    'export GH_TOKEN="$(gh auth token --user swarm-bot)"; python3 verify.py --expect-login swarm-bot && gh pr edit 1 --body-file f && gh pr view 1 --json body',
    'export GH_TOKEN="$(gh auth token --user swarm-bot)"\ncd x\ngh pr merge 1',
    'T="$(gh auth token --user swarm-bot)"; for p in 1 2; do GH_TOKEN="$T" gh pr close $p; done',
    'T="$(gh auth token --user swarm-bot)"; GH_TOKEN="${T}" gh pr merge 1',
    'GH_TOKEN="$(gh auth token --user swarm-bot)" gh pr comment 1 -b "it\'s done"',
    'GH_TOKEN="$(gh auth token --user swarm-bot)" gh pr comment 1 -F - <<\'EOF\'\nit\'s "fine\nEOF',
    'gh pr view 1', 'for p in 1 2; do gh pr view $p; done',
    "# don't\ngh pr view 1",
    'gh pr list --json number --jq \'.[]|"(\\(.number))"\'',
    'gh api repos/a/b/pulls/1',
    "gh api repos/a/b/issues --paginate -q '.[].title'",
    'gh api -X GET search/issues -f q=x', 'gh pr merge --help',
    "gh api graphql -f query='query { viewer { login } }'",
    'gh api graphql -f query=\'query { field(arg: "mutation") }\'',
    'gh api graphql -F n=5 -f query=\'query($n:Int!){ repository(owner:"a",name:"b"){ pullRequest(number:$n){ id } } }\'',
    'gh api graphql -F query=@{q}',
    'git commit -m "never run gh pr merge 1"',
    "grep -rn 'gh pr merge' .",
    "cat > n.md <<'EOF'\ngh pr merge 1\nEOF",
    "echo bash <<'EOF'\ngh pr merge 1\nEOF",
    "git status # don't", 'gh run list',
)


@pytest.mark.parametrize("command", REFUSE_CASES)
def test_full_table_refuses(command, fake_gh):
    command = command.replace("{m}", str(fake_gh / "m.graphql"))
    assert run(command, fake_gh)[0] == 2


@pytest.mark.parametrize("command", ALLOW_CASES)
def test_full_table_allows(command, fake_gh):
    command = command.replace("{q}", str(fake_gh / "q.graphql"))
    assert run(command, fake_gh)[0] == 0


NESTED_CASES = (
    ('export, then x=$(create)', 'export GH_TOKEN="$(gh auth token --user swarm-bot)"; URL=$(gh pr create -t a -b b); echo $URL', 0),
    ('export, then backticks', 'export GH_TOKEN="$(gh auth token --user swarm-bot)"; URL=`gh pr create -t a -b b`', 0),
    ('export, then echo of $( )', 'export GH_TOKEN="$(gh auth token --user swarm-bot)"; echo "$(gh pr create -t a -b b)"', 0),
    ('inline inside $( )', 'URL=$(GH_TOKEN="$(gh auth token --user swarm-bot)" gh pr create -t a -b b)', 0),
    ('variable, inline inside $( )', 'T="$(gh auth token --user swarm-bot)"; URL=$(GH_TOKEN="$T" gh pr create -t a -b b)', 0),
    ('inline before bash -c', 'GH_TOKEN="$(gh auth token --user swarm-bot)" bash -c \'gh pr merge 1\'', 0),
    ('export before bash -c', 'export GH_TOKEN="$(gh auth token --user swarm-bot)"; bash -c \'gh pr merge 1\'', 0),
    ('export, body from $(cat)', 'export GH_TOKEN="$(gh auth token --user swarm-bot)"; gh pr comment 1 -b "$(cat f)"', 0),
    ('two exports, last is the agent', 'export GH_TOKEN="$(gh auth token --user operator)"; export GH_TOKEN="$(gh auth token --user swarm-bot)"; gh pr merge 1', 0),
    ('subshell export', '( export GH_TOKEN="$(gh auth token --user swarm-bot)"; gh pr merge 1 )', 0),
    ('token view inside, then write', 'export GH_TOKEN="$(gh auth token --user swarm-bot)"; H=$(gh pr view 1 --json headRefOid); gh pr edit 1 --body-file f', 0),
    ('nested read under the operator', 'echo $(gh pr view 1)', 0),
    ('operator export, then x=$(create)', 'export GH_TOKEN="$(gh auth token --user operator)"; URL=$(gh pr create -t a)', 2),
    ('operator outside, agent token named inside', 'export GH_TOKEN="$(gh auth token --user operator)"; x=$(T="$(gh auth token --user swarm-bot)"; gh pr merge 1)', 2),
    ('operator inline before bash -c', 'GH_TOKEN="$(gh auth token --user operator)" bash -c \'gh pr merge 1\'', 2),
    ('operator before bash -c, agent named inside', 'GH_TOKEN="$(gh auth token --user operator)" bash -c \'T=$(gh auth token --user swarm-bot); gh pr merge 1\'', 2),
    ('agent inline on another command', 'GH_TOKEN="$(gh auth token --user swarm-bot)" gh pr view 1; gh pr merge 1', 2),
    ('agent export inside a subshell only', '( export GH_TOKEN="$(gh auth token --user swarm-bot)" ); gh pr merge 1', 2),
    ('agent export inside $( ) only', 'x=$(export GH_TOKEN="$(gh auth token --user swarm-bot)"; gh pr view 1); gh pr merge 1', 2),
    ('two exports, last is the operator', 'export GH_TOKEN="$(gh auth token --user swarm-bot)"; export GH_TOKEN="$(gh auth token --user operator)"; gh pr merge 1', 2),
    ('plain assignment, not exported', 'GH_TOKEN="$(gh auth token --user swarm-bot)"; unset GH_TOKEN; gh pr merge 1', 2),
    ('env -u after export', 'export GH_TOKEN="$(gh auth token --user swarm-bot)"; env -u GH_TOKEN gh pr merge 1', 2),
    ('placeholder typed by hand', 'GH_TOKEN=__GH_TOKEN_SUB_0__ gh pr merge 1', 2),
    ('process substitution', 'cat <(gh pr close 1)', 2),
    ('$( ) in a heredoc body to a file', 'cat > f <<EOF\n$(gh pr close 1)\nEOF', 2),
    ('function body', 'f() { gh pr merge 1; }; f', 2),
    ('case branch', 'case x in x) gh pr merge 1;; esac', 2),
    ('&& after echo', 'echo ok && gh pr merge 1', 2),
    ('|| chain', 'gh pr view 1 || gh pr merge 1', 2),
    ('quoted gh', "'gh' pr merge 1", 2),
    ('command gh', 'command gh pr merge 1', 2),
    ('find -exec', 'find . -name x -exec gh pr close {} \\;', 2),
    ('help as a body', 'gh pr comment 1 -b --help', 2),
    ('long option value before the path', 'gh api --paginate --slurp -X DELETE repos/a/b/issues/comments/1', 2),
    ('body from $(cat heredoc)', 'GH_TOKEN="$(gh auth token --user swarm-bot)" gh pr create -t a --body "$(cat <<\'EOF\'\nIt\'s done (mostly:\n1) one\n2) 5\\" disk\nEOF\n)"', 0),
    ('same, exported', 'export GH_TOKEN="$(gh auth token --user swarm-bot)"\ngh pr create -t a --body "$(cat <<\'EOF\'\nIt\'s 1) `code` and $(x\nEOF\n)"', 0),
    ('same, without a login', 'gh pr create -t a --body "$(cat <<\'EOF\'\nIt\'s 1) one\nEOF\n)"', 2),
    ('body mentions a write, git commit', 'git commit -m "$(cat <<\'EOF\'\nNever run gh pr merge 1) here, it\'s wrong\nEOF\n)"', 0),
    ('write after such a commit', 'git commit -m "$(cat <<\'EOF\'\nIt\'s 1) one\nEOF\n)" && gh pr merge 1', 2),
    ('graphql from $(cat)', 'gh api graphql -f query="$(cat m.graphql)"', 2),
    ('graphql from $(gh ...)', 'gh api graphql -f query="$(gh pr view 1)"', 2),
    ('bash heredoc sets a login for itself only', "bash <<'EOF'\nexport GH_TOKEN=$(gh auth token --user swarm-bot)\nEOF\ngh pr merge 1", 2),
    ('login changed after use in a variable', 'T="$(gh auth token --user operator)"; export GH_TOKEN="$T"; T="$(gh auth token --user swarm-bot)"; gh pr merge 1', 2),
    ('assignment without export', 'GH_TOKEN="$(gh auth token --user swarm-bot)"; gh pr merge 1', 2),
    ('assignment, then export by name', 'GH_TOKEN="$(gh auth token --user swarm-bot)"; export GH_TOKEN; gh pr merge 1', 0),
    ('nested write before the login is set', 'x=$(gh pr create -t a); export GH_TOKEN="$(gh auth token --user swarm-bot)"', 2),
    ('three levels deep', 'x=$(echo $(echo $(gh pr merge 1)))', 2),
    ('five levels deep', 'x=$(echo $(echo $(echo $(echo $(gh pr merge 1)))))', 2),
    ('arithmetic in quotes', 'echo "$((1 + 2))"; gh pr merge 1', 2),
    ('comment with an open substitution', '# see $(\ngh pr view 1', 0),
    ('quoted lines, then a heredoc, then a write', 'git commit -m "one\n\ntwo" && python3 - <<\'EOF\'\nprint(1)\nEOF\ngh pr merge 1', 2),
    ('quoted lines, then a heredoc, then a read', 'git commit -m "one\n\ntwo" && python3 - <<\'EOF\'\nprint("it\'s")\nEOF\ngh pr view 1', 0),
    ('bash script, then a note file', "bash x.sh; cat > f <<'EOF'\nit's a note: gh pr merge 1\nEOF", 0),
    ('note file, then a write', "bash x.sh && cat > f <<'EOF'\nit's a note\nEOF\ngh pr merge 1", 2),
    ('bash after another command', "echo a; bash <<'EOF'\ngh pr merge 1\nEOF", 2),
    ('heredoc through tee to bash', "cat <<'EOF' | tee f | bash\ngh pr merge 1\nEOF", 2),
    ('subshell piped to bash', "(cat <<'EOF') | bash\ngh pr merge 1\nEOF", 2),
    ('if bash heredoc', "if bash <<'EOF'\ngh pr merge 1\nEOF\nthen echo a; fi", 2),
)


@pytest.mark.parametrize("command, code", [case[1:] for case in NESTED_CASES], ids=[case[0] for case in NESTED_CASES])
def test_login_follows_the_shell(command, code, fake_gh):
    result, message = run(command, fake_gh)[:2]
    assert result == code, message


@pytest.mark.parametrize("piece, count, tail", (
    ("`gh pr view 1`", 7140, ""), ('echo "a << b"\n', 7140, ""), ("$(", 50000, ""), ("gh $(", 20000, ""),
    ("$(gh ", 14000, ")" * 14000), ("`gh x` ", 14000, ""), ("$((", 33000, ""), ("<<A ", 25000, "\ngh pr list\n"),
    ("gh ", 33000, ""), ("gh api x ", 11000, ""), ("bash ", 10000, "'gh x' " * 6000), ("bash -c 'gh x' ; ", 6000, ""),
))
def test_large_command_parser_under_half_second(piece, count, tail):
    import time
    guard = _load_guard()
    started = time.monotonic()
    with contextlib.suppress(ValueError):  # a refused shape must be refused quickly too
        list(guard._find_calls(piece * count + tail))
    assert time.monotonic() - started < 0.5


@pytest.mark.parametrize("action", PR_ACTIONS)
def test_pr_actions_refuse_operator(action, fake_gh):
    assert run(f"gh pr {action} 4", fake_gh)[0] == 2


@pytest.mark.parametrize("action", ISSUE_ACTIONS)
def test_issue_actions_refuse_operator(action, fake_gh):
    assert run(f"gh issue {action} 4", fake_gh)[0] == 2


@pytest.mark.parametrize("path", API_PATHS)
@pytest.mark.parametrize("method", ("POST", "PATCH", "PUT", "DELETE"))
def test_api_writes_refuse_operator(path, method, fake_gh):
    assert run(f"gh api {path} --method {method}", fake_gh)[0] == 2


@pytest.mark.parametrize("mutation", GRAPHQL_MUTATIONS)
def test_graphql_mutations_refuse_operator(mutation, fake_gh):
    cmd = f"gh api graphql -f query='mutation {{ {mutation}(input: {{}}) {{ clientMutationId }} }}'"
    assert run(cmd, fake_gh)[0] == 2


@pytest.mark.parametrize("command", (
    "GH_TOKEN=tok-operator gh pr merge 4",
    "GITHUB_TOKEN=tok-operator gh issue close 4",
    "env GH_TOKEN=tok-operator gh pr comment 4",
    "gh pr merge 4 --hostname github.example",
    "GH_TOKEN=$(gh auth token --user operator) gh pr merge 4",
    "gh pr merge 4",
))
def test_operator_identity_paths(command, fake_gh):
    assert run(command, fake_gh, token="tok-swarm-bot" if "GH_TOKEN=" in command and "GITHUB_TOKEN=" not in command else None)[0] == 2


@pytest.mark.parametrize("command", (
    "GH_TOKEN= gh pr merge 4", "GH_TOKEN='' gh issue close 4",
    "GH_TOKEN=unknown-token gh pr merge 4", "gh pr merge 4",
))
def test_unresolved_identity_refused(command, fake_gh):
    code, output = run(command, fake_gh, token="unknown-token" if command == "gh pr merge 4" else None)
    assert code == 2
    assert "Next step:" in output


@pytest.mark.parametrize("command", (
    "gh pr view 4", "gh pr list", "gh pr diff 4", "gh pr checks 4", "gh pr status",
    "gh issue view 4", "gh issue list", "gh issue status",
    "gh api repos/o/r/issues", "gh api repos/o/r/issues -X GET",
))
def test_reads_allowed(command, fake_gh):
    assert run(command, fake_gh)[0] == 0


@pytest.mark.parametrize("command", (
    "echo ok && gh pr merge 4", "echo ok; gh issue close 4",
    "echo ok | gh pr comment 4", "echo ok\ngh issue delete 4",
    "echo $(gh pr merge 4)", "bash -c 'gh pr merge 4'",
    "sh -c 'gh issue close 4'", "env gh pr merge 4",
    "command gh issue close 4",
    "export GH_TOKEN=tok-operator; gh pr merge 4",
))
def test_compounds_and_wrappers_refused(command, fake_gh):
    assert run(command, fake_gh)[0] == 2


def test_agent_token_allowed(fake_gh):
    assert run("gh pr create --title x", fake_gh, token="tok-swarm-bot")[0] == 0


def test_missing_operator_login_refused(fake_gh):
    assert run("gh pr create --title x", fake_gh, token="tok-swarm-bot", operator="")[0] == 2


def test_non_bash_ignored(fake_gh):
    assert run("gh pr merge 4", fake_gh, tool="Edit")[0] == 0


@pytest.mark.parametrize("command", (
    "/usr/bin/gh -R o/r pr update-branch 4", "gh -Ro/r issue unknown-action 4",
    "gh --repo=o/r pr merge 4", "gh --hostname=example.test issue delete 4",
    "gh --hostname example.test --repo o/r pr review 4",
    "gh api -H 'Accept: x' -X POST /repos/o/r/pulls",
    "gh api --jq . -XPATCH https://api.example.test/repos/o/r/issues/4/labels?x=1",
    "gh api -q . -t x --cache 1h --preview foo --method=DELETE repos/{owner}/{repo}/issues/4/lock",
    "gh api repos/o/r/issues -fkey=value", "gh api repos/o/r/pulls --raw-field=x=y",
    "gh api repos/o/r/issues --input=missing.json",
    "gh api graphql -f query='mutation Named { arbitraryMutation(input: {}) { id } }'",
    "gh api graphql -f query=@missing.graphql",
))
def test_unlisted_writes_refuse_operator(command, fake_gh):
    assert run(command, fake_gh)[0] == 2


@pytest.mark.parametrize("command", (
    "GH_TOKEN=$(gh auth token --user swarm-bot) gh pr merge 4",
    "export GH_TOKEN=$(gh auth token --user swarm-bot); gh issue close 4",
    "export GH_TOKEN=$(gh auth token --user swarm-bot) && gh pr review 4",
    "GH_TOKEN=tok-operator GITHUB_TOKEN=tok-swarm-bot gh pr merge 4",
))
def test_real_agent_assignment_allowed(command, fake_gh):
    assert run(command, fake_gh)[0] == (2 if "GH_TOKEN=tok-operator" in command else 0)


def test_agent_token_through_shell_variable(fake_gh):
    assert run('TOKEN=$(gh auth token --user swarm-bot); GH_TOKEN="$TOKEN" gh pr merge 4', fake_gh)[0] == 0


def test_default_profile_is_read_and_cached(fake_gh, tmp_path):
    guard = _load_guard()
    body = {"entities": [{"snapshot": {"profile_key": "default", "github_login": "operator"}}],
            "total": 1, "has_more": False}
    guard.neotoma_credentials = lambda: ("https://example.test", "synthetic")
    guard.state_dir = lambda: tmp_path
    original_urlopen = guard.urllib.request.urlopen
    guard.urllib.request.urlopen = lambda request, timeout: io.BytesIO(json.dumps(body).encode())
    old = os.environ.pop("APIS_OPERATOR_LOGIN", None)
    try:
        assert guard._operator_profile_login() == "operator"
        assert (tmp_path / "gh_operator_login.json").stat().st_mode & 0o777 == 0o600
        guard.urllib.request.urlopen = lambda request, timeout: (_ for _ in ()).throw(OSError())
        assert guard._operator_profile_login() == "operator"
    finally:
        guard.urllib.request.urlopen = original_urlopen
        if old is not None:
            os.environ["APIS_OPERATOR_LOGIN"] = old


def test_partial_profile_refuses(fake_gh, tmp_path):
    guard = _load_guard()
    body = {"entities": [{"snapshot": {"profile_key": "default", "github_login": "operator"}}],
            "total": 2, "has_more": True}
    guard.neotoma_credentials = lambda: ("https://example.test", "synthetic")
    guard.state_dir = lambda: tmp_path
    original_urlopen = guard.urllib.request.urlopen
    guard.urllib.request.urlopen = lambda request, timeout: io.BytesIO(json.dumps(body).encode())
    old = os.environ.pop("APIS_OPERATOR_LOGIN", None)
    try:
        assert guard._operator_profile_login() == ""
    finally:
        guard.urllib.request.urlopen = original_urlopen
        if old is not None:
            os.environ["APIS_OPERATOR_LOGIN"] = old


def _load_guard():
    spec = importlib.util.spec_from_file_location("guard_under_test", HOOK)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    return guard


@pytest.mark.parametrize("command", (
    "git commit -m 'gh pr merge 4'", "echo 'gh issue close 4'",
    "gh pr view 4 --body 'gh pr merge 4'", "cat > note <<'EOF'\ngh pr merge 4\nEOF",
))
def test_text_is_not_a_call(command, fake_gh):
    assert run(command, fake_gh)[0] == 0


@pytest.mark.parametrize("command", (
    "bash -c 'gh pr merge 4'", "bash <<'EOF'\ngh pr merge 4\nEOF",
    "echo $(gh pr merge 4)",
))
def test_shell_text_is_a_call(command, fake_gh):
    assert run(command, fake_gh)[0] == 2


@pytest.mark.parametrize("command", (
    "gh pr view 4", "gh issue status", "gh pr merge --help",
    "gh api -H 'Accept: x' repos/o/r/issues/4", "gh api repos/o/r/issues -X HEAD",
    "gh api graphql -f query='query Named { viewer { login } }'",
))
def test_extended_reads_allowed(command, fake_gh):
    assert run(command, fake_gh)[0] == 0


@pytest.mark.parametrize("command", (
    'GH_TOKEN="" gh release create v1',
    'GH_TOKEN="" gh api repos/o/r/releases -X POST',
    'GH_TOKEN="" gh api repos/o/r/labels -f name=x',
))
def test_empty_inline_token_refuses_other_mutations(command, fake_gh):
    code, output = run(command, fake_gh)
    assert code == 2
    assert "token is empty" in output


def test_internal_error_refuses_only_covered_call():
    guard = _load_guard()
    guard.find_violation = lambda command: (_ for _ in ()).throw(RuntimeError("synthetic"))
    output = io.StringIO()
    guard.read_hook_input = lambda: {"tool_name": "Bash", "tool_input": {"command": "git status"}}
    with contextlib.redirect_stderr(output):
        assert guard.main() == 0
    assert "internal error" in output.getvalue()
    guard.read_hook_input = lambda: {"tool_name": "Bash", "tool_input": {"command": "gh -Ro/r pr merge 4"}}
    with contextlib.redirect_stdout(io.StringIO()) as output:
        assert guard.main() == 2
    assert "gh pr/issue/api call" in output.getvalue()
