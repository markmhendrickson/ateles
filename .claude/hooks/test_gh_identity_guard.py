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
    print('operator-token' if args[3] == 'operator' else 'agent-token')
elif 'api' in args and 'user' in args:
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')

    if token not in (None, '', 'operator-token', 'agent-token'):
        sys.exit(1)
    print('operator' if token == 'operator-token' or not token else 'agent')
else:
    sys.exit(1)
""")
    gh.chmod(0o755)
    return tmp_path


def run(command, fake_gh, *, token=None, github_token=None, operator="operator", tool="Bash", extra_env=None):
    env = os.environ.copy()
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
    "GH_TOKEN=operator-token gh pr merge 4",
    "GITHUB_TOKEN=operator-token gh issue close 4",
    "env GH_TOKEN=operator-token gh pr comment 4",
    "gh pr merge 4 --hostname github.example",
    "GH_TOKEN=$(gh auth token --user operator) gh pr merge 4",
    "gh pr merge 4",
))
def test_operator_identity_paths(command, fake_gh):
    assert run(command, fake_gh, token="agent-token" if "GH_TOKEN=" in command and "GITHUB_TOKEN=" not in command else None)[0] == 2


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
    "export GH_TOKEN=operator-token; gh pr merge 4",
))
def test_compounds_and_wrappers_refused(command, fake_gh):
    assert run(command, fake_gh)[0] == 2


def test_agent_token_allowed(fake_gh):
    assert run("gh pr create --title x", fake_gh, token="agent-token")[0] == 0


def test_missing_operator_login_refused(fake_gh):
    assert run("gh pr create --title x", fake_gh, token="agent-token", operator="")[0] == 2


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
    "GH_TOKEN=$(gh auth token --user agent) gh pr merge 4",
    "export GH_TOKEN=$(gh auth token --user agent); gh issue close 4",
    "export GH_TOKEN=$(gh auth token --user agent) && gh pr review 4",
    "GH_TOKEN=operator-token GITHUB_TOKEN=agent-token gh pr merge 4",
))
def test_real_agent_assignment_allowed(command, fake_gh):
    assert run(command, fake_gh)[0] == (2 if "GH_TOKEN=operator-token" in command else 0)


def test_agent_token_through_shell_variable(fake_gh):
    assert run('TOKEN=$(gh auth token --user agent); GH_TOKEN="$TOKEN" gh pr merge 4', fake_gh)[0] == 0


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
