#!/usr/bin/env python3
"""Exercise gh_identity_guard.py against block/allow cases.

The hazard: `GH_TOKEN=""` (empty but SET) is not "no token" to `gh` — it
silently falls back to the ambient keyring identity instead of erroring,
which is how a PR landed under the operator's own account instead of the
intended agent's. This hook catches the literal empty-token-prefix shape on
a mutating `gh` call at PreToolUse, before the network round-trip;
execution/scripts/verify_gh_identity.py is the authoritative live check for
everywhere else (daemons, scripts) that a shell-command pattern can't see.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = str(Path(__file__).with_name("gh_identity_guard.py"))

BLOCK = [
    ("empty GH_TOKEN, double-quoted, pr create", 'GH_TOKEN="" gh pr create --title x --body-file b.md'),
    ("empty GH_TOKEN, single-quoted, pr create", "GH_TOKEN='' gh pr create --title x"),
    ("GH_TOKEN= with nothing after, pr create", "GH_TOKEN= gh pr create --title x"),
    ("empty GITHUB_TOKEN, pr merge", 'GITHUB_TOKEN="" gh pr merge 123 --squash'),
    ("empty GH_TOKEN, issue create", 'GH_TOKEN="" gh issue create --title x --body y'),
    ("empty GH_TOKEN, issue comment", 'GH_TOKEN="" gh issue comment 5 --body hi'),
    ("empty GH_TOKEN, release create", 'GH_TOKEN="" gh release create v1.0.0'),
    ("empty GH_TOKEN, api POST via -X", 'GH_TOKEN="" gh api repos/o/r/issues -X POST -f title=x'),
    ("empty GH_TOKEN, api POST via --method", 'GH_TOKEN="" gh api repos/o/r/issues --method POST -f title=x'),
    ("empty GH_TOKEN with env prefix form", 'env GH_TOKEN="" gh pr create --title x'),
    ("hidden after innocuous first segment", 'echo staging && GH_TOKEN="" gh pr create --title x'),
    ("hidden after cd", 'cd /tmp && GH_TOKEN="" gh pr create --title x'),
    ("multiple segments, violation last", 'echo a; echo b; GH_TOKEN="" gh pr merge 1'),
    ("newline-separated segments", 'echo a\nGH_TOKEN="" gh pr create --title x'),
]

ALLOW = [
    ("valid-looking token, pr create", "GH_TOKEN=ghp_realvaluehere1234567890 gh pr create --title x"),
    ("empty token but read-only pr view", 'GH_TOKEN="" gh pr view 123'),
    ("empty token but read-only pr list", 'GH_TOKEN="" gh pr list'),
    ("empty token but read-only issue view", 'GH_TOKEN="" gh issue view 5'),
    ("empty token but api GET (no mutating verb)", 'GH_TOKEN="" gh api repos/o/r/issues'),
    ("empty token but auth status", 'GH_TOKEN="" gh auth status'),
    ("empty token, no gh at all", 'GH_TOKEN="" echo hello'),
    ("no gh mentioned", "echo hello world"),
    ("commit message documenting the hazard", 'git commit -m "fix: block GH_TOKEN=\\"\\" gh pr create"'),
    ("real token present, unrelated later segment", "GH_TOKEN=ghp_x gh pr create --title x && echo done"),
]


def run(command, tool="Bash"):
    payload = json.dumps({"tool_name": tool, "tool_input": {"command": command}})
    p = subprocess.run(
        [sys.executable, HOOK],
        input=payload,
        capture_output=True,
        text=True,
    )
    return p.returncode


@pytest.mark.parametrize("label,cmd", BLOCK, ids=[label for label, _ in BLOCK])
def test_block_empty_token_mutating_gh(label, cmd):
    assert run(cmd) == 2, label


@pytest.mark.parametrize("label,cmd", ALLOW, ids=[label for label, _ in ALLOW])
def test_allow_safe_or_read_only(label, cmd):
    assert run(cmd) == 0, label


def test_non_bash_tool_is_ignored():
    assert run('GH_TOKEN="" gh pr create --title x', tool="Edit") == 0


def test_malformed_json_fail_open():
    p = subprocess.run(
        [sys.executable, HOOK], input="not json", capture_output=True, text=True
    )
    assert p.returncode == 0


def test_empty_stdin_fail_open():
    p = subprocess.run(
        [sys.executable, HOOK], input="", capture_output=True, text=True
    )
    assert p.returncode == 0


def test_missing_tool_input_fail_open():
    p = subprocess.run(
        [sys.executable, HOOK],
        input=json.dumps({"tool_name": "Bash"}),
        capture_output=True,
        text=True,
    )
    assert p.returncode == 0


REVIEW_BLOCK = [
    ("pr approval", "gh pr review 4 --approve", "gh pr review"),
    ("pr request changes", "gh pr review 4 --request-changes", "gh pr review"),
    ("pr comment", "gh pr review 4 --comment", "gh pr review"),
    ("pr review repo flag", "gh -R owner/repo pr review 4 --approve", "gh pr review"),
    ("pr review multiple global flags", "gh -R owner/repo --hostname github.com pr review 4 --approve", "gh pr review"),
    ("pr review absolute binary", "/usr/bin/gh pr review 4 --approve", "gh pr review"),
    ("pr review env wrapper", "env FOO=bar gh pr review 4 --approve", "gh pr review"),
    ("pr review shell wrapper", "bash -c 'gh pr review 4 --approve'", "gh pr review"),
    ("pr review argv wrapper", "python3 -c \"subprocess.run(['gh','pr','review','4'])\"", "gh pr review"),
    ("pr review substitution", "$(gh pr review 4 --approve)", "gh pr review"),
    ("pr review inside echo substitution", "echo $(gh pr review 4 --approve)", "gh pr review"),
    ("selected outer echo with nested review", 'GH_TOKEN="$(gh auth token --user ateles-agent)" echo $(gh pr review 4 --approve)', "gh pr review"),
    ("selected outer conditional", 'GH_TOKEN="$(gh auth token --user ateles-agent)" echo ok || gh pr review 4 --approve', "gh pr review"),
    ("selected outer and", 'GH_TOKEN="$(gh auth token --user ateles-agent)" echo ok && gh pr review 4 --approve', "gh pr review"),
    ("selected outer background", 'GH_TOKEN="$(gh auth token --user ateles-agent)" echo ok & gh pr review 4 --approve', "gh pr review"),
    ("selected outer pipeline", 'GH_TOKEN="$(gh auth token --user ateles-agent)" echo ok | gh pr review 4 --approve', "gh pr review"),
    ("selected outer subshell", 'GH_TOKEN="$(gh auth token --user ateles-agent)" echo ok; (gh pr review 4 --approve)', "gh pr review"),
    ("selected outer backticks", 'GH_TOKEN="$(gh auth token --user ateles-agent)" echo `gh pr review 4 --approve`', "gh pr review"),
    ("review in quoted shell command", "bash -c 'gh pr review 4 --approve'", "gh pr review"),
    ("review in here document", "bash <<'EOF'\ngh pr review 4 --approve\nEOF", "gh pr review"),
    ("generated command piped to shell", "printf 'gh pr review 4 --approve' | bash", "gh pr review"),
    ("generated command assembled for shell", "printf '%s %s %s' g h 'pr review 4' | bash", "generated shell command"),
    ("generated command substitution for shell", "bash -c \"$(printf '%s %s %s' g h 'pr review 4')\"", "generated shell command"),
    ("unlabelled token merge", "GH_TOKEN=ghp_realvaluehere1234567890 gh pr merge 4 --squash", "gh pr merge"),
    ("merge in command substitution", 'GH_TOKEN="$(gh auth token --user ateles-agent)" echo $(gh pr merge 4 --squash)', "gh pr merge"),
    ("merge in quoted shell command", "bash -c 'gh pr merge 4 --squash'", "gh pr merge"),
    ("merge in here document", "bash <<'EOF'\ngh pr merge 4 --squash\nEOF", "gh pr merge"),
    ("pr review backticks", "`gh pr review 4 --approve`", "gh pr review"),
    ("pr review split quotes", "g'h' p'r' re'view' 4 --approve", "gh pr review"),
    ("pr review escaped letters", r"g\h pr re\view 4 --approve", "gh pr review"),
    ("pr review continuation", "gh pr \\\n review 4 --approve", "gh pr review"),
    ("pr review after and", "echo ok && gh pr review 4 --approve", "gh pr review"),
    ("pr review after semicolon", "echo ok ; gh pr review 4 --approve", "gh pr review"),
    ("pr review after pipe", "echo ok | gh pr review 4 --approve", "gh pr review"),
    ("pr review after newline", "echo ok\ngh pr review 4 --approve", "gh pr review"),
    ("agent selection after invocation", 'gh pr review 4 --approve GH_TOKEN="$(gh auth token --user ateles-agent)"', "gh pr review"),
    ("api create review", "gh api repos/o/r/pulls/4/reviews -f event=APPROVE", "review REST"),
    ("api multiple global flags", "gh -R owner/repo --hostname github.com api repos/o/r/pulls/4/reviews -f event=APPROVE", "review REST"),
    ("api argv wrapper", "python3 -c \"subprocess.run(['gh','api','repos/o/r/pulls/4/reviews','-f','event=APPROVE'])\"", "review REST"),
    ("api submit review", "gh api -X POST repos/o/r/pulls/4/reviews/8/events", "review REST"),
    ("api dismiss review", "gh api repos/o/r/pulls/4/reviews/8/dismissals --method PUT", "review REST"),
    ("api edit pending review", "gh api repos/o/r/pulls/4/reviews/8 -X PATCH", "review REST"),
    ("api pending endpoint", "gh api repos/o/r/pulls/4/pending_reviews -F body=@note", "review REST"),
    ("graphql add review", "gh api graphql -f query='mutation { addPullRequestReview(input: {}) { clientMutationId }}'", "GraphQL"),
    ("graphql multiple global flags", "gh -R owner/repo --hostname github.com api graphql -f query='mutation { addPullRequestReview(input: {}) { clientMutationId }}'", "GraphQL"),
    ("graphql add thread", "gh api graphql -f query='mutation { addPullRequestReviewThread(input: {}) { clientMutationId }}'", "GraphQL"),
    ("graphql submit", "gh api graphql -f query='mutation { submitPullRequestReview(input: {}) { clientMutationId }}'", "GraphQL"),
    ("graphql update", "gh api graphql -f query='mutation { updatePullRequestReview(input: {}) { clientMutationId }}'", "GraphQL"),
    ("graphql dismiss", "gh api graphql -f query='mutation { dismissPullRequestReview(input: {}) { clientMutationId }}'", "GraphQL"),
    ("graphql stdin pipe", "printf 'mutation { submitPullRequestReview }' | gh api graphql --input -", "GraphQL"),
]


@pytest.mark.parametrize("label,cmd,path", REVIEW_BLOCK, ids=[row[0] for row in REVIEW_BLOCK])
def test_review_write_refused_and_logged(label, cmd, path, tmp_path):
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
    child_env = dict(os.environ, CLAUDE_PROJECT_DIR=str(tmp_path))
    result = subprocess.run([sys.executable, HOOK], input=payload, capture_output=True, text=True, env=child_env)
    assert result.returncode == 2, label
    reason = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert path in reason
    assert "ateles-agent" in reason
    log_path = tmp_path / ".claude" / ".session_state" / "gh_review_refusals.log"
    lines = log_path.read_text().splitlines()
    assert len(lines) == 1
    assert path in lines[0]
    assert "GH_TOKEN" not in lines[0]


@pytest.mark.parametrize("cmd", [
    "gh pr view 4 --json reviews",
    "gh api repos/o/r/pulls/4/reviews",
    "gh api -X GET repos/o/r/pulls/4/reviews/8",
    'GH_TOKEN="$(gh auth token --user ateles-agent)" gh pr review 4 --approve',
    'GH_TOKEN="$(gh auth token --user ateles-agent)" gh pr merge 4 --squash',
    "python3 execution/scripts/approve_pr_as_app.py --repo o/r --pr 4 --apply",
    "GH_TOKEN= gh api repos/o/r/pulls/4/reviews",
])
def test_review_read_or_selected_agent_route_allowed(cmd):
    assert run(cmd) == 0


def test_review_graphql_file_and_stdin(tmp_path):
    source = tmp_path / "review.graphql"
    source.write_text("mutation { dismissPullRequestReview(input: {}) { clientMutationId }}")
    cases = (
        f"gh api graphql -f query=@{source}",
        f"gh api graphql -F query=@{source}",
        f"gh api graphql --input {source}",
        f"gh api graphql < {source}",
        "gh api graphql --input -",
    )
    child_env = dict(os.environ, CLAUDE_PROJECT_DIR=str(tmp_path))
    for cmd in cases:
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
        result = subprocess.run([sys.executable, HOOK], input=payload, capture_output=True, text=True, env=child_env)
        assert result.returncode == 2, cmd
        assert "GraphQL" in result.stdout
    log_path = tmp_path / ".claude" / ".session_state" / "gh_review_refusals.log"
    assert len(log_path.read_text().splitlines()) == len(cases)


def test_review_graphql_unreadable_input_is_refused(monkeypatch, tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("gh_identity_guard", HOOK)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    source = tmp_path / "review.graphql"
    source.write_text("mutation { submitPullRequestReview(input: {}) }")
    original = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == source:
            raise OSError("unreadable input")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    assert guard.find_review_violation(f"gh api graphql -f query=@{source}", str(tmp_path)) == "GraphQL review input of unknown contents"


def test_refusal_log_failure_does_not_allow_review(monkeypatch, capsys):
    import importlib.util

    spec = importlib.util.spec_from_file_location("gh_identity_guard", HOOK)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    monkeypatch.setattr(guard, "read_hook_input", lambda: {"tool_name": "Bash", "tool_input": {"command": "gh pr review 4 --approve"}})
    monkeypatch.setattr(guard, "log_refusal", lambda path: (_ for _ in ()).throw(OSError("unwritable log")))
    assert guard.main() == 2
    assert "gh pr review" in capsys.readouterr().out


def test_empty_token_refused_even_when_review_classification_fails(monkeypatch, capsys):
    import importlib.util

    spec = importlib.util.spec_from_file_location("gh_identity_guard", HOOK)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    monkeypatch.setattr(guard, "read_hook_input", lambda: {"tool_name": "Bash", "tool_input": {"command": 'GH_TOKEN="" gh pr review 4 --approve'}})
    monkeypatch.setattr(guard, "find_review_violation", lambda *args: (_ for _ in ()).throw(OSError("unreadable input")))
    assert guard.main() == 2
    assert "EMPTY GH_TOKEN" in capsys.readouterr().out


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
