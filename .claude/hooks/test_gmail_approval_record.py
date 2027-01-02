"""Tests of lib/gmail_approval.py: one call per approval, none after a close, damaged records."""
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
import gmail_approval as approval  # noqa: E402

SEND = "messages send"
OLD = approval.MAX_AGE + 1


def _open(folder, session="one", tool_id="command", actions=(SEND,)):
    return approval.open_approval(session, tool_id, actions, folder)


def _opens(folder, session="one"):
    try:
        _open(folder, session)
        return True
    except approval.ApprovalOpen:
        return False


def _use(folder, session="one", action=SEND, value="1"):
    return approval.use_approval(action, session, value, folder)


def _edit(path, **fields):
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))


def _age(path, seconds):
    moment = time.time() - seconds
    os.utime(path, (moment, moment))


def _started(call):
    """Start call in a thread, and give it time to reach the lock."""
    results = []
    thread = threading.Thread(target=lambda: results.append(call()))
    thread.start()
    thread.join(0.2)
    return thread, results


def test_one_approval_gives_one_call(tmp_path):
    assert not _use(tmp_path)
    _open(tmp_path)
    for value in (None, "", "0", "true", "1 "):
        assert not _use(tmp_path, value=value)
    assert _use(tmp_path)
    assert not _use(tmp_path)


def test_approval_holds_for_its_session_and_action_only(tmp_path):
    _open(tmp_path)
    for other in ({"session": "two"}, {"session": None}, {"action": "drafts delete"}, {"action": None}, {"action": ""}):
        assert not _use(tmp_path, **other)
    assert _use(tmp_path)


def test_approval_for_any_action_must_say_so_and_covers_one_call(tmp_path):
    _open(tmp_path, actions=[approval.ANY_ACTION])
    assert _use(tmp_path, action="drafts delete")
    assert not _use(tmp_path)


@pytest.mark.parametrize("wrong", [{"session": None}, {"session": ""}, {"session": 7}, {"tool_id": None},
                                   {"tool_id": ""}, {"tool_id": 7},
                                   {"actions": []}, {"actions": [None]}, {"actions": [""]}])
def test_approval_needs_its_ids_and_named_actions(tmp_path, wrong):
    with pytest.raises(ValueError):
        _open(tmp_path, **wrong)
    assert not list(tmp_path.iterdir())


def test_second_approval_waits_for_the_first(tmp_path):
    _open(tmp_path, tool_id="first")
    with pytest.raises(approval.ApprovalOpen, match="still running") as refused:
        _open(tmp_path, tool_id="second")
    assert 0 < refused.value.ends_at - time.time() <= approval.MAX_AGE
    assert not refused.value.damaged
    for other in ("second", ""):
        approval.close_approval("one", other, tmp_path)
        assert not _opens(tmp_path)
    assert _use(tmp_path)
    assert not _opens(tmp_path), "a used approval stays until its command ends"
    approval.close_approval("one", "first", tmp_path)
    assert _opens(tmp_path)


@pytest.mark.parametrize("owner", ["command", None])
def test_closed_approval_gives_no_call(tmp_path, owner):
    _open(tmp_path)
    _open(tmp_path, "two")
    approval.close_approval(None, None, tmp_path)
    approval.close_approval("one", owner, tmp_path)
    assert not _use(tmp_path)
    assert _use(tmp_path, "two")


def test_expired_approval_gives_no_call_and_is_replaced(tmp_path):
    _edit(_open(tmp_path), time=time.time() - OLD)
    assert not _use(tmp_path)
    assert _opens(tmp_path)
    assert _use(tmp_path)


def test_approval_that_expires_during_the_claim_gives_no_call(tmp_path, monkeypatch):
    _open(tmp_path)
    write, now = approval._write, time.time

    def slow(path, record):
        write(path, record)
        monkeypatch.setattr(approval.time, "time", lambda: now() + OLD)

    monkeypatch.setattr(approval, "_write", slow)
    assert _use(tmp_path) is False
    monkeypatch.undo()
    assert not _use(tmp_path)


@pytest.mark.parametrize("back", [0.01, 1, approval.CLOCK_STEP - 1])
def test_slightly_future_approval_gives_no_call(tmp_path, monkeypatch, back):
    """The clock was corrected by some seconds. The approval waits until its date has come, and no second one opens."""
    _open(tmp_path)
    now = time.time()
    monkeypatch.setattr(approval.time, "time", lambda: json.loads(approval._path(tmp_path, "one").read_text())["time"] - back)
    assert not _use(tmp_path)
    assert not _opens(tmp_path)
    monkeypatch.setattr(approval.time, "time", lambda: now)
    assert _use(tmp_path), "the refused use did not take the call"


def _close_by_hand(folder):
    approval.close_approval("one", None, folder)


def _damage_and_close(folder):
    approval._path(folder, "one").write_text("{")
    _close_by_hand(folder)


def _damage_and_replace(folder):
    path = approval._path(folder, "one")
    path.write_text("{")
    _age(path, OLD)
    _open(folder, tool_id="next")


@pytest.mark.parametrize("change", [_close_by_hand, _damage_and_close, _damage_and_replace])
def test_no_call_is_given_after_the_approval_was_taken_away(tmp_path, monkeypatch, change):
    """A use that starts while a close or a replacement is at work finds what that step leaves."""
    _open(tmp_path)
    remove, waiting = approval._remove, []

    def interrupted(path):
        if not waiting:
            waiting.append(_started(lambda: _use(tmp_path)))
            assert waiting[0][1] == [], "the use did not wait for the lock"
        remove(path)

    monkeypatch.setattr(approval, "_remove", interrupted)
    change(tmp_path)
    ((thread, results),) = waiting
    thread.join(5)
    assert results == [change is _damage_and_replace], "only the new approval may give a call"
    assert not _use(tmp_path)


def test_close_waits_for_a_use_that_has_read_the_record(tmp_path, monkeypatch):
    _open(tmp_path)
    read, waiting = approval._read, []

    def interrupted(path, session):
        record = read(path, session)
        if not waiting:
            waiting.append(_started(lambda: _close_by_hand(tmp_path)))
            assert waiting[0][1] == [], "the close did not wait for the lock"
        return record

    monkeypatch.setattr(approval, "_read", interrupted)
    assert _use(tmp_path)
    waiting[0][0].join(5)
    assert waiting[0][1] == [None]
    assert not list(tmp_path.glob("approval-*"))
    assert not _use(tmp_path)


@pytest.mark.parametrize("expired", [False, True])
def test_of_two_at_once_one_opens_and_one_uses(tmp_path, expired):
    with ThreadPoolExecutor(max_workers=2) as pool:
        for _ in range(50):
            _close_by_hand(tmp_path)
            if expired:
                _edit(_open(tmp_path), time=time.time() - OLD)
            assert sorted(pool.map(lambda _: _opens(tmp_path), range(2))) == [False, True]
            assert sorted(pool.map(lambda _: _use(tmp_path), range(2))) == [False, True]
        assert all(pool.map(lambda session: _opens(tmp_path, session), ("two", "three")))


EDITS = {"future": {"time": time.time() + 86400}, "nan": {"time": float("nan")}, "negative": {"time": -1},
         "no time": {"time": None}, "owner": {"tool_use_id": 7}, "no owner": {"tool_use_id": None},
         "empty owner": {"tool_use_id": ""}, "actions": {"actions": [7]}, "no actions": {"actions": None}, "empty actions": {"actions": []},
         "used": {"used": 0}, "not used": {"used": None}, "session": {"session_id": "other"}}
TEXTS = {"json": "{", "array": "[]", "object": "{}", "nested": "[" * 200000, "empty": ""}


def _damage(path, kind):
    if kind in EDITS:
        _edit(path, **EDITS[kind])
    elif kind in TEXTS:
        path.write_text(TEXTS[kind])
    elif kind == "mode":
        path.chmod(0o644)
    else:
        path.unlink()
        if kind == "directory":
            path.mkdir()
            (path / "partial").write_text("x")
        else:
            path.symlink_to(path.with_name("target"))


@pytest.mark.parametrize("kind", [*EDITS, *TEXTS, "mode", "directory", "link"])
def test_damaged_record_blocks_its_session_until_a_close_by_hand(tmp_path, kind):
    bad = _open(tmp_path)
    _open(tmp_path, "two")
    _damage(bad, kind)
    with pytest.raises(approval.DamagedApprovalError):
        _use(tmp_path)
    with pytest.raises(approval.ApprovalOpen, match="is damaged") as refused:
        _open(tmp_path)
    assert refused.value.damaged
    assert refused.value.ends_at == bad.lstat().st_mtime + approval.MAX_AGE
    for ended in ("another", "command", ""):
        approval.close_approval("one", ended, tmp_path)
        assert not _opens(tmp_path)
    assert _use(tmp_path, "two")
    _close_by_hand(tmp_path)
    assert not os.path.lexists(bad)
    assert _opens(tmp_path)
    assert _use(tmp_path)


@pytest.mark.parametrize("kind", ["json", "directory"])
def test_damaged_record_ends_by_itself_after_ten_minutes(tmp_path, kind):
    bad = _open(tmp_path)
    _damage(bad, kind)
    _age(bad, approval.MAX_AGE - 5)
    assert not _opens(tmp_path)
    _age(bad, OLD)
    assert _opens(tmp_path)
    assert _use(tmp_path)


def test_clock_set_back_does_not_block_new_approvals(tmp_path, monkeypatch):
    """The record then comes from the future. It gives no call, and a new approval replaces it."""
    _open(tmp_path)
    now = time.time
    monkeypatch.setattr(approval.time, "time", lambda: now() - 3600)
    with pytest.raises(approval.DamagedApprovalError):
        _use(tmp_path)
    assert _opens(tmp_path)


def test_unreadable_record_gives_no_call_and_can_be_closed(tmp_path, monkeypatch):
    path, original = _open(tmp_path), Path.open

    def unreadable(self, *args, **kwargs):
        if self == path:
            raise PermissionError("synthetic read failure")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", unreadable)
    with pytest.raises(approval.DamagedApprovalError):
        _use(tmp_path)
    _close_by_hand(tmp_path)
    assert not path.exists()


def test_failed_write_gives_no_call(tmp_path, monkeypatch):
    _open(tmp_path)

    def full(*_args):
        raise OSError("synthetic full disk")

    monkeypatch.setattr(approval.os, "replace", full)
    with pytest.raises(OSError):
        _use(tmp_path)


def test_files_are_private_and_hold_no_command(tmp_path):
    folder = tmp_path / "deeper" / "approvals"
    path = _open(folder)
    assert _use(folder)
    assert folder.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600
    assert set(json.loads(path.read_text())) == {"time", "session_id", "tool_use_id", "actions", "used"}
    assert sorted(entry.name for entry in folder.iterdir()) == [path.name, "lock"]


def test_linked_folder_is_refused(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(OSError):
        _open(tmp_path / "link")
    path = _open(tmp_path / "real")
    assert not _use(tmp_path / "link")
    _close_by_hand(tmp_path / "link")
    assert path.exists()


def test_close_removes_old_files_only(tmp_path):
    recent = _open(tmp_path, "two")
    for name in ("approval-old", "new-old"):
        (tmp_path / name).write_text("partial")
        _age(tmp_path / name, OLD)
    (tmp_path / "other").write_text("kept")
    _age(tmp_path / "other", OLD)
    approval.close_approval("one", "command", tmp_path)
    assert {entry.name for entry in tmp_path.iterdir()} == {recent.name, "other", "lock"}
