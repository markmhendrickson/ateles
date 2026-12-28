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
LOGINS = {"{BOT}": "$(gh auth token --user swarm-bot)", "{OP}": "$(gh auth token --user operator)"}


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
    for short, login in LOGINS.items():
        command = command.replace(short, login)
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
    # writes in every place a command can stand
    'gh pr merge 1', '/opt/homebrew/bin/gh pr merge 1', 'gh -R a/b pr merge 1', 'gh -Ra/b pr merge 1', 'gh --repo=a/b issue close 1',
    'gh --hostname github.com pr close 1', 'gh pr frobnicate 1', 'for i in 1 2; do gh pr close $i; done', 'if true; then gh pr merge 1; fi',
    'while read n; do gh issue close $n; done < f', '( gh pr merge 1 )', '(gh pr merge 1)', '{ gh pr merge 1; }', '! gh pr merge 1', 'x=`gh pr create -t a -b b`',
    'x=$(gh pr create -t a -b b)', 'echo "$(gh pr create -t a -b b)"', 'echo "$(gh pr view 1\ngh pr merge 1)"', 'time gh pr merge 1', 'nohup gh pr merge 1',
    'echo 1 | xargs gh pr close', 'echo 1 | xargs -n1 gh pr close', 'env gh pr merge 1', 'env -u GH_TOKEN gh pr merge 1', "eval 'gh pr merge 1'",
    "bash -c 'gh pr merge 1'", "bash -ec 'gh pr merge 1'", 'exec gh pr merge 1', 'sudo gh pr merge 1', 'true & gh pr merge 1', '>/dev/null gh pr merge 1',
    'echo "a << b"\ngh pr merge 1', 'echo $((1 << n))\ngh pr merge 1', 'cat <<< word\ngh pr merge 1', "cat > f <<'EOF'\ntext\nEOF\ngh pr merge 1",
    'bash <<EOF\ngh pr merge 1\nEOF', 'bash -s <<EOF\ngh pr merge 1\nEOF', 'cat <<EOF | bash\ngh pr merge 1\nEOF', "gh pr comment 1 -F - <<'EOF'\nit's fine\nEOF",
    "# don't\ngh pr merge 1", 'gh api -X PATCH repos/a/b/issues/1', 'gh api repos/a/b/issues/1/comments -f body=x', "gh api -H 'Accept: x' -XPUT repos/a/b/pulls/1/merge",
    'gh api --method=POST https://api.github.com/repos/a/b/pulls', 'gh api -X POST repos/a/b/%70ulls', 'gh api /repos/{owner}/{repo}/issues -F title=x',
    "gh api -X DELETE 'repos/a/b/issues/1/labels?x=1'", "gh api graphql -f query='mutation { x }'", 'gh api graphql -F query=@{m}', 'gh api graphql -F query=@/nope',
    'gh api graphql --input -', 'gh api graphql -f query="$Q"', 'GH_TOKEN="{OP}" gh pr merge 1', "gh pr comment 1 -b 'GH_TOKEN=tok-operator'",
    'GITHUB_TOKEN=tok-swarm-bot GH_TOKEN=tok-operator gh pr merge 1', 'GH_TOKEN="" gh pr create -t a', 'GH_TOKEN="" gh release create v1',
    'GH_TOKEN=tok-operator GITHUB_TOKEN=tok-swarm-bot gh pr merge 1', 'export GH_TOKEN=tok-operator; gh pr merge 1', 'echo ok | gh pr comment 1',
    "sh -c 'gh issue close 1'", "gh api graphql -f query='\n  mutation($a:ID!){ x }'", "gh api graphql -f query='# note\nmutation { x }'",
    "gh api graphql -f query=', mutation { x }'", "gh api graphql -f query='query A { x }, mutation B { y }'", 'gh api graphql -f query="$A $B"',
    'gh api graphql -f query="${Q} { x }"', 'gh api graphql -f query="$(cat a) $(cat b)"', 'gh api graphql -f query="query { x } $MORE"',
    'gh api graphql --input body.json', 'bash -c \'gh api graphql -f query="\nmutation { x }"\'', "bash -c 'gh\tpr\tmerge\t1'", '/usr/bin/gh -R o/r pr update-branch 4',
    'gh -Ro/r issue unknown-action 4', 'gh --repo=o/r pr merge 4', 'gh --hostname=example.test issue delete 4', 'gh --hostname example.test --repo o/r pr review 4',
    "gh api -H 'Accept: x' -X POST /repos/o/r/pulls", 'gh api --jq . -XPATCH https://api.example.test/repos/o/r/issues/4/labels?x=1',
    'gh api -q . -t x --cache 1h --preview foo --method=DELETE repos/{owner}/{repo}/issues/4/lock', 'gh api repos/o/r/issues -fkey=value',
    'gh api repos/o/r/pulls --raw-field=x=y', 'gh api repos/o/r/issues --input=missing.json',
    "gh api graphql -f query='mutation Named { arbitraryMutation(input: {}) { id } }'", 'gh api graphql -f query=@missing.graphql',
    # the login follows the shell
    'export GH_TOKEN="{OP}"; URL=$(gh pr create -t a)', 'export GH_TOKEN="{OP}"; x=$(T="{BOT}"; gh pr merge 1)', 'GH_TOKEN="{OP}" bash -c \'gh pr merge 1\'',
    'GH_TOKEN="{OP}" bash -c \'T={BOT}; gh pr merge 1\'', 'GH_TOKEN="{BOT}" gh pr view 1; gh pr merge 1', '( export GH_TOKEN="{BOT}" ); gh pr merge 1',
    'x=$(export GH_TOKEN="{BOT}"; gh pr view 1); gh pr merge 1', 'export GH_TOKEN="{BOT}"; export GH_TOKEN="{OP}"; gh pr merge 1',
    'GH_TOKEN="{BOT}"; unset GH_TOKEN; gh pr merge 1', 'export GH_TOKEN="{BOT}"; env -u GH_TOKEN gh pr merge 1', 'GH_TOKEN=__GH_TOKEN_SUB_0__ gh pr merge 1',
    'cat <(gh pr close 1)', 'cat > f <<EOF\n$(gh pr close 1)\nEOF', 'f() { gh pr merge 1; }; f', 'case x in x) gh pr merge 1;; esac', 'echo ok && gh pr merge 1',
    'gh pr view 1 || gh pr merge 1', "'gh' pr merge 1", 'command gh pr merge 1', 'find . -name x -exec gh pr close {} \\;', 'gh pr comment 1 -b --help',
    'gh api --paginate --slurp -X DELETE repos/a/b/issues/comments/1', 'gh pr create -t a --body "$(cat <<\'EOF\'\nIt\'s 1) one\nEOF\n)"',
    'git commit -m "$(cat <<\'EOF\'\nIt\'s 1) one\nEOF\n)" && gh pr merge 1', 'gh api graphql -f query="$(cat m.graphql)"', 'gh api graphql -f query="$(gh pr view 1)"',
    "bash <<'EOF'\nexport GH_TOKEN={BOT}\nEOF\ngh pr merge 1", 'T="{OP}"; export GH_TOKEN="$T"; T="{BOT}"; gh pr merge 1', 'GH_TOKEN="{BOT}"; gh pr merge 1',
    'x=$(gh pr create -t a); export GH_TOKEN="{BOT}"', 'x=$(echo $(echo $(gh pr merge 1)))', 'x=$(echo $(echo $(echo $(echo $(gh pr merge 1)))))',
    'echo "$((1 + 2))"; gh pr merge 1', 'git commit -m "one\n\ntwo" && python3 - <<\'EOF\'\nprint(1)\nEOF\ngh pr merge 1',
    "bash x.sh && cat > f <<'EOF'\nit's a note\nEOF\ngh pr merge 1", "echo a; bash <<'EOF'\ngh pr merge 1\nEOF", "cat <<'EOF' | tee f | bash\ngh pr merge 1\nEOF",
    "(cat <<'EOF') | bash\ngh pr merge 1\nEOF", "if bash <<'EOF'\ngh pr merge 1\nEOF\nthen echo a; fi",
    # GraphQL mutations by name
    "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { addPullRequestReview(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { createIssue(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { updateIssue(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { addComment(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { closeIssue(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { submitPullRequestReview(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { updatePullRequestReview(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { dismissPullRequestReview(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { addPullRequestReviewThread(input: {}) { clientMutationId } }'",
    # found in review round two
    'g"h" pr merge 1', 'g\\h pr merge 1', '\'g\'\'h\' p"r" merge 1', "$'gh' pr merge 1", "$'\\x67h' pr merge 1", 'g\\\nh pr merge 1', 'gh p\\\nr merge 1',
    'x=$(g"h" pr merge 1)', '# note \\\ngh pr merge 1', 'echo $(echo $(echo $(echo $(echo $("gh" pr merge 1)))))', "$'it\\'s' && gh pr merge 1",
    'find . -name GH_TOKEN="{BOT}" -exec gh pr merge 1 \\;', 'env find . -name GH_TOKEN="{BOT}" -exec gh pr merge 1 \\;', 'xargs GH_TOKEN="{BOT}" gh pr merge 1',
    'gh pr merge 1 GH_TOKEN="{BOT}"', 'export GH_TOKEN="{BOT}"; export -n GH_TOKEN; gh pr merge 1', 'export GH_TOKEN="{BOT}" | cat; gh pr merge 1',
    'export GH_TOKEN="{BOT}" & gh pr merge 1', 'cat f |\n export GH_TOKEN="{BOT}"\ngh pr merge 1', 'export GH_TOKEN="{BOT}"; env -i gh pr merge 1',
    'export GH_TOKEN="{BOT}"; env -uGH_TOKEN gh pr merge 1', 'export GH_TOKEN="{BOT}"; declare GH_TOKEN=tok-operator; gh pr merge 1', "echo 'gh pr merge 1' | bash",
    "printf 'gh pr merge 1\\n' | tee f | sh -s", "bash <<< 'gh pr merge 1'", "echo 'gh pr merge 1' | (bash)", "(echo 'gh pr merge 1') | sh", "env -S 'gh pr merge 1'",
    "dash -c 'gh pr merge 1'", "gh api https://api.github.com/graphql -f query='mutation { x }'", "gh api /graphql -f query='mutation { x }'",
    "gh api GraphQL/ -f query='mutation { x }'", "gh api https://h.example/api/graphql -f query='mutation { x }'", "gh api $E -f query='mutation { x }'",
    'gh api -X PATCH "$URL"', 'gh api -X PATCH "$BASE/$N"', 'U=repos/o/r/pulls/4; gh api -X PATCH $U',
    'U=repos/o/r; for U in repos/o/r/pulls/4; do gh api -X PATCH $U; done', 'gh api -p corsair -X PATCH repos/o/r/pulls/4', 'gh api -iX PATCH repos/o/r/pulls/4',
    'gh api -iXPATCH repos/o/r/pulls/4', 'gh api -X=PATCH repos/o/r/pulls/4', 'gh api -if body=x repos/o/r/issues/4/comments',
    'GH_TOKEN="$(gh auth token --user operator --hostname github.example)" gh pr merge 1', 'GH_TOKEN="$(gh auth token --hostname github.com)" gh pr merge 1',
    'GH_TOKEN="$(gh auth token --user swarm-bot || echo x)" gh pr merge 1',
)

ALLOW_CASES = (
    # reads, other text, and writes with an agent's login
    'gh api -X POST repos/a/b/merges -f base=main', 'GH_TOKEN="{BOT}" gh pr merge 1', 'T="{BOT}"; GH_TOKEN="$T" gh pr merge 1', 'T={BOT}; GH_TOKEN=$T gh pr merge 1',
    'export GH_TOKEN="{BOT}"; gh pr merge 1', 'export GH_TOKEN="{BOT}" && gh pr merge 1',
    'export GH_TOKEN="{BOT}"; python3 verify.py --expect-login swarm-bot && gh pr edit 1 --body-file f && gh pr view 1 --json body',
    'export GH_TOKEN="{BOT}"\ncd x\ngh pr merge 1', 'T="{BOT}"; for p in 1 2; do GH_TOKEN="$T" gh pr close $p; done', 'T="{BOT}"; GH_TOKEN="${T}" gh pr merge 1',
    'GH_TOKEN="{BOT}" gh pr comment 1 -b "it\'s done"', 'GH_TOKEN="{BOT}" gh pr comment 1 -F - <<\'EOF\'\nit\'s "fine\nEOF', 'gh pr view 1',
    'for p in 1 2; do gh pr view $p; done', "# don't\ngh pr view 1", 'gh pr list --json number --jq \'.[]|"(\\(.number))"\'', 'gh api repos/a/b/pulls/1',
    "gh api repos/a/b/issues --paginate -q '.[].title'", 'gh api -X GET search/issues -f q=x', 'gh pr merge --help',
    "gh api graphql -f query='query { viewer { login } }'", 'gh api graphql -f query=\'query { field(arg: "mutation") }\'',
    'gh api graphql -F n=5 -f query=\'query($n:Int!){ repository(owner:"a",name:"b"){ pullRequest(number:$n){ id } } }\'', 'gh api graphql -F query=@{q}',
    'git commit -m "never run gh pr merge 1"', "grep -rn 'gh pr merge' .", "cat > n.md <<'EOF'\ngh pr merge 1\nEOF", "echo bash <<'EOF'\ngh pr merge 1\nEOF",
    "git status # don't", 'gh run list', "gh pr view 1 --body 'gh pr merge 1'", "echo 'gh issue close 1'", 'gh pr diff 1', 'gh pr checks 1', 'gh pr status',
    'gh issue view 1', 'gh issue list', 'gh issue status', 'gh api repos/o/r/issues -X HEAD',
    'gh api graphql -f query=\'\nquery($n:Int!) {\n  x(n: $n) { id }\n}\n\' -F n="$N"', 'gh api graphql -f query="query { x(id: $ID) { id } }"',
    "git commit -m 'one\ngh pr merge 1'",
    # the login follows the shell
    'export GH_TOKEN="{BOT}"; URL=$(gh pr create -t a -b b); echo $URL', 'export GH_TOKEN="{BOT}"; URL=`gh pr create -t a -b b`',
    'export GH_TOKEN="{BOT}"; echo "$(gh pr create -t a -b b)"', 'URL=$(GH_TOKEN="{BOT}" gh pr create -t a -b b)',
    'T="{BOT}"; URL=$(GH_TOKEN="$T" gh pr create -t a -b b)', 'GH_TOKEN="{BOT}" bash -c \'gh pr merge 1\'', 'export GH_TOKEN="{BOT}"; bash -c \'gh pr merge 1\'',
    'export GH_TOKEN="{BOT}"; gh pr comment 1 -b "$(cat f)"', 'export GH_TOKEN="{OP}"; export GH_TOKEN="{BOT}"; gh pr merge 1',
    '( export GH_TOKEN="{BOT}"; gh pr merge 1 )', 'export GH_TOKEN="{BOT}"; H=$(gh pr view 1 --json headRefOid); gh pr edit 1 --body-file f', 'echo $(gh pr view 1)',
    'GH_TOKEN="{BOT}" gh pr create -t a --body "$(cat <<\'EOF\'\nIt\'s done (mostly:\n1) one\n2) 5\\" disk\nEOF\n)"',
    'export GH_TOKEN="{BOT}"\ngh pr create -t a --body "$(cat <<\'EOF\'\nIt\'s 1) `code` and $(x\nEOF\n)"',
    'git commit -m "$(cat <<\'EOF\'\nNever run gh pr merge 1) here, it\'s wrong\nEOF\n)"', 'GH_TOKEN="{BOT}"; export GH_TOKEN; gh pr merge 1', '# see $(\ngh pr view 1',
    'git commit -m "one\n\ntwo" && python3 - <<\'EOF\'\nprint("it\'s")\nEOF\ngh pr view 1', "bash x.sh; cat > f <<'EOF'\nit's a note: gh pr merge 1\nEOF",
    # found in review round two
    'GH_TOKEN="{BOT}" \\\n  gh pr merge 1', 'X=\'a b\' GH_TOKEN="{BOT}" gh pr merge 1', 'if GH_TOKEN="{BOT}" gh pr merge 1; then echo a; fi',
    'nohup env -u X GH_TOKEN="{BOT}" gh pr merge 1', 'env -i GH_TOKEN="{BOT}" gh pr merge 1', '2>/dev/null GH_TOKEN="{BOT}" gh pr merge 1',
    'typeset -x GH_TOKEN="{BOT}"; gh pr merge 1', 'while read n; do export GH_TOKEN="{BOT}"; gh pr merge 1; done < f', "echo 'gh pr merge 1' | cat",
    "echo 'gh pr merge 1' | (cat); bash x.sh", "x=$(echo $'it\\'s'); gh pr view 1", "gh api $U -f query='query { x }'",
    'git commit -m "$(cat <<\'EOF\'\nauth: don\'t run gh pr merge 1\nEOF\n)"', 'gh pr view 1 | bash', 'gh api -X=GET repos/o/r/pulls/4', 'gh api -i repos/o/r/pulls/4',
    'gh api -X PUT repos/o/r/topics', 'R=repos/o/r/labels; gh api -X PATCH $R/1', 'R=repos/o/r; gh api -X PATCH "${R}/labels/1" --input f', 'gh api "$URL"',
    "gh api https://api.github.com/graphql -f query='query { x }'", 'GH_TOKEN="$(gh auth token --hostname github.example --user swarm-bot)" gh pr merge 1',
    'GH_TOKEN="$(gh auth token -h github.com -u swarm-bot)" gh pr merge 1', 'GH_TOKEN="$(gh auth token --user=swarm-bot 2>/dev/null)" gh pr merge 1',
    'GH_TOKEN="$(gh auth token \\\n  --user \'swarm-bot\')" gh pr merge 1', "git commit -m $'it\\'s: gh pr merge 1'",
)


@pytest.mark.parametrize("command", REFUSE_CASES)
def test_full_table_refuses(command, fake_gh):
    command = command.replace("{m}", str(fake_gh / "m.graphql"))
    assert run(command, fake_gh)[0] == 2


@pytest.mark.parametrize("command", ALLOW_CASES)
def test_full_table_allows(command, fake_gh):
    command = command.replace("{q}", str(fake_gh / "q.graphql"))
    assert run(command, fake_gh)[0] == 0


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


@pytest.mark.parametrize("action", [f"pr {a}" for a in PR_ACTIONS] + [f"issue {a}" for a in ISSUE_ACTIONS])
def test_actions_refuse_operator(action, fake_gh):
    assert run(f"gh {action} 4", fake_gh)[0] == 2


@pytest.mark.parametrize("path", API_PATHS)
@pytest.mark.parametrize("method", ("POST", "PATCH", "PUT", "DELETE"))
def test_api_writes_refuse_operator(path, method, fake_gh):
    assert run(f"gh api {path} --method {method}", fake_gh)[0] == 2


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


def test_agent_token_allowed(fake_gh):
    assert run("gh pr create --title x", fake_gh, token="tok-swarm-bot")[0] == 0


def test_missing_operator_login_refused(fake_gh):
    assert run("gh pr create --title x", fake_gh, token="tok-swarm-bot", operator="")[0] == 2


def test_non_bash_ignored(fake_gh):
    assert run("gh pr merge 4", fake_gh, tool="Edit")[0] == 0


def _profile_guard(monkeypatch, tmp_path, **page):
    guard = _load_guard()
    body = {"entities": [{"snapshot": {"profile_key": "default", "github_login": "operator"}}], **page}
    monkeypatch.delenv("APIS_OPERATOR_LOGIN", raising=False)
    monkeypatch.setattr(guard, "neotoma_credentials", lambda: ("https://example.test", "synthetic"))
    monkeypatch.setattr(guard, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(guard.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(body).encode()))
    return guard


def test_default_profile_is_read_and_cached(monkeypatch, tmp_path):
    guard = _profile_guard(monkeypatch, tmp_path, total=1, has_more=False)
    assert guard._operator_profile_login() == "operator"
    assert (tmp_path / "gh_operator_login.json").stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(guard.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert guard._operator_profile_login() == "operator"


def test_partial_profile_refuses(monkeypatch, tmp_path):
    assert _profile_guard(monkeypatch, tmp_path, total=2, has_more=True)._operator_profile_login() == ""


def _load_guard():
    spec = importlib.util.spec_from_file_location("guard_under_test", HOOK)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    return guard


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
