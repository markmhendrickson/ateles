"""Tests of lib/gmail_call_check.py: which call may run now, and what a refusal says."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
import gmail_approval as approval  # noqa: E402
import gmail_call_check  # noqa: E402

SEND = ["gmail", "users", "messages", "send"]
DELETE = ["gmail", "users", "drafts", "delete"]
FREE = (None, False)
APPROVED = (None, True)


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    """A home of their own, so that no real approval is read or used."""
    monkeypatch.setenv("HOME", str(tmp_path))
    assert tmp_path in approval.state_dir().parents
    return approval.state_dir()


def ask(args=SEND, value="1", session="a"):
    return gmail_call_check.check(args, value, session)


def refused(result, *words):
    reason, used = result
    assert used is False
    assert "\n" not in reason
    for word in words:
        assert word in reason


def allow(session="a", actions=("messages send",)):
    return approval.open_approval(session, "command", list(actions))


@pytest.mark.parametrize("args", [
    [], ["drive", "files", "list"], ["drive", *SEND], ["gmail", "users", "messages", "list"], [*SEND, "--help"],
    ["gmail", "users", "drafts", "create", "--body", "+send"], ["schema", "gmail.users.messages.send"]])
def test_a_call_that_needs_no_approval_is_free_and_uses_none(args):
    allow(actions=[approval.ANY_ACTION])
    assert ask(args) == ask(args, value=None) == ask(args, session=None) == FREE
    assert ask() == APPROVED


@pytest.mark.parametrize("args, name", [
    (SEND, "messages send"), (DELETE, "drafts delete"), (["gmail", "users", "drafts", "update"], "drafts update"),
    (["gmail", "users", "drafts", "send"], "drafts send"), (["gmail", "+reply", "--body", "x"], "gmail helper send"),
    (["--format", *SEND], "messages send")])
def test_without_the_setting_the_reason_names_the_call_and_the_way(args, name):
    refused(ask(args, value=None), f"({name})", "Show the operator", "after their yes", "ATELES_ALLOW_GMAIL_SEND=1 in front of it")


@pytest.mark.parametrize("value", ["", "0", "true", "1 "])
def test_only_the_exact_value_counts_and_another_uses_nothing(value):
    allow()
    refused(ask(value=value), "needs its own approval")
    assert ask() == APPROVED


def test_one_approval_gives_one_call_of_its_kind_in_its_session():
    refused(ask(), "No open approval covers", "(messages send)")
    allow()
    refused(ask(session="b"), "No open approval covers")
    refused(ask(DELETE), "No open approval covers", "(drafts delete)")
    assert ask() == APPROVED
    refused(ask(), "No open approval covers", "one call of the kind", "ten minutes", "Ask the operator again")


@pytest.mark.parametrize("session", [None, ""])
def test_a_call_outside_a_session_is_refused(session):
    allow()
    refused(ask(session=session), "has no session", "Claude or Codex session")
    assert ask() == APPROVED


def test_no_setting_of_this_process_counts(monkeypatch):
    allow()
    monkeypatch.setenv("ATELES_ALLOW_GMAIL_SEND", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "a")
    refused(ask(value=None), "needs its own approval")
    refused(ask(session=None), "has no session")
    assert ask() == APPROVED


def test_a_damaged_record_is_refused():
    allow().write_text("{")
    refused(ask(), "is damaged", "Wait ten minutes", "ask the operator again")
    assert ask(["drive"]) == FREE


def test_a_folder_that_cannot_be_used_is_refused_and_named(folder):
    allow()
    (folder / "lock").unlink()
    (folder / "lock").mkdir()
    refused(ask(), "cannot be used", "Is a directory", f"Check the folder {folder}", "ask the operator again")
    assert ask(["drive"]) == FREE


def test_an_approval_older_than_ten_minutes_gives_no_call(monkeypatch):
    allow()
    now = approval.time.time
    monkeypatch.setattr(approval.time, "time", lambda: now() + approval.MAX_AGE + 1)
    refused(ask(), "No open approval covers", "ten minutes", "Ask the operator again")
    monkeypatch.setattr(approval.time, "time", now)
    assert ask() == APPROVED, "the refusal used nothing"


def test_ten_minutes_that_end_during_the_use_give_no_call(monkeypatch):
    allow()
    answers = iter([True, False])
    monkeypatch.setattr(approval, "_gives_call", lambda moment: next(answers))
    refused(ask(), "No open approval covers", "Ask the operator again")


@pytest.mark.parametrize("state", ["missing", "link", "file"])
def test_a_folder_that_is_none_gives_no_call(folder, state):
    allow()
    aside = folder.with_name("aside")
    folder.rename(aside)
    if state == "link":
        folder.symlink_to(aside)
    elif state == "file":
        folder.write_text("")
    refused(ask(), "No open approval covers", "Ask the operator again")
    if state != "missing":
        folder.unlink()
    aside.rename(folder)
    assert ask() == APPROVED, "the refusal used nothing"


def test_a_record_that_cannot_be_read_counts_as_damaged(monkeypatch):
    record = allow()
    real = Path.open

    def unreadable(path, *args, **settings):
        if path == record:
            raise PermissionError("not readable")
        return real(path, *args, **settings)
    monkeypatch.setattr(Path, "open", unreadable)
    refused(ask(), "is damaged", "Wait ten minutes", "ask the operator again")


def test_a_record_that_cannot_be_written_is_refused_and_stays_open(folder, monkeypatch):
    allow()
    write = approval._write

    def full(*args):
        raise OSError("no space left")
    monkeypatch.setattr(approval, "_write", full)
    refused(ask(), "cannot be used", "no space left", f"Check the folder {folder}", "ask the operator again")
    monkeypatch.setattr(approval, "_write", write)
    assert ask() == APPROVED, "the refusal used nothing"


def test_an_unknown_error_reaches_the_caller(monkeypatch):
    def broken(*args, **settings):
        raise RuntimeError("not foreseen")
    monkeypatch.setattr(gmail_call_check, "use_approval", broken)
    with pytest.raises(RuntimeError, match="not foreseen"):
        ask()
    monkeypatch.setattr(gmail_call_check, "gated_action", broken)
    with pytest.raises(RuntimeError, match="not foreseen"):
        ask(["drive"])
