"""Exercise the GitHub write guard with a controlled gh identity resolver."""
import json
import os
import subprocess
import sys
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


def run(command, fake_gh, *, token=None, github_token=None, operator="operator", tool="Bash"):
    env = os.environ.copy()
    env["PATH"] = str(fake_gh) + os.pathsep + env["PATH"]
    env["APIS_OPERATOR_LOGIN"] = operator
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    if token is not None:
        env["GH_TOKEN"] = token
    if github_token is not None:
        env["GITHUB_TOKEN"] = github_token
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
    assert "verified-identity helper" in output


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
