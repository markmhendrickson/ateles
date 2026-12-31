#!/usr/bin/env python3
"""Close one instance of a recurring task and create the next one.

Design: docs/foundation/work_model.md, "A recurring task is one live instance,
and its completion creates the next". The order is the rule: the next task is
created, linked with FOLLOWS and read back, and only then is this one closed. If
a step fails, this task stays open and the same command can be run again: it
finds the next task that is already there and creates no second one.

    complete_recurring_task.py ent_...                shows what would happen
    complete_recurring_task.py ent_... --apply        does it
    ... --not-done                                    this occurrence did not happen

Exit codes: 0 done (or shown), 1 refused or failed. Output names ids, dates and
the rule, never the text of a task. Two kinds of task are refused. A payment task,
because the payment run moves it. And a task that no person and no session holds:
the dispatcher starts a new task at once, whatever its due date, so the next one
would run too early and could go round without end.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from execution.daemons.apis import routing  # noqa: E402
from execution.scripts.metrics import neotoma_io  # noqa: E402
from lib.capabilities import neotoma_http  # noqa: E402
from lib.daemon_runtime.task_lifecycle import TaskStatus, is_terminal, normalize  # noqa: E402
from lib.recurrence import RecurrenceError, next_due  # noqa: E402

Requester = Callable[..., "dict[str, Any]"]

# What the next task takes over. Everything else, such as notes, results and
# approvals, belongs to the one occurrence.
COPIED = ("title", "description", "recurrence", "domain", "priority", "urgency", "assigned_to", "owner",
          "action_type", "repository", "tags", "scope", "location")
PAYMENT = ("payment_method", "payment_approved", "payment_event_id", "amount_eur_override",
           "beneficiary_entity_id", "beneficiary_name", "beneficiary_kind")
_ID = re.compile(r"ent_[0-9a-f]{24}")


class Refused(RuntimeError):
    """The task may not be closed. Nothing after this point was written."""


def day_of(value: object) -> date:
    """The day that is written as YYYY-MM-DD and nothing else."""
    try:
        day = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        day = None
    if day is None or day.isoformat() != value:
        raise Refused("the task has no readable due date")
    return day


def is_on(stored: object, day: str) -> bool:
    """Whether this stored day, or point in time, is on that day."""
    try:
        return isinstance(stored, str) and datetime.fromisoformat(stored).date().isoformat() == day
    except ValueError:
        return False


def read_task(task_id: str, request: Requester) -> dict[str, Any]:
    row = request("GET", f"/entities/{task_id}")
    fields = row.get("snapshot")
    if row.get("entity_id") != task_id or row.get("entity_type") != "task" or not isinstance(fields, dict) or not fields:
        raise Refused(f"{task_id} was not read back as a task")
    return fields


def links(request: Requester, kind: str, **ends: str) -> list[dict[str, Any]]:
    answer = request("POST", "/list_relationships", {"relationship_type": kind, "limit": 100, **ends})
    rows, total = answer.get("relationships"), answer.get("total")
    if not isinstance(rows, list) or type(total) is not int or total != len(rows):
        raise Refused(f"the {kind} links were not listed in full")
    return rows


def link(request: Requester, kind: str, source: str, target: str) -> None:
    """Create a link unless it is there, and prove that it is there."""
    def there() -> bool:
        return any(row.get("target_entity_id") == target for row in links(request, kind, source_entity_id=source))
    if not there():
        request("POST", "/create_relationship",
                {"relationship_type": kind, "source_entity_id": source, "target_entity_id": target})
        if not there():
            raise Refused(f"the {kind} link from {source} to {target} was not read back")


def find_next(task_id: str, wanted: dict[str, Any], request: Requester) -> str | None:
    """The next task if an earlier run already created it."""
    found = {str(row.get("source_entity_id")) for row in links(request, "FOLLOWS", target_entity_id=task_id)}
    if not found:  # an earlier run may have stopped between creating the task and linking it
        answer = request("POST", "/entities/query", {
            "entity_type": "task", "include_snapshots": True, "limit": 10,
            "snapshot_filters": {key: {"op": "eq", "value": wanted[key]} for key in ("title", "due_date")}})
        rows, total = answer.get("entities"), answer.get("total")
        if not isinstance(rows, list) or type(total) is not int or total != len(rows):
            raise Refused("the search for an existing next task was not complete")
        for row in rows:
            fields = row.get("snapshot") or {}
            same = all(fields.get(key) == wanted[key] for key in ("title", "due_date", "recurrence"))
            if not same or is_terminal(fields.get("status")):
                raise Refused(f"the search found {row.get('entity_id')}, which is not the next task")
            found.add(str(row.get("entity_id")))
    if len(found) > 1:
        raise Refused("more than one task follows this one: " + ", ".join(sorted(found)))
    return found.pop() if found else None


def create_next(task_id: str, wanted: dict[str, Any], request: Requester) -> str:
    answer = request("POST", "/store", {
        "entities": [{"entity_type": "task", **wanted}], "observation_source": "workflow_state",
        "idempotency_key": f"recurring-next-{task_id}-{wanted['due_date']}"})
    rows = (answer.get("structured") or answer).get("entities")
    new = rows[0].get("entity_id") if isinstance(rows, list) and len(rows) == 1 else None
    if not isinstance(new, str) or not _ID.fullmatch(new) or new == task_id:
        raise Refused("the next task was not created as a task of its own")
    problems = neotoma_io.mismatches(wanted, read_task(new, request))
    if problems:
        raise Refused(f"{new} was created but differs in: " + ", ".join(p.split(":")[0] for p in problems))
    return new


def close(task_id: str, status: str, closed: date, request: Requester) -> None:
    """Write the closing day and then the status. A field that is already right is
    left alone: Neotoma refuses a second write under the same key."""
    for field, value in (("completed_date", closed.isoformat()), ("status", status)):
        def right() -> bool:
            stored = read_task(task_id, request).get(field)
            return stored == value or (field == "completed_date" and is_on(stored, value))
        if not right():
            request("POST", "/correct", {"entity_id": task_id, "entity_type": "task", "field": field, "value": value,
                                         "idempotency_key": f"recurring-close-{task_id}-{field}-{value}"})
            if not right():
                raise Refused(f"{field} was not read back; {task_id} may still be open")


def complete(task_id: str, *, closed: date, done: bool = True, apply: bool = False,
             request: Requester = neotoma_io.request, holder: Callable[..., str | None] = routing.resolve_skill,
             say: Callable[[str], None] = print) -> str | None:
    """Create the next task, then close this one. Returns the id of the next task, if there is one."""
    if not _ID.fullmatch(task_id):
        raise Refused("that is not the id of a task")
    task = read_task(task_id, request)
    if any(task.get(field) not in (None, "", False) for field in PAYMENT):
        raise Refused("this is a payment task; the payment run moves it")
    if not isinstance(task.get("status"), str) or is_terminal(task["status"]):
        raise Refused("the task is already closed, or has no status; a closed task is never opened again")
    if normalize(task["status"]) == TaskStatus.AWAITING_APPROVAL.value:
        raise Refused("the task waits for an approval")
    if holder([], assigned_to=task.get("assigned_to"), owner=task.get("owner")) not in (
            routing.HUMAN_OWNED, routing.SESSION_OWNED):
        raise Refused("no person and no session holds the task; the dispatcher would start the next one at once")
    if not isinstance(task.get("title"), str) or not task["title"].strip():
        raise Refused("the task has no title")
    due = next_due(task.get("recurrence"), day_of(task.get("due_date")), closed)
    status = TaskStatus.DONE.value if done else TaskStatus.DECLINED.value
    new = None
    if due is None:
        say(f"The rule has ended: no task follows {task_id}.")
    else:
        wanted = {key: task[key] for key in COPIED if task.get(key) not in (None, "", [])}
        wanted.update(status=TaskStatus.PENDING.value, due_date=due.isoformat())
        new = find_next(task_id, wanted, request)
        parents = [str(row.get("target_entity_id")) for row in links(request, "PART_OF", source_entity_id=task_id)]
        say(f"Next task: {new or 'to be created'}, due {due.isoformat()}, rule {task['recurrence']!r}, "
            f"{len(parents)} PART_OF link(s).")
        if apply:
            new = new or create_next(task_id, wanted, request)
            link(request, "FOLLOWS", new, task_id)
            for parent in parents:
                link(request, "PART_OF", new, parent)
            say(f"Next task is in place: {new}.")
    if apply:
        close(task_id, status, closed, request)
        say(f"Closed {task_id} as {status}.")
    else:
        say(f"Nothing was written. With --apply, {task_id} is then closed as {status}.")
    return new


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Close one instance of a recurring task and create the next one.")
    parser.add_argument("task_id")
    parser.add_argument("--apply", action="store_true", help="write; without it the command only shows what it would do")
    parser.add_argument("--not-done", action="store_true", help="this occurrence did not happen")
    args = parser.parse_args(argv)
    try:
        complete(args.task_id, closed=date.today(), done=not args.not_done, apply=args.apply)
    except (Refused, RecurrenceError, neotoma_http.NeotomaConfigError, routing.OperatorIdentityUnavailable) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
    except neotoma_http.NeotomaRequestError as exc:
        print(f"Neotoma answered HTTP {exc.status}. The task may still be open; run the command again.", file=sys.stderr)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        print(f"Neotoma could not be read ({type(exc).__name__}). The task may still be open; run the command again.",
              file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
