"""Model-free, disk-backed change detection for complete task-list snapshots.

This module compares observations only. It neither schedules polls nor delivers
transitions. The caller must pass a complete snapshot for its fixed task scope;
advancing a cursor from a partial page would lose the observation boundary.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Iterable, Mapping


def _snapshot(rows: Iterable[Mapping[str, object]]) -> dict[str, dict[str, str]]:
    tasks: dict[str, dict[str, str]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("task snapshot row must be a mapping")
        task_id = row.get("id")
        status = row.get("status")
        reason = row.get("blocked_reason")
        if (not isinstance(task_id, str) or not task_id
                or not isinstance(status, str) or not status
                or not isinstance(reason, str)):
            raise ValueError("task snapshot needs id, status and string blocked_reason")
        if task_id in tasks:
            raise ValueError(f"duplicate task id in snapshot: {task_id}")
        tasks[task_id] = {"status": status, "blocked_reason": reason}
    return tasks


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key in task change cursor: {key}")
        result[key] = value
    return result


def _read_cursor(path: Path) -> dict[str, dict[str, str]] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("task change cursor is not a regular file")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as handle:
            data = json.load(handle, object_pairs_hook=_unique_object)
        if (not isinstance(data, dict)
                or type(data.get("version")) is not int
                or data["version"] != 1):
            raise ValueError("unsupported task change cursor")
        tasks = data.get("tasks")
        if not isinstance(tasks, dict):
            raise ValueError("invalid task change cursor")
        try:
            return _snapshot(dict(id=task_id, **state) for task_id, state in tasks.items())
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid task change cursor") from exc
    except (OSError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("unreadable task change cursor") from exc


def _write_cursor(path: Path, tasks: dict[str, dict[str, str]]) -> None:
    """Checkpoint the observation boundary before returning transitions."""
    payload = json.dumps({"version": 1, "tasks": tasks}, sort_keys=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def poll_task_changes(
    rows: Iterable[Mapping[str, object]], cursor_path: str | Path,
) -> list[dict[str, str]]:
    """Return status changes and newly set blocked reasons since the last poll.

    The first complete snapshot establishes a baseline. New task ids in later
    snapshots also establish their own baseline. A repeated observation emits
    nothing. A malformed cursor or snapshot raises without replacing state.
    """
    path = Path(cursor_path)
    current = _snapshot(rows)
    previous = _read_cursor(path)
    if previous == current:
        return []

    transitions: list[dict[str, str]] = []
    if previous is not None:
        for task_id, state in current.items():
            before = previous.get(task_id)
            if before is None:
                continue
            if before["status"] != state["status"]:
                transitions.append({"id": task_id, "field": "status",
                                    "before": before["status"], "after": state["status"]})
            if state["blocked_reason"] and before["blocked_reason"] != state["blocked_reason"]:
                transitions.append({"id": task_id, "field": "blocked_reason",
                                    "before": before["blocked_reason"],
                                    "after": state["blocked_reason"]})

    _write_cursor(path, current)
    return transitions
