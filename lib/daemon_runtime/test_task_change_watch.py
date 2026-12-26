"""Task-state observation boundaries survive polling and process restarts."""

import json

import pytest

from lib import task_change_watch
from lib.task_change_watch import poll_task_changes


def test_unchanged_poll_emits_nothing_and_does_not_rewrite_cursor(tmp_path):
    cursor = tmp_path / "tasks.json"
    snapshot = [{"id": "task-1", "status": "executing", "blocked_reason": ""}]

    assert poll_task_changes(snapshot, cursor) == []
    before = cursor.read_bytes()
    assert poll_task_changes(snapshot, cursor) == []
    assert cursor.read_bytes() == before


def test_status_and_new_blocked_reason_are_emitted_once_across_restart(tmp_path):
    cursor = tmp_path / "tasks.json"
    poll_task_changes([{"id": "task-1", "status": "pending", "blocked_reason": ""}], cursor)
    changed = [{"id": "task-1", "status": "blocked", "blocked_reason": "needs input"}]

    assert poll_task_changes(changed, cursor) == [
        {"id": "task-1", "field": "status", "before": "pending", "after": "blocked"},
        {"id": "task-1", "field": "blocked_reason", "before": "", "after": "needs input"},
    ]
    assert poll_task_changes(changed, cursor) == []
    assert json.loads(cursor.read_text())["tasks"]["task-1"]["status"] == "blocked"


def test_unreadable_cursor_fails_closed_without_rebaselining(tmp_path):
    cursor = tmp_path / "tasks.json"
    cursor.write_text("broken")
    with pytest.raises(ValueError, match="cursor"):
        poll_task_changes([{"id": "task-1", "status": "done", "blocked_reason": ""}], cursor)
    assert cursor.read_text() == "broken"


def test_unreadable_cursor_open_failure_fails_closed_without_rebaselining(tmp_path, monkeypatch):
    cursor = tmp_path / "tasks.json"
    baseline = [{"id": "task-1", "status": "pending", "blocked_reason": ""}]
    poll_task_changes(baseline, cursor)
    before = cursor.read_bytes()
    original_open = task_change_watch.os.open

    def fail_cursor_open(path, *args, **kwargs):
        if path == cursor:
            raise OSError("open failed")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(task_change_watch.os, "open", fail_cursor_open)
        with pytest.raises(ValueError, match="unreadable task change cursor"):
            poll_task_changes([{"id": "task-1", "status": "done", "blocked_reason": ""}], cursor)

    assert cursor.read_bytes() == before


def test_new_task_after_baseline_is_persisted_without_transition(tmp_path):
    cursor = tmp_path / "tasks.json"
    task_1 = {"id": "task-1", "status": "pending", "blocked_reason": ""}
    task_2 = {"id": "task-2", "status": "blocked", "blocked_reason": "needs input"}
    assert poll_task_changes([task_1], cursor) == []

    snapshot = [task_1, task_2]
    assert poll_task_changes(snapshot, cursor) == []
    assert json.loads(cursor.read_text())["tasks"]["task-2"] == {
        "status": "blocked", "blocked_reason": "needs input",
    }
    assert poll_task_changes(snapshot, cursor) == []


def test_new_blocked_reason_without_status_change_is_emitted_once(tmp_path):
    cursor = tmp_path / "tasks.json"
    poll_task_changes([{"id": "task-1", "status": "blocked", "blocked_reason": ""}], cursor)
    changed = [{"id": "task-1", "status": "blocked", "blocked_reason": "needs input"}]
    assert poll_task_changes(changed, cursor) == [
        {"id": "task-1", "field": "blocked_reason", "before": "", "after": "needs input"},
    ]
    assert poll_task_changes(changed, cursor) == []


def test_missing_blocked_reason_fails_closed_without_writing_cursor(tmp_path):
    cursor = tmp_path / "tasks.json"
    missing_reason = [{"id": "task-1", "status": "blocked"}]
    with pytest.raises(ValueError, match="blocked_reason"):
        poll_task_changes(missing_reason, cursor)
    assert not cursor.exists()

    poll_task_changes(
        [{"id": "task-1", "status": "blocked", "blocked_reason": "needs input"}], cursor,
    )
    before = cursor.read_bytes()
    with pytest.raises(ValueError, match="blocked_reason"):
        poll_task_changes(missing_reason, cursor)
    assert cursor.read_bytes() == before


@pytest.mark.parametrize("rows", [
    [{"id": "task-1", "status": "done", "blocked_reason": ""},
     {"id": "task-1", "status": "blocked", "blocked_reason": "needs input"}],
    [{"status": "done", "blocked_reason": ""}],
    [{"id": "task-1", "blocked_reason": ""}],
    [{"id": "task-1", "status": "done", "blocked_reason": None}],
    [{"id": "task-1", "status": 1, "blocked_reason": ""}],
    [None],
])
def test_malformed_or_duplicate_snapshot_preserves_cursor(tmp_path, rows):
    cursor = tmp_path / "tasks.json"
    poll_task_changes([{"id": "task-1", "status": "pending", "blocked_reason": ""}], cursor)
    before = cursor.read_bytes()
    with pytest.raises(ValueError):
        poll_task_changes(rows, cursor)
    assert cursor.read_bytes() == before


@pytest.mark.parametrize("payload", [
    '{"version": true, "tasks": {}}',
    '{"version": 1.0, "tasks": {}}',
    '{"version": 1, "version": 1, "tasks": {}}',
    ('{"version": 1, "tasks": {"task-1": {"status": "pending", '
     '"blocked_reason": "", "status": "done"}}}'),
    '{"version": 1, "tasks": {"task-1": {"status": "done"}}}',
])
def test_malformed_cursor_refused_without_replacement(tmp_path, payload):
    cursor = tmp_path / "tasks.json"
    cursor.write_text(payload)
    before = cursor.read_bytes()
    with pytest.raises(ValueError, match="cursor"):
        poll_task_changes([{"id": "task-1", "status": "done", "blocked_reason": ""}], cursor)
    assert cursor.read_bytes() == before


def test_cursor_replace_failure_raises_without_returning_transitions(tmp_path, monkeypatch):
    cursor = tmp_path / "tasks.json"
    poll_task_changes([{"id": "task-1", "status": "pending", "blocked_reason": ""}], cursor)
    before = cursor.read_bytes()

    def fail_replace(_source, _destination):
        raise OSError("replace failed")

    monkeypatch.setattr(task_change_watch.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        poll_task_changes([{"id": "task-1", "status": "done", "blocked_reason": ""}], cursor)
    assert cursor.read_bytes() == before
    assert list(tmp_path.iterdir()) == [cursor]


def test_cursor_write_failure_raises_without_returning_transitions(tmp_path, monkeypatch):
    cursor = tmp_path / "tasks.json"
    poll_task_changes([{"id": "task-1", "status": "pending", "blocked_reason": ""}], cursor)
    before = cursor.read_bytes()

    def fail_sync(_fd):
        raise OSError("sync failed")

    monkeypatch.setattr(task_change_watch.os, "fsync", fail_sync)
    with pytest.raises(OSError, match="sync failed"):
        poll_task_changes([{"id": "task-1", "status": "done", "blocked_reason": ""}], cursor)
    assert cursor.read_bytes() == before
    assert list(tmp_path.iterdir()) == [cursor]
