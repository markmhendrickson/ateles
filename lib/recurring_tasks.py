"""Which recurring tasks of the operator are due soon?

Read only, and without a guess: an answer of Neotoma that is damaged or not
complete is an error, never a shorter list. A task whose due date or audience
cannot be read is not left out in silence either: `due_soon` names it.

No text of an error holds a stored value besides the id of a task, and no error
keeps the failure that led to it, because that one's text can.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date

from lib.daemon_runtime.task_lifecycle import is_backlog, is_terminal

MOST = 500  # the most tasks that Neotoma returns with their fields in one answer
_ID = re.compile(r"ent_[0-9a-z_]{1,60}")
_KINDS = (TimeoutError, ConnectionError, OSError, ValueError)  # the ones that an error may name, the narrowest first


class IncompleteRead(RuntimeError):
    """The recurring tasks could not be read completely."""


@dataclass(frozen=True)
class RecurringTask:
    """One task as stored. `due_date` and `audience` can be missing or unreadable."""

    id: str
    title: str
    status: str
    due_date: object = None
    audience: object = None


def day(value: object) -> date | None:
    """The day that is written as YYYY-MM-DD and nothing else, or None."""
    try:
        found = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return found if found and found.isoformat() == value else None


def _task(row: object) -> RecurringTask:
    """The task in one row, or an error when a field that every recurring task has is missing."""
    if not isinstance(row, dict) or not isinstance(row.get("entity_id"), str) or not _ID.fullmatch(row["entity_id"]):
        raise IncompleteRead("Neotoma returned a recurring task without a usable id")
    fields = row.get("snapshot")
    if not isinstance(fields, dict):
        raise IncompleteRead(f"Neotoma returned a recurring task without its fields: {row['entity_id']}")
    if isinstance(fields.get("snapshot"), dict):
        fields = fields["snapshot"]
    if not all(isinstance(fields.get(name), str) and fields[name].strip() for name in ("title", "status", "recurrence")):
        raise IncompleteRead(f"Neotoma returned a damaged recurring task: {row['entity_id']}")
    # A field that the task type does not declare comes beside the others.
    beside = row.get("raw_fragments") if isinstance(row.get("raw_fragments"), dict) else {}
    audience = fields["audience"] if "audience" in fields else beside.get("audience")
    return RecurringTask(row["entity_id"], " ".join(fields["title"].split()), fields["status"], fields.get("due_date"), audience)


def recurring_tasks(ask: Callable[..., object]) -> list[RecurringTask]:
    """All tasks with a recurrence. `ask(method, path, body)` puts one question to Neotoma.

    One question: a filtered list has no cursor, and reading it in parts can lose
    a task when another session writes in between.
    """
    failure = None
    try:
        answer = ask("POST", "/entities/query", {
            "entity_type": "task",
            "snapshot_filters": {"recurrence": {"op": "gt", "value": ""}},
            "include_snapshots": True,
            "limit": MOST,
        })
    except Exception as exc:  # noqa: BLE001 - its text, and the name of a type of its own, can hold what Neotoma answered
        failure = next((kind.__name__ for kind in _KINDS if isinstance(exc, kind)), "another failure")
    if failure:  # raised only here, outside the block above: inside it, Python would keep the original failure with this error
        raise IncompleteRead(f"Neotoma could not be asked for the recurring tasks: {failure}")
    rows = answer.get("entities") if isinstance(answer, dict) and "error" not in answer else None
    # The type counts too: in Python, true is equal to 1.
    if not isinstance(rows, list) or type(answer.get("total")) is not int or answer["total"] != len(rows):
        raise IncompleteRead("Neotoma did not return the complete list of recurring tasks")
    tasks = [_task(row) for row in rows]
    ids = [task.id for task in tasks]
    if twice := sorted({i for i in ids if ids.count(i) > 1}):
        raise IncompleteRead(f"Neotoma returned a recurring task twice: {', '.join(twice)}")
    return tasks


def due_soon(tasks: Iterable[RecurringTask], today: date, days: int) -> tuple[list[tuple[date, RecurringTask]], list[tuple[str, str]]]:
    """The open tasks of the operator due from today to `days` later, and the ones that cannot be judged.

    The second list holds the id of each such task and the name of the field that
    cannot be read. Finished tasks and those that planning has parked are in
    neither list. A task without an audience belongs to an agent. A status that
    is not known counts as open: a reminder too many is better than none.
    """
    soon, unclear = [], []
    for task in tasks:
        if is_terminal(task.status) or is_backlog(task.status):
            continue
        audience = "agent" if task.audience is None else task.audience.strip().lower() if isinstance(task.audience, str) else ""
        if audience == "agent":
            continue
        due = day(task.due_date)
        if audience != "human":
            unclear.append((task.id, "audience"))
        elif due is None:
            unclear.append((task.id, "due_date"))
        elif 0 <= (due - today).days <= days:
            soon.append((due, task))
    return sorted(soon, key=lambda pair: (pair[0], pair[1].title, pair[1].id)), unclear
