"""Task-state observation boundaries survive polling and process restarts."""

import json

import pytest

from lib.daemon_runtime.task_change_watch import poll_task_changes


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


def test_new_blocked_reason_without_status_change_is_emitted_once(tmp_path):
    cursor = tmp_path / "tasks.json"
    poll_task_changes([{"id": "task-1", "status": "blocked", "blocked_reason": ""}], cursor)
    changed = [{"id": "task-1", "status": "blocked", "blocked_reason": "needs input"}]
    assert poll_task_changes(changed, cursor) == [
        {"id": "task-1", "field": "blocked_reason", "before": "", "after": "needs input"},
    ]
    assert poll_task_changes(changed, cursor) == []
