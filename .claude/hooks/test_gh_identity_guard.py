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
    active = os.environ.get('FAKE_ACTIVE', 'operator')
    print('operator' if token == 'tok-operator' or 'h.example' in args else 'swarm-bot' if token else active)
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
    'gh pr merge 1', '/opt/homebrew/bin/gh pr merge 1', 'gh -R a/b pr merge 1', 'gh -Ra/b pr merge 1', 'gh --repo=a/b issue close 1',
    'gh --hostname github.com pr close 1', 'gh pr frobnicate 1', 'for i in 1 2; do gh pr close $i; done', 'if true; then gh pr merge 1; fi',
    'while read n; do gh issue close $n; done < f', '( gh pr merge 1 )', '(gh pr merge 1)', '{ gh pr merge 1; }', '! gh pr merge 1', 'x=`gh pr create -t a -b b`',
    'x=$(gh pr create -t a -b b)', 'echo "$(gh pr create -t a -b b)"', 'echo "$(gh pr view 1\ngh pr merge 1)"', 'time gh pr merge 1', 'nohup gh pr merge 1',
    'echo 1 | xargs gh pr close', 'echo 1 | xargs -n1 gh pr close', 'env gh pr merge 1', 'env -u GH_TOKEN gh pr merge 1', "eval 'gh pr merge 1'",
    "bash -c 'gh pr merge 1'", "bash -ec 'gh pr merge 1'", 'exec gh pr merge 1', 'sudo gh pr merge 1', 'true & gh pr merge 1', '>/dev/null gh pr merge 1',
    'echo "a << b"\ngh pr merge 1', 'echo $((1 << n))\ngh pr merge 1', 'cat <<< word\ngh pr merge 1', "cat > f <<'EOF'\ntext\nEOF\ngh pr merge 1",
    'bash <<EOF\ngh pr merge 1\nEOF', 'bash -s <<EOF\ngh pr merge 1\nEOF', 'cat <<EOF | bash\ngh pr merge 1\nEOF', "gh pr comment 1 -F - <<'EOF'\nit's fine\nEOF",
    "# don't\ngh pr merge 1", 'GH_TOKEN="{OP}" gh pr merge 1', "gh pr comment 1 -b 'GH_TOKEN=tok-operator'",
    'GITHUB_TOKEN=tok-swarm-bot GH_TOKEN=tok-operator gh pr merge 1', 'GH_TOKEN="" gh pr create -t a', 'GH_TOKEN="" gh release create v1',
    'GH_TOKEN=tok-operator GITHUB_TOKEN=tok-swarm-bot gh pr merge 1', 'export GH_TOKEN=tok-operator; gh pr merge 1', 'echo ok | gh pr comment 1', 'gh pr edit 1 -t view -b --help',
    "sh -c 'gh issue close 1'", "bash -c 'gh\tpr\tmerge\t1'", '/usr/bin/gh -R o/r pr update-branch 4', 'gh -Ro/r issue unknown-action 4', 'gh --repo=o/r pr merge 4',
    'gh --hostname=example.test issue delete 4', 'gh --hostname example.test --repo o/r pr review 4', 'export GH_TOKEN="{OP}"; URL=$(gh pr create -t a)',
    'export GH_TOKEN="{OP}"; x=$(T="{BOT}"; gh pr merge 1)', 'GH_TOKEN="{OP}" bash -c \'gh pr merge 1\'', 'GH_TOKEN="{OP}" bash -c \'T={BOT}; gh pr merge 1\'',
    'GH_TOKEN="{BOT}" gh pr view 1; gh pr merge 1', '( export GH_TOKEN="{BOT}" ); gh pr merge 1', 'x=$(export GH_TOKEN="{BOT}"; gh pr view 1); gh pr merge 1',
    'export GH_TOKEN="{BOT}"; export GH_TOKEN="{OP}"; gh pr merge 1', 'GH_TOKEN="{BOT}"; unset GH_TOKEN; gh pr merge 1',
    'export GH_TOKEN="{BOT}"; env -u GH_TOKEN gh pr merge 1', 'GH_TOKEN=__GH_TOKEN_SUB_0__ gh pr merge 1', 'cat <(gh pr close 1)', 'cat > f <<EOF\n$(gh pr close 1)\nEOF',
    'f() { gh pr merge 1; }; f', 'case x in x) gh pr merge 1;; esac', 'echo ok && gh pr merge 1', 'gh pr view 1 || gh pr merge 1', "'gh' pr merge 1",
    'command gh pr merge 1', 'find . -name x -exec gh pr close {} \\;', 'gh pr comment 1 -b --help', 'gh pr -R o/r close 1', 'gh pr create -t a --body "$(cat <<\'EOF\'\nIt\'s 1) one\nEOF\n)"',
    'git commit -m "$(cat <<\'EOF\'\nIt\'s 1) one\nEOF\n)" && gh pr merge 1', "bash <<'EOF'\nexport GH_TOKEN={BOT}\nEOF\ngh pr merge 1",
    'T="{OP}"; export GH_TOKEN="$T"; T="{BOT}"; gh pr merge 1', 'GH_TOKEN="{BOT}"; gh pr merge 1', 'x=$(gh pr create -t a); export GH_TOKEN="{BOT}"',
    'x=$(echo $(echo $(gh pr merge 1)))', 'x=$(echo $(echo $(echo $(echo $(gh pr merge 1)))))', 'echo "$((1 + 2))"; gh pr merge 1',
    'git commit -m "one\n\ntwo" && python3 - <<\'EOF\'\nprint(1)\nEOF\ngh pr merge 1', "bash x.sh && cat > f <<'EOF'\nit's a note\nEOF\ngh pr merge 1",
    "echo a; bash <<'EOF'\ngh pr merge 1\nEOF", "cat <<'EOF' | tee f | bash\ngh pr merge 1\nEOF", "(cat <<'EOF') | bash\ngh pr merge 1\nEOF",
    "if bash <<'EOF'\ngh pr merge 1\nEOF\nthen echo a; fi", 'g"h" pr merge 1', 'g\\h pr merge 1', '\'g\'\'h\' p"r" merge 1', "$'gh' pr merge 1", "$'\\x67h' pr merge 1",
    'g\\\nh pr merge 1', 'gh p\\\nr merge 1', 'x=$(g"h" pr merge 1)', '# note \\\ngh pr merge 1', 'echo $(echo $(echo $(echo $(echo $("gh" pr merge 1)))))',
    "$'it\\'s' && gh pr merge 1", 'find . -name GH_TOKEN="{BOT}" -exec gh pr merge 1 \\;', 'env find . -name GH_TOKEN="{BOT}" -exec gh pr merge 1 \\;',
    'xargs GH_TOKEN="{BOT}" gh pr merge 1', 'gh pr merge 1 GH_TOKEN="{BOT}"', 'export GH_TOKEN="{BOT}"; export -n GH_TOKEN; gh pr merge 1',
    'export GH_TOKEN="{BOT}" | cat; gh pr merge 1', 'export GH_TOKEN="{BOT}" & gh pr merge 1', 'cat f |\n export GH_TOKEN="{BOT}"\ngh pr merge 1',
    'export GH_TOKEN="{BOT}"; env -i gh pr merge 1', 'export GH_TOKEN="{BOT}"; env -uGH_TOKEN gh pr merge 1',
    'export GH_TOKEN="{BOT}"; declare GH_TOKEN=tok-operator; gh pr merge 1', "echo 'gh pr merge 1' | bash", "printf 'gh pr merge 1\\n' | tee f | sh -s",
    "bash <<< 'gh pr merge 1'", "echo 'gh pr merge 1' | (bash)", "(echo 'gh pr merge 1') | sh", "env -S 'gh pr merge 1'", "dash -c 'gh pr merge 1'",
    'GH_TOKEN="$(gh auth token --user operator --hostname github.example)" gh pr merge 1', 'GH_TOKEN="$(gh auth token --hostname github.com)" gh pr merge 1',
    'GH_TOKEN="$(gh auth token --user swarm-bot || echo x)" gh pr merge 1',
    'set -a; GH_TOKEN="{BOT}"; GH_TOKEN="{OP}"; gh pr merge 1', 'set -a; set +a; GH_TOKEN="{BOT}"; gh pr merge 1',
    'set -o allexport; set +o allexport; GH_TOKEN="{BOT}"; gh pr merge 1',
    # on h.example the login is the operator's
    'R=h.example/o/r; GH_TOKEN="{BOT}" gh -R $R pr merge 1', 'export GH_REPO=h.example/o/r; GH_TOKEN="{BOT}" gh pr merge 1',
    'GH_TOKEN="{BOT}" gh pr merge https://h.example/o/r/pull/1',
    'gh api -X PATCH repos/a/b/issues/1', "gh api graphql -f query='mutation { x }'",
    'gh api repos/a/b/issues/1/comments -f body=x',
    "gh api -H 'Accept: x' -XPUT repos/a/b/pulls/1/merge",
    'gh api --method=POST https://api.github.com/repos/a/b/pulls',
    'gh api -X POST repos/a/b/%70ulls',
    'gh api /repos/{owner}/{repo}/issues -F title=x',
    "gh api -X DELETE 'repos/a/b/issues/1/labels?x=1'",
    'gh api graphql -F query=@/nope', 'gh api graphql --input -',
    'gh api graphql -f query="$Q"',
    "gh api graphql -f query='\n  mutation($a:ID!){ x }'",
    "gh api graphql -f query='# note\nmutation { x }'",
    "gh api graphql -f query=', mutation { x }'",
    "gh api graphql -f query='query A { x }, mutation B { y }'",
    'gh api graphql -f query="$A $B"', 'gh api graphql -f query="${Q} { x }"',
    'gh api graphql -f query="$(cat a) $(cat b)"',
    'gh api graphql -f query="query { x } $MORE"',
    'gh api graphql --input body.json',
    'bash -c \'gh api graphql -f query="\nmutation { x }"\'',
    "gh api -H 'Accept: x' -X POST /repos/o/r/pulls",
    'gh api --jq . -XPATCH https://api.example.test/repos/o/r/issues/4/labels?x=1',
    'gh api -q . -t x --cache 1h --preview foo --method=DELETE repos/{owner}/{repo}/issues/4/lock',
    'gh api repos/o/r/issues -fkey=value', 'gh api repos/o/r/pulls --raw-field=x=y',
    'gh api repos/o/r/issues --input=missing.json',
    "gh api graphql -f query='mutation Named { arbitraryMutation(input: {}) { id } }'",
    'gh api graphql -f query=@missing.graphql',
    'gh api --paginate --slurp -X DELETE repos/a/b/issues/comments/1',
    'gh api graphql -f query="$(cat m.graphql)"',
    'gh api graphql -f query="$(gh pr view 1)"',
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
    "gh api https://api.github.com/graphql -f query='mutation { x }'",
    "gh api /graphql -f query='mutation { x }'", "gh api GraphQL/ -f query='mutation { x }'",
    "gh api https://h.example/api/graphql -f query='mutation { x }'",
    "gh api $E -f query='mutation { x }'", 'gh api -X PATCH "$URL"',
    'gh api -X PATCH "$BASE/$N"',
    'U=repos/o/r/pulls/4; gh api -X PATCH $U',
    'U=repos/o/r; for U in repos/o/r/pulls/4; do gh api -X PATCH $U; done',
    'gh api -p corsair -X PATCH repos/o/r/pulls/4', 'gh api -iX PATCH repos/o/r/pulls/4',
    'gh api -iXPATCH repos/o/r/pulls/4', 'gh api -X=PATCH repos/o/r/pulls/4',
    'gh api -if body=x repos/o/r/issues/4/comments',
    'gh api -X GET -X PATCH repos/o/r/issues/4',
)

# With an agent as the active account, only the changed setting is a reason to refuse.
CHANGED_CASES = (
    'GH_CONFIG_DIR=/x gh pr merge 1', 'export GH_CONFIG_DIR=/x; gh pr merge 1', 'export GH_CONFIG_DIR=/x; GH_TOKEN="{BOT}" gh pr merge 1',
    'env GH_CONFIG_DIR=/x gh pr merge 1', 'GH_HOST=github.example gh issue close 1', "HOME=/x bash -c 'gh pr merge 1'", 'XDG_CONFIG_HOME=/x gh pr merge 1',
    '( export HOME=/x; gh pr merge 1 )', 'env -u GH_CONFIG_DIR gh pr merge 1', 'unset GH_HOST; gh pr merge 1', 'GH_ENTERPRISE_TOKEN=x gh pr merge 1',
    'export GITHUB_ENTERPRISE_TOKEN=x; gh pr merge 1', 'D=/x; export GH_CONFIG_DIR=$D; gh pr merge 1', 'export GH_CONFIG_DIR=/x; x=$(gh pr merge 1)',
    'env -i gh pr merge 1', 'env - PATH=/bin gh pr merge 1', 'sudo gh pr merge 1', 'sudo -u x gh pr merge 1', 'doas gh pr merge 1',
    'gh auth switch --user swarm-bot && gh pr merge 1', 'gh pr merge 1; gh auth switch -u operator', 'gh auth logout --user swarm-bot; gh pr merge 1',
    'x=$(gh auth login --with-token < f); gh pr merge 1', "bash -c 'gh auth refresh'; gh pr merge 1", 'export GH_TOKEN="{BOT}"; gh auth switch; gh pr merge 1',
    'GH_CONFIG_DIR=/x; gh pr merge 1', 'set -a; GH_CONFIG_DIR=/x; gh pr merge 1', 'GITHUB_TOKEN=tok-swarm-bot GH_HOST=h.example gh pr merge 1',
    'GH_TOKEN="{BOT}" sudo gh pr merge 1', 'export GH_TOKEN="{BOT}"; env -i gh pr merge 1', 'gh pr merge 1 && gh auth login',
    'GH_CONFIG_DIR=x gh api -X PATCH repos/o/r/issues/4',
)

ALLOW_CASES = (
    'GH_TOKEN="{BOT}" gh pr merge 1', 'T="{BOT}"; GH_TOKEN="$T" gh pr merge 1', 'T={BOT}; GH_TOKEN=$T gh pr merge 1', 'export GH_TOKEN="{BOT}"; gh pr merge 1',
    'export GH_TOKEN="{BOT}" && gh pr merge 1',
    'export GH_TOKEN="{BOT}"; python3 verify.py --expect-login swarm-bot && gh pr edit 1 --body-file f && gh pr view 1 --json body',
    'export GH_TOKEN="{BOT}"\ncd x\ngh pr merge 1', 'T="{BOT}"; for p in 1 2; do GH_TOKEN="$T" gh pr close $p; done', 'T="{BOT}"; GH_TOKEN="${T}" gh pr merge 1',
    'GH_TOKEN="{BOT}" gh pr comment 1 -b "it\'s done"', 'GH_TOKEN="{BOT}" gh pr comment 1 -F - <<\'EOF\'\nit\'s "fine\nEOF', 'gh pr view 1',
    'for p in 1 2; do gh pr view $p; done', "# don't\ngh pr view 1", 'gh pr list --json number --jq \'.[]|"(\\(.number))"\'', 'gh pr merge --help',
    'git commit -m "never run gh pr merge 1"', "grep -rn 'gh pr merge' .", "cat > n.md <<'EOF'\ngh pr merge 1\nEOF", "echo bash <<'EOF'\ngh pr merge 1\nEOF",
    "git status # don't", 'gh run list', "gh pr view 1 --body 'gh pr merge 1'", "echo 'gh issue close 1'", 'gh pr diff 1', 'gh pr checks 1', 'gh pr status', 'gh pr -R o/r view 1', 'gh pr merge -s --help',
    'gh issue view 1', 'gh issue list', 'gh issue status', "git commit -m 'one\ngh pr merge 1'", 'export GH_TOKEN="{BOT}"; URL=$(gh pr create -t a -b b); echo $URL',
    'export GH_TOKEN="{BOT}"; URL=`gh pr create -t a -b b`', 'export GH_TOKEN="{BOT}"; echo "$(gh pr create -t a -b b)"',
    'URL=$(GH_TOKEN="{BOT}" gh pr create -t a -b b)', 'T="{BOT}"; URL=$(GH_TOKEN="$T" gh pr create -t a -b b)', 'GH_TOKEN="{BOT}" bash -c \'gh pr merge 1\'',
    'export GH_TOKEN="{BOT}"; bash -c \'gh pr merge 1\'', 'export GH_TOKEN="{BOT}"; gh pr comment 1 -b "$(cat f)"',
    'export GH_TOKEN="{OP}"; export GH_TOKEN="{BOT}"; gh pr merge 1', '( export GH_TOKEN="{BOT}"; gh pr merge 1 )',
    'export GH_TOKEN="{BOT}"; H=$(gh pr view 1 --json headRefOid); gh pr edit 1 --body-file f', 'echo $(gh pr view 1)',
    'GH_TOKEN="{BOT}" gh pr create -t a --body "$(cat <<\'EOF\'\nIt\'s done (mostly:\n1) one\n2) 5\\" disk\nEOF\n)"',
    'export GH_TOKEN="{BOT}"\ngh pr create -t a --body "$(cat <<\'EOF\'\nIt\'s 1) `code` and $(x\nEOF\n)"',
    'git commit -m "$(cat <<\'EOF\'\nNever run gh pr merge 1) here, it\'s wrong\nEOF\n)"', 'GH_TOKEN="{BOT}"; export GH_TOKEN; gh pr merge 1', '# see $(\ngh pr view 1',
    'git commit -m "one\n\ntwo" && python3 - <<\'EOF\'\nprint("it\'s")\nEOF\ngh pr view 1', "bash x.sh; cat > f <<'EOF'\nit's a note: gh pr merge 1\nEOF",
    'GH_TOKEN="{BOT}" \\\n  gh pr merge 1', 'X=\'a b\' GH_TOKEN="{BOT}" gh pr merge 1', 'if GH_TOKEN="{BOT}" gh pr merge 1; then echo a; fi',
    'nohup env -u X GH_TOKEN="{BOT}" gh pr merge 1', 'env -i GH_TOKEN="{BOT}" gh pr merge 1', '2>/dev/null GH_TOKEN="{BOT}" gh pr merge 1',
    'typeset -x GH_TOKEN="{BOT}"; gh pr merge 1', 'while read n; do export GH_TOKEN="{BOT}"; gh pr merge 1; done < f', "echo 'gh pr merge 1' | cat",
    "echo 'gh pr merge 1' | (cat); bash x.sh", "x=$(echo $'it\\'s'); gh pr view 1", 'git commit -m "$(cat <<\'EOF\'\nauth: don\'t run gh pr merge 1\nEOF\n)"',
    'gh pr view 1 | bash', 'GH_TOKEN="$(gh auth token --hostname github.example --user swarm-bot)" gh pr merge 1',
    'GH_TOKEN="$(gh auth token -h github.com -u swarm-bot)" gh pr merge 1', 'GH_TOKEN="$(gh auth token --user=swarm-bot 2>/dev/null)" gh pr merge 1',
    'GH_TOKEN="$(gh auth token \\\n  --user \'swarm-bot\')" gh pr merge 1', "git commit -m $'it\\'s: gh pr merge 1'",
    # settings that are changed elsewhere, or do not decide the login
    'GH_CONFIG_DIR=/x gh pr view 1; GH_TOKEN="{BOT}" gh pr merge 1', '( export HOME=/x ); GH_TOKEN="{BOT}" gh pr merge 1',
    'env -i PATH=/bin GH_TOKEN="{BOT}" gh pr merge 1', 'gh auth status && GH_TOKEN="{BOT}" gh pr merge 1', 'gh auth switch --user x',
    'GH_REPO=o/r GH_TOKEN="{BOT}" gh pr merge 1', 'HOMES=/x GH_TOKEN="{BOT}" gh pr merge 1', 'export HOME=/x; gh pr view 1', 'set -a; GH_TOKEN="{BOT}"; gh pr merge 1',
    'set -ea; GH_TOKEN="{BOT}"; ( gh pr merge 1 )', 'set -a; ( T=1; GH_TOKEN="{BOT}"; gh pr merge 1 )',
    'R=h.example/o/r; for R in a/b; do GH_TOKEN="{BOT}" gh -R $R pr merge 1; done', 'set -o allexport; GH_TOKEN="{BOT}"; gh pr merge 1',
    'gh api -X POST repos/a/b/merges -f base=main', 'gh api repos/a/b/pulls/1',
    "gh api repos/a/b/issues --paginate -q '.[].title'", 'gh api -X GET search/issues -f q=x',
    "gh api graphql -f query='query { viewer { login } }'",
    'gh api graphql -f query=\'query { field(arg: "mutation") }\'',
    'gh api graphql -F n=5 -f query=\'query($n:Int!){ repository(owner:"a",name:"b"){ pullRequest(number:$n){ id } } }\'',
    'gh api repos/o/r/issues -X HEAD',
    'gh api graphql -f query=\'\nquery($n:Int!) {\n  x(n: $n) { id }\n}\n\' -F n="$N"',
    'gh api graphql -f query="query { x(id: $ID) { id } }"',
    'gh api -X=GET repos/o/r/pulls/4',
    'gh api -i repos/o/r/pulls/4', 'gh api -X PUT repos/o/r/topics',
    'R=repos/o/r/labels; gh api -X PATCH $R/1',
    'R=repos/o/r; gh api -X PATCH "${R}/labels/1" --input f',
    'gh api "$URL"', "gh api https://api.github.com/graphql -f query='query { x }'",
    'gh api -X PATCH -X GET repos/o/r/issues/4',
)


@pytest.mark.parametrize("command", REFUSE_CASES)
def test_full_table_refuses(command, fake_gh):
    assert run(command, fake_gh)[0] == 2


@pytest.mark.parametrize("command", ALLOW_CASES)
def test_full_table_allows(command, fake_gh):
    assert run(command, fake_gh)[0] == 0


@pytest.mark.parametrize("command", (
    'gh api -X PATCH repos/a/b/issues/1',
    'gh api repos/a/b/issues/1/comments -f body=x',
    "gh api graphql -f query='mutation { x }'",
    'gh api graphql -f query=@missing.graphql',
    'N=4; gh api -X PATCH repos/a/b/issues/$N',
))
def test_api_write_allows_agent_login(command, fake_gh):
    assert run(command, fake_gh, token="tok-swarm-bot")[0] == 0


@pytest.mark.parametrize("command", (
    'gh api -X PATCH "$URL"',
    'gh api -X DELETE "$URL"',
    "gh api -X PATCH \"$URL\" -f query='{ viewer { login } }'",
    "gh api -X PUT $U -f query='query { x }'",
    "gh api $U -f query='query { x }'",
    "gh api \"$URL\" -f query='query { x }' -f title=x",
    'gh api "$(printf %s "$URL")" -X PATCH',
))
def test_api_write_to_an_address_that_cannot_be_read_is_refused_even_for_the_agent_login(command, fake_gh):
    code, output = run(command, fake_gh, token="tok-swarm-bot")
    assert code == 2 and "cannot be resolved to a host" in output


def test_api_write_to_an_address_with_an_explicit_host_option_is_still_checked_normally(fake_gh):
    assert run('gh api -X PATCH "$URL" --hostname github.com', fake_gh, token="tok-swarm-bot")[0] == 0


@pytest.mark.parametrize("options", ({"operator": ""}, {"token": "unknown-token"}))
def test_api_write_refuses_unresolved_identity(options, fake_gh):
    code, output = run('gh api -X PATCH repos/o/r/issues/4', fake_gh, **options)
    assert code == 2 and "gh api write" in output


@pytest.mark.parametrize("document, refused", (("mutation { x }", True), ("query { x }", False)))
def test_graphql_document_from_file(document, refused, tmp_path, fake_gh):
    source = tmp_path / "document.graphql"
    source.write_text(document)
    assert (run(f"gh api graphql -f query=@{source}", fake_gh)[0] == 2) is refused


def test_graphql_oversize_document_refused(tmp_path, fake_gh):
    source = tmp_path / "large.graphql"
    source.write_text("query { x }" + " " * (1024 * 1024))
    assert run(f"gh api graphql -f query=@{source}", fake_gh)[0] == 2


@pytest.mark.parametrize("command", (
    'gh api --hostname h.example -X PATCH repos/o/r/issues/4',
    'gh api -X PATCH https://h.example/repos/o/r/issues/4',
))
def test_api_write_checks_the_destination_host(command, fake_gh):
    assert run(command, fake_gh, token="tok-swarm-bot")[0] == 2


@pytest.mark.parametrize("command, host", (
    ('gh api -X PATCH https://api.github.com/repos/o/r/issues/4', None),
    ('gh api -X PATCH https://h.example/repos/o/r/issues/4', 'h.example'),
    ('gh api --hostname x.example -X PATCH https://h.example/repos/o/r/issues/4', 'x.example'),
))
def test_api_identity_uses_the_selected_host(command, host, monkeypatch):
    guard = _load_guard()
    seen = []
    monkeypatch.setattr(guard.subprocess, "run", lambda args, **k: seen.append(args) or subprocess.CompletedProcess(args, 0, "swarm-bot", ""))
    assert guard._identity(command.split(), {}, guard.Substitutions()) == ("swarm-bot", "")
    assert seen == [["gh", "api", *(["--hostname", host] if host else []), "user", "--jq", ".login"]]


@pytest.mark.parametrize("piece, count, tail", (
    ("`gh pr view 1`", 7140, ""), ('echo "a << b"\n', 7140, ""), ("$(", 50000, ""), ("gh $(", 20000, ""),
    ("$(gh ", 14000, ")" * 14000), ("`gh x` ", 14000, ""), ("$((", 33000, ""), ("<<A ", 25000, "\ngh pr list\n"),
    ("gh ", 33000, ""), ("gh pr x ", 11000, ""), ("bash ", 10000, "'gh x' " * 6000), ("bash -c 'gh x' ; ", 6000, ""),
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


@pytest.mark.parametrize("command", (
    "GH_TOKEN=tok-operator gh pr merge 4", "env GH_TOKEN=tok-operator gh pr comment 4", "gh pr merge 4 --hostname h.example",
    "GH_TOKEN={OP} gh pr merge 4", "unset GH_TOKEN; gh pr merge 4", "GH_TOKEN= gh pr merge 4",
))
def test_the_command_overrides_the_agent_token_around_it(command, fake_gh):
    assert run(command, fake_gh, token="tok-swarm-bot")[0] == 2


@pytest.mark.parametrize("command", (
    "GH_TOKEN= gh pr merge 4", "GH_TOKEN='' gh issue close 4", "GH_TOKEN=unknown-token gh pr merge 4", "gh pr merge 4",
))
def test_unresolved_identity_refused(command, fake_gh):
    code, output = run(command, fake_gh, token="unknown-token" if command == "gh pr merge 4" else None)
    assert code == 2
    assert "Next step:" in output


@pytest.mark.parametrize("given, code", (
    ({}, 0), ({"operator": ""}, 2), ({"token": "tok-operator", "tool": "Edit"}, 0)))
def test_agent_unknown_operator_and_other_tools(given, code, fake_gh):
    assert run("gh pr create --title x", fake_gh, **{"token": "tok-swarm-bot", **given})[0] == code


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
    'GH_TOKEN="" gh release create v1', 'GH_TOKEN="" gh api repos/o/r/releases -X POST', 'GH_TOKEN="" gh api repos/o/r/labels -f name=x',
    'GH_TOKEN="" gh api repos/o/r/labels/x -iXDELETE', 'GH_TOKEN="" gh api --method=DELETE repos/o/r/labels/x',
))
def test_empty_inline_token_refuses_other_mutations(command, fake_gh):
    code, output = run(command, fake_gh)
    assert code == 2
    assert "token is empty" in output


@pytest.mark.parametrize("command, refused", (
    ("gh -Ro/r pr merge 4", True), ("gh issue close 4", True), ('g"h" p"r" merge 4', True), ("'gh' 'issue' close 4", True),
    ("g\\h pr merge 4", True), ("gh p\\\nr merge 4", True), ("g\\\nh issue close 4", True), ("$'\\x67h' pr merge 4", True),
    ("x=$(/usr/bin/gh pr merge 4", True), ("bash -c \"gh pr merge 4", True), ("GH_TOKEN=x\tgh\tpr\tmerge 4", True),
    ("git status", False), ("gh run list", False), ("gh api repos/o/r/issues/4 -X PATCH", True),
    ('g"h" a"pi" repos/o/r/issues/4 -X PATCH', True), ('g\\h a\\pi repos/o/r/issues/4 -X PATCH', True),
    ("echo high priority", False), ("echo pr", False),
))
def test_an_internal_error_refuses_only_a_covered_call(command, refused, monkeypatch, capsys):
    guard = _load_guard()
    monkeypatch.setattr(guard, "find_violation", lambda command: (_ for _ in ()).throw(RuntimeError("synthetic")))
    monkeypatch.setattr(guard, "read_hook_input", lambda: {"tool_name": "Bash", "tool_input": {"command": command}})
    assert guard.main() == (2 if refused else 0)
    shown = capsys.readouterr()
    if refused:
        answer = json.loads(shown.out)["hookSpecificOutput"]
        action = "gh api write" if "api" in command.replace('"', '').replace('\\', '') else "gh pr/issue call"
        assert answer["permissionDecision"] == "deny" and action in answer["permissionDecisionReason"]
    else:
        assert shown.out == "" and "internal error: RuntimeError" in shown.err


@pytest.mark.parametrize("words, default, host", (
    ("gh pr merge 4", "", None), ("gh pr merge 4 -R o/r", "", None), ("gh pr merge 4 -R h.example/o/r", "", "h.example"),
    ("gh -Rh.example/o/r pr merge 4", "", "h.example"), ("gh pr merge 4 --repo=https://h.example/o/r", "", "h.example"),
    ("gh pr merge 4", "h.example/o/r", "h.example"), ("gh pr merge 4 -R o/r", "h.example/o/r", None),
    ("gh pr merge https://h.example/o/r/pull/4", "", "h.example"), ("gh pr comment 4 -b https://h.example/o/r/pull/4", "", None),
    ("gh --hostname h.example issue close 4", "", "h.example"), ("gh --hostname=h.example issue close 4", "", "h.example"),
    # a value is no option, whatever it looks like, and a flag takes no value
    ("gh pr comment 4 -b --repo=h.example/o/r", "", None), ("gh pr create -t --hostname=h.example -b x", "", None),
    ("gh pr create --title -Rh.example/o/r", "", None), ("gh pr edit 4 --add-label --repo -b h.example/o/r", "", None),
    ("gh pr comment 4 -R h.example/o/r -b --repo=o/r", "", "h.example"), ("gh issue close 4 -c -Ro/r -Rh.example/o/r", "", "h.example"),
    ("gh pr comment 4 -wb --repo=h.example/o/r", "", None), ("gh pr close 4 --comment --repo=h.example/o/r", "", None),
    ("gh issue create -m -Rh.example/o/r", "", None), ("gh pr create -t review -a -Rh.example/o/r", "", None),
    ("gh pr merge 4 -sR h.example/o/r", "", "h.example"), ("gh pr merge 4 -dsRh.example/o/r", "", "h.example"),
    ("gh pr merge -s https://h.example/o/r/pull/4", "", "h.example"), ("gh pr merge -m -R h.example/o/r 4", "", "h.example"),
    ("gh pr review 4 -a -R h.example/o/r", "", "h.example"), ("gh pr review --comment --repo h.example/o/r 4", "", "h.example"),
    ("gh issue develop 4 -c -R=h.example/o/r", "", "h.example"), ("gh pr close -- https://h.example/o/r/pull/4", "", "h.example"),
    ("gh pr close 4 -- -Rh.example/o/r", "", None), ("gh pr comment - -R h.example/o/r -F -", "", "h.example"),
    ("gh pr merge 4 -R git@h.example:o/r", "", "h.example"), ("gh pr merge 4 -R ssh://git@h.example/o/r", "", "h.example"),
))
def test_the_login_is_checked_on_the_host_the_write_goes_to(words, default, host, monkeypatch):
    guard = _load_guard()
    seen = []
    monkeypatch.setattr(guard.subprocess, "run", lambda args, **k: seen.append(args) or subprocess.CompletedProcess(args, 0, "swarm-bot", ""))
    monkeypatch.delenv("GH_REPO", raising=False)
    given = {"GH_TOKEN": "tok-swarm-bot", **({"GH_REPO": default} if default else {})}
    assert guard._identity(words.split(), given, guard.Substitutions()) == ("swarm-bot", "")
    assert seen == [["gh", "api", *(["--hostname", host] if host else []), "user", "--jq", ".login"]]


@pytest.mark.parametrize("command", CHANGED_CASES)
def test_a_changed_account_or_setting_refuses_with_a_way_on(command, fake_gh):
    active = {"extra_env": {"FAKE_ACTIVE": "swarm-bot"}}
    code, output = run(command, fake_gh, **active)
    assert code == 2 and "changes which account" in output and "leave that change out" in output
    assert run("gh pr merge 1", fake_gh, **active)[0] == 0
