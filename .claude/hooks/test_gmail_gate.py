"""Tests of the approval record in lib/gmail_gate.py: one use, one open approval per session, damaged records."""
import importlib.util
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "lib"))
import gmail_gate  # noqa: E402

SEND = ["gmail", "users", "messages", "send"]


def _open(folder, session="one", tool_id="command", actions=("messages send",)):
    return gmail_gate.open_approval(session, tool_id, list(actions), folder)


def _try_open(session, folder):
    try:
        _open(folder, session)
        return True
    except gmail_gate.ApprovalOpen:
        return False


def _open_expired(session, folder):
    approval = _open(folder, session)
    value = json.loads(approval.read_text())
    value["time"] -= gmail_gate.MAX_AGE + 1
    approval.write_text(json.dumps(value))
    return value["token"]


def _use(folder, session="one", args=SEND, value="1"):
    return gmail_gate.use_approval(args, session, value, folder)


def test_one_approval_gives_one_call(tmp_path):
    assert not _use(tmp_path)
    _open(tmp_path)
    for value in (None, "", "0", "true", "1 "):
        assert not _use(tmp_path, value=value)
    assert _use(tmp_path)
    assert not _use(tmp_path)


def test_approval_holds_for_its_session_and_action_only(tmp_path):
    _open(tmp_path)
    assert not _use(tmp_path, session="two")
    assert not _use(tmp_path, session=None)
    assert not _use(tmp_path, args=["gmail", "users", "drafts", "delete"])
    assert _use(tmp_path)


def test_approval_without_a_named_action_covers_one_call_of_any_kind(tmp_path):
    _open(tmp_path, actions=())
    assert _use(tmp_path, args=["gmail", "users", "drafts", "delete"])
    assert not _use(tmp_path)


@pytest.mark.parametrize("session", [None, "", 7])
def test_approval_needs_a_session(tmp_path, session):
    with pytest.raises(ValueError):
        _open(tmp_path, session)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("tool_id", [None, "", 7])
def test_other_command_cannot_close_unowned_approval(tmp_path, tool_id):
    """There is none: an approval without the id of its command does not open."""
    with pytest.raises(ValueError, match="needs the ids"):
        _open(tmp_path, tool_id=tool_id)
    assert not list(tmp_path.iterdir())
    _open(tmp_path)
    gmail_gate.close_approval("one", "other", tmp_path)
    assert _use(tmp_path)


def test_claim_crossing_expiry_is_refused(tmp_path, monkeypatch):
    _open(tmp_path)
    rename, now = os.rename, time.time

    def after_a_pause(source, target):
        monkeypatch.setattr(gmail_gate.time, "time", lambda: now() + gmail_gate.MAX_AGE + 1)
        rename(source, target)

    monkeypatch.setattr(gmail_gate.os, "rename", after_a_pause)
    assert _use(tmp_path) is False
    monkeypatch.undo()
    assert not _use(tmp_path)


@pytest.mark.parametrize("damage", ["text", "directory"])
def test_damaged_record_ends_after_ten_minutes_without_a_close(tmp_path, damage):
    approval = _open(tmp_path)
    if damage == "text":
        approval.write_text("{")
    else:
        approval.unlink()
        approval.mkdir()
    for age, opens in ((gmail_gate.MAX_AGE - 5, False), (gmail_gate.MAX_AGE + 1, True)):
        written = time.time() - age
        os.utime(approval, (written, written))
        assert _try_open("one", tmp_path) is opens
    assert _use(tmp_path)
    assert not _use(tmp_path)


def test_clock_set_back_does_not_block_new_approvals(tmp_path, monkeypatch):
    """The record then comes from the future. It gives no right, and a new approval replaces it."""
    approval, now = _open(tmp_path), time.time
    os.utime(approval, (now(), now()))
    monkeypatch.setattr(gmail_gate.time, "time", lambda: now() - 3600)
    with pytest.raises(gmail_gate.DamagedPassError):
        _use(tmp_path)
    assert _try_open("one", tmp_path)
    assert not _try_open("one", tmp_path)
    assert _use(tmp_path)
    assert not _use(tmp_path)


def test_second_approval_is_refused_until_the_first_is_closed(tmp_path):
    _open(tmp_path, tool_id="first")
    with pytest.raises(gmail_gate.ApprovalOpen) as refused:
        _open(tmp_path, tool_id="second")
    assert 0 < refused.value.ends_at - time.time() <= gmail_gate.MAX_AGE
    for other in ("second", ""):
        gmail_gate.close_approval("one", other, tmp_path)
        assert not _try_open("one", tmp_path)
    gmail_gate.close_approval("one", "first", tmp_path)
    assert not _use(tmp_path)
    assert _try_open("one", tmp_path)


def test_close_without_a_tool_id_closes_only_its_session(tmp_path):
    _open(tmp_path, "one", "first")
    _open(tmp_path, "two", "second")
    gmail_gate.close_approval(None, None, tmp_path)
    gmail_gate.close_approval("one", None, tmp_path)
    assert not _use(tmp_path, "one")
    assert _use(tmp_path, "two")


def test_files_are_private_and_hold_no_command(tmp_path):
    folder = tmp_path / "passes"
    approval = _open(folder)
    assert folder.stat().st_mode & 0o777 == 0o700
    assert {path.stat().st_mode & 0o777 for path in folder.glob("[ap]*-*")} == {0o600}
    assert set(json.loads(approval.read_text())) == {"time", "session_id", "tool_use_id", "actions", "token"}


def test_linked_folder_is_refused(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(OSError):
        _open(tmp_path / "link")


def test_open_race_and_independent_sessions(tmp_path):
    for expired, repetitions in ((False, 20), (True, 100)):
        for _ in range(repetitions):
            gmail_gate.close_approval("one", None, tmp_path)
            if expired:
                _open_expired("one", tmp_path)
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(lambda _: _try_open("one", tmp_path), range(2)))
            assert sorted(outcomes) == [False, True]
            record = gmail_gate._read_approval(gmail_gate._approval_path(tmp_path, "one"), "one")
            assert [path.name for path in tmp_path.glob("pass-*")] == ["pass-" + record["token"]]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(pool.map(lambda session: _try_open(session, tmp_path), ("two", "three")))
    assert _use(tmp_path, "two")
    assert _use(tmp_path, "three")


def test_two_calls_at_once_get_one_right(tmp_path):
    for _ in range(50):
        _open(tmp_path)
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(lambda _: _use(tmp_path), range(2))) == [False, True]
        gmail_gate.close_approval("one", None, tmp_path)


def test_record_published_only_after_write(tmp_path, monkeypatch):
    original, seen = gmail_gate.os.replace, []

    def checked(source, target):
        seen.append((json.loads(Path(source).read_text())["session_id"], Path(target).exists()))
        original(source, target)

    monkeypatch.setattr(gmail_gate.os, "replace", checked)
    _open(tmp_path)
    assert seen == [("one", False)]
    assert _use(tmp_path)


def test_reopened_window_does_not_lose_its_pass(tmp_path, monkeypatch):
    _open(tmp_path)
    original = gmail_gate._read_approval

    def replaced(path, session):
        old = original(path, session)
        monkeypatch.setattr(gmail_gate, "_read_approval", original)
        gmail_gate.close_approval("one", None, tmp_path)
        _open(tmp_path)
        return old

    monkeypatch.setattr(gmail_gate, "_read_approval", replaced)
    assert not _use(tmp_path)
    monkeypatch.setattr(gmail_gate, "_read_approval", original)
    assert _use(tmp_path)


def test_expired_record_interleaving_has_one_winner(tmp_path, monkeypatch):
    _open_expired("one", tmp_path)
    original, results = gmail_gate._read_approval, []
    second = threading.Thread(target=lambda: results.append(_try_open("one", tmp_path)))

    def interrupted(path, session):
        record = original(path, session)
        monkeypatch.setattr(gmail_gate, "_read_approval", original)
        second.start()
        second.join(0.2)
        return record

    monkeypatch.setattr(gmail_gate, "_read_approval", interrupted)
    results.append(_try_open("one", tmp_path))
    second.join(5)
    assert sorted(results) == [False, True]
    assert len(list(tmp_path.glob("pass-*"))) == 1


def test_expired_approval_gives_nothing_and_is_replaced(tmp_path):
    token = _open_expired("one", tmp_path)
    assert not _use(tmp_path)
    assert _try_open("one", tmp_path)
    assert not (tmp_path / ("pass-" + token)).exists()
    assert _use(tmp_path)


EDITS = {"time": ("time", time.time() + 86400), "nan": ("time", float("nan")), "negative": ("time", -1),
         "field": ("tool_use_id", 7), "no owner": ("tool_use_id", None), "empty owner": ("tool_use_id", ""), "actions": ("actions", [7]), "token": ("token", "../bad"),
         "session": ("session_id", "other")}
TEXTS = {"json": "{", "array": "[]", "object": "{}", "nested": "[" * 200000}
FIELDS = ("time", "actions", "token", "tool_use_id")


@pytest.mark.parametrize("damage", [*EDITS, *TEXTS, *FIELDS[1:], "no time", "mode", "directory"])
def test_damaged_record_refuses_only_its_session(tmp_path, damage):
    bad = _open(tmp_path, "one", "bad")
    _open(tmp_path, "other", "good")
    value = json.loads(bad.read_text())
    if damage in EDITS:
        key, replacement = EDITS[damage]
        value[key] = replacement
        bad.write_text(json.dumps(value))
    elif damage in TEXTS:
        bad.write_text(TEXTS[damage])
    elif damage == "mode":
        bad.chmod(0o644)
    elif damage == "directory":
        bad.unlink()
        bad.mkdir()
        (bad / "partial").write_text("unreadable")
    else:
        value.pop("time" if damage == "no time" else damage)
        bad.write_text(json.dumps(value))
    with pytest.raises(gmail_gate.DamagedPassError):
        _use(tmp_path)
    with pytest.raises(gmail_gate.ApprovalOpen, match="record of this session is damaged") as refused:
        _open(tmp_path)
    assert refused.value.damaged and refused.value.ends_at == bad.lstat().st_mtime + gmail_gate.MAX_AGE
    assert _use(tmp_path, "other")
    for ended in ("another", "bad", ""):
        gmail_gate.close_approval("one", ended, tmp_path)
        assert not _try_open("one", tmp_path)
    if damage == "json":
        old = time.time() - gmail_gate.MAX_AGE - 1
        os.utime(bad, (old, old))
        gmail_gate.close_approval("one", "another", tmp_path)
    else:
        gmail_gate.close_approval("one", None, tmp_path)
    assert not bad.exists()
    assert _try_open("one", tmp_path)


@pytest.mark.parametrize("damage", ["directory", "link", "mode"])
def test_damaged_pass_gives_no_call(tmp_path, damage):
    approval = _open(tmp_path)
    right = tmp_path / ("pass-" + json.loads(approval.read_text())["token"])
    if damage == "mode":
        right.chmod(0o644)
    else:
        right.unlink()
        if damage == "directory":
            right.mkdir()
        else:
            target = tmp_path / "target"
            target.write_text("kept")
            target.chmod(0o600)
            right.symlink_to(target)
    with pytest.raises(gmail_gate.DamagedPassError):
        _use(tmp_path)
    assert not _use(tmp_path)
    assert damage != "link" or (tmp_path / "target").read_text() == "kept"
    assert not list(tmp_path.glob("claimed-*"))


def test_unreadable_record_fails_closed_and_closes(tmp_path, monkeypatch):
    approval = _open(tmp_path)
    original = Path.open

    def unreadable(path, *args, **kwargs):
        if path == approval:
            raise PermissionError("synthetic read failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", unreadable)
    with pytest.raises(gmail_gate.DamagedPassError):
        _use(tmp_path)
    gmail_gate.close_approval("one", None, tmp_path)
    assert not approval.exists()


def test_cleanup_of_old_files(tmp_path):
    old = time.time() - gmail_gate.MAX_AGE - 1
    for prefix in ("approval-", "pass-", "new-", "claimed-"):
        path = tmp_path / (prefix + "stale")
        path.write_text("partial")
        os.utime(path, (old, old))
    gmail_gate.close_approval("one", None, tmp_path)
    assert [path.name for path in tmp_path.iterdir()] == ["lock"]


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
])
def test_reads_and_previews_are_not_gated(args):
    assert not gmail_gate.is_gated_call(args)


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
    *((["gmail", helper], "gmail helper send") for helper in ("+send", "+reply", "+reply-all", "+forward")),
])
def test_gated_calls_are_named(args, label):
    assert gmail_gate.gated_action(args) == label


def test_same_calls_as_the_hook():
    """The hook has its own list until it reads this one; both must name the same calls."""
    path = ROOT / ".claude/hooks/gmail_send_gate.py"
    spec = importlib.util.spec_from_file_location("gmail_send_gate_list", path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    assert [call[:2] for call in hook.GATED_CALLS] == [call[:2] for call in gmail_gate.GATED_CALLS]
