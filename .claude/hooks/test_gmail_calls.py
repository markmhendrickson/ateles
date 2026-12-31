"""Tests of lib/gmail_calls.py: which calls of the Gmail client need an approval."""
import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "lib"))
import gmail_calls  # noqa: E402

SEND = ["gmail", "users", "messages", "send"]


@pytest.mark.parametrize("args", [
    ["drive", "files", "list"], ["gmail", "--unknown", "users", "drafts", "create"],
    ["gmail", "users", "drafts", "create", "--body", "+send"], SEND + ["--help"], SEND + ["--dry-run"],
    ["gmail", "users", "messages", "list", "--page-all"], ["gmail", "users", "messages", "list", "--page-limit", "3"],
    ["gmail", "+triage", "--max", "5", "--query", "x", "--labels"], ["gmail", "+read", "--id", "1", "--headers", "--html"],
    ["gmail", "users", "messages", "attachments", "get", "--output", "f"],
    ["gmail", "users", "messages", "attachments", "get", "-o", "f"],
    ["gmail", "users", "drafts", "create", "--upload", "f"], ["gmail", "users", "drafts", "create", "--raw", "f"],
    ["gmail", "+watch", "--project", "p"], ["gmail", "+send", "--html", "--dry-run"],
    ["gmail:v1", "users", "messages", "list", "--page-all"], ["gmail", "users", "drafts", "create", "--mystery", "value"],
    ["--dry-run", *SEND], ["--format", "gmail", "json", "users", "messages", "list"], ["--format", "gmail", "json", "+send", "--dry-run"],
    ["--api-version", "v1", "gmail", "users", "messages", "list", "--query", "send"],
    ["--format", "gmail"], ["--api-version"], ["--"], [],
    # another service, whatever its words are
    ["drive", *SEND], ["drive", "files", "list", "--query", *SEND], ["--api-version", "v3", "drive", *SEND],
    ["--api-version=v3", "drive", *SEND], ["--page-all", "drive", *SEND], ["--api-version", "gmail", "drive", "users", "messages", "send"],
])
def test_reads_and_previews_are_not_gated(args):
    assert not gmail_calls.is_gated_call(args)


@pytest.mark.parametrize("args, label", [
    (SEND, "messages send"), (["gmail:v1", "users", "messages", "send"], "messages send"),
    (SEND + ["--body", "--dry-run"], "messages send"), (SEND + ["--body", "--help"], "messages send"),
    (SEND + ["--", "--help"], "messages send"), (SEND + ["--", "--dry-run"], "messages send"),
    (SEND + ["--unknown", "--dry-run"], "messages send"), (SEND + ["--unknown", "--help"], "messages send"),
    (SEND + ["--mystery", "value"], "messages send"),
    (["--verbose", "gmail", "users", "--format", "x", "drafts", "delete"], "drafts delete"),
    (["gmail", "users", "drafts", "delete", "--format", "json"], "drafts delete"),
    (["--unknown", "value", "gmail", "users", "drafts", "send"], "drafts send"),
    (["gmail", "users", "drafts", "update"], "drafts update"),
    # gws takes the word after an option as the service, except after --api-version
    (["--format", *SEND], "messages send"), (["--format", "gmail", "json", "users", "messages", "send"], "messages send"),
    (["--format", "gmail:v1", "json", "users", "drafts", "delete"], "drafts delete"),
    (["--api-version", "v1", "--output", "gmail", "f", "users", "drafts", "update"], "drafts update"),
    (["--format", "gmail", "+reply"], "gmail helper send"), (["--format", "gmail", "json", "+reply"], "gmail helper send"),
    (["--subject", "gmail", "--dry-run", "users", "messages", "send"], "messages send"),
    (["--api-version", "v1", *SEND], "messages send"), (["--api-version=v1", *SEND], "messages send"),
    (["--api-version", "gmail", *SEND], "messages send"), (["--format", "json", *SEND], "messages send"),
    (["-v", *SEND], "messages send"), (["-o", *SEND], "messages send"), (["--", *SEND], "messages send"),
    *((["gmail", helper], "gmail helper send") for helper in ("+send", "+reply", "+reply-all", "+forward")),
])
def test_gated_calls_are_named(args, label):
    assert gmail_calls.gated_action(args) == label


def test_same_calls_as_the_hook():
    """The hook has its own list until it reads this one; both must have the same calls, word for word, and helpers."""
    path = ROOT / ".claude/hooks/gmail_send_gate.py"
    spec = importlib.util.spec_from_file_location("gmail_send_gate_list", path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    assert ([(words, name) for words, name, _ in hook.GATED_CALLS]
            == [(words, name) for words, name, _ in gmail_calls.GATED_CALLS])
    helpers = re.fullmatch(r"\\\+\(\?:(.+)\)\\b", hook.WORD["+"].pattern).group(1).split("|")
    assert {"+" + helper for helper in helpers} == gmail_calls.HELPERS
