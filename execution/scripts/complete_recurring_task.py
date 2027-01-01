#!/usr/bin/env python3
"""Close one instance of a recurring task and create the next one.

Design: docs/foundation/work_model.md, "A recurring task is one live instance,
and its completion creates the next". The order is the rule: the next task is
created, linked with FOLLOWS and read back, and only then is this one closed. If
a step fails, this task stays open and the same command can be run again: it
finds the next task that is already there and creates no second one. If this task
turns out to be closed already, because only the last answer was lost, the command
says so, names the task that follows, and writes nothing.

    complete_recurring_task.py ent_...                shows what would happen
    complete_recurring_task.py ent_... --apply        does it
    ... --not-done                                    this occurrence did not happen

Exit codes: 0 done (or shown), 1 refused or failed. Output names ids, dates and
the rule, never the text of a task. Two kinds of task are refused. A task about a
payment, and that includes yoga and therapy, which by a standing rule are never
closed: the payment run moves its due date. And a task that no person and no session holds:
the dispatcher starts a new task at once, whatever its due date, so the next one
would run too early and could go round without end.

This is a command for the tasks of today, which entered no workflow and have no
`admission_class`. The design wants a task that enters a workflow to be created as
one unit with its intake batch; nothing in this repository can do that yet. A task
that has an `admission_class` is therefore refused, and what is created here has none.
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
AGAIN = "Run the command again: it says what is done and does the rest."
MARK = "Next occurrence after {}."  # the first note of a next task: it says which run created it, before the link does
CLOSING = " Closing day: {}."  # and on which day, so that a run on a later day finishes the same closing
KNOWN = {status.value for status in TaskStatus} | {"in_progress"}  # the last one is what sessions write


class Refused(RuntimeError):
    """The task may not be closed. Nothing after this point was written."""


class Unclear(Refused):
    """An answer of Neotoma that cannot be used. It may be different the next time."""

    def __init__(self, what: str) -> None:
        super().__init__(f"{what}. Run the command again. If it says the same, someone has to look at what Neotoma holds there")


def day_of(value: object) -> date:
    """The day that is written as YYYY-MM-DD and nothing else."""
    try:
        day = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        day = None
    if day is None or day.isoformat() != value:
        raise Refused("the task has no readable due date")
    return day


def stored_day(value: object) -> date | None:
    """The day of this stored day, or point in time."""
    try:
        return datetime.fromisoformat(value).date() if isinstance(value, str) else None
    except ValueError:
        return None


def read_task(task_id: str, request: Requester) -> dict[str, Any]:
    row = request("GET", f"/entities/{task_id}")
    fields = row.get("snapshot")
    if row.get("entity_id") != task_id or row.get("entity_type") != "task" or not isinstance(fields, dict) or not fields:
        raise Unclear(f"{task_id} was not read back as a task")
    return fields


def links(request: Requester, kind: str, **ends: str) -> list[dict[str, Any]]:
    """All links of this kind at this end. Neotoma holds a link once, so a repeated one may stand in for another that is missing."""
    answer = request("POST", "/list_relationships", {"relationship_type": kind, "limit": 100, **ends})
    rows, total = answer.get("relationships"), answer.get("total")
    if not isinstance(rows, list) or type(total) is not int or total != len(rows):
        raise Unclear(f"the {kind} links were not listed in full")
    wanted = {"relationship_type": kind, **ends}
    pairs = [(row.get("source_entity_id"), row.get("target_entity_id")) for row in rows
             if isinstance(row, dict) and all(row.get(key) == value for key, value in wanted.items())]
    if len(pairs) != len(rows) or not all(isinstance(end, str) and _ID.fullmatch(end) for pair in pairs for end in pair) or len(set(pairs)) != len(pairs):
        raise Unclear(f"the list of {kind} links is damaged")
    return rows


def link(request: Requester, kind: str, source: str, target: str) -> None:
    """Create a link unless it is there, and prove that it is there."""
    def there() -> bool:
        return any(row.get("target_entity_id") == target for row in links(request, kind, source_entity_id=source))
    if not there():
        request("POST", "/create_relationship",
                {"relationship_type": kind, "source_entity_id": source, "target_entity_id": target})
        if not there():
            raise Unclear(f"the {kind} link from {source} to {target} was not read back")


def is_about_a_payment(task: dict[str, Any]) -> bool:
    """A payment field is set, or the dispatcher's own list of words calls it a payment. Yoga and therapy are on that list."""
    words = " ".join(str(task.get(field) or "") for field in ("title", "description", "domain", "tags"))
    return any(task.get(field) not in (None, "", False) for field in PAYMENT) or "finance" in routing.infer_tags_from_text(words)


def search(request: Requester, filters: dict[str, Any]) -> dict[str, str]:
    """The id and the notes of every task that has these values."""
    answer = request("POST", "/entities/query", {
        "entity_type": "task", "include_snapshots": True, "limit": 100, "snapshot_filters": filters})
    rows, total = answer.get("entities"), answer.get("total")
    if not isinstance(rows, list) or type(total) is not int or total != len(rows):
        raise Unclear("the search for an existing next task was not complete")
    found = {}
    for row in rows:
        ident = row.get("entity_id") if isinstance(row, dict) else None
        if not isinstance(ident, str) or not _ID.fullmatch(ident):
            raise Unclear("the search found a task without a usable id")
        if ident in found:
            raise Unclear("the search found the same task twice")
        found[ident] = str((row.get("snapshot") or {}).get("notes") or "")
    return found


def follower(task_id: str, request: Requester) -> tuple[str | None, bool]:
    """The one task that follows this one, and whether it is linked. Refused if there is more than one.

    Both signs are always looked for: the FOLLOWS link, and the note that a run of this command gives to the
    task it creates. A run that stopped before the link leaves only the note, whatever the title, the date or
    the status of that task is by now.
    """
    mark = MARK.format(task_id)
    linked = {str(row["source_entity_id"]) for row in links(request, "FOLLOWS", target_entity_id=task_id)} - {task_id}
    everyone = set(linked)
    for ident, notes in search(request, {"notes": {"op": "contains", "value": mark}}).items():
        if mark.lower() not in notes.lower():
            raise Unclear("the search for an existing next task gave something else")
        if ident not in linked and not notes.startswith(mark):
            raise Refused(f"{ident} names this task in its notes as the one before it, but no run of this command created it. If it is "
                          f"the next one, link it with FOLLOWS. If not, take the words \"{mark}\" out of its notes")
        everyone.add(ident)
    if len(everyone) > 1:
        raise Refused(f"more than one task follows {task_id}: {', '.join(sorted(everyone))}. Keep one of them. Close each other one, "
                      f"and take away its FOLLOWS link and the words \"{mark}\" in its notes")
    return (everyone.pop(), bool(linked)) if everyone else (None, False)


def unfit(task_id: str, task: dict[str, Any], holder: Callable[..., str | None]) -> str | None:
    """Why an open task is none that this command may close, or leave behind as the next one. None if it is fit."""
    if task.get("admission_class") is not None:
        return f"{task_id} was admitted to a workflow; its next one has to be admitted there too, which this command cannot do"
    if is_about_a_payment(task):
        return f"{task_id} is a payment task, or yoga or therapy; it is never closed here, and the payment run moves its due date"
    if not isinstance(task.get("status"), str):
        return f"{task_id} has no status, such as pending"
    if is_terminal(task["status"]):
        return None
    if normalize(task["status"]) == TaskStatus.AWAITING_APPROVAL.value:
        return f"{task_id} waits for an approval"
    if normalize(task["status"]) not in KNOWN:
        return f"{task_id} has a status that is not known"
    if holder([], assigned_to=task.get("assigned_to"), owner=task.get("owner")) not in (routing.HUMAN_OWNED, routing.SESSION_OWNED):
        return f"no person and no session holds {task_id}; the dispatcher would start the next one at once"
    return None


def closing_day(task: dict[str, Any], fields: dict[str, Any], mark: str, today: date) -> date:
    """The day on which this task counts as closed: today, or the day of an earlier run that stopped on the way.

    With "skip missed" the next due date depends on it, so a later run has to use the same day. The first note of the next task holds it.
    A next task that a person linked has no such note. If its date does not fit today, the closing day that is stored already may explain it.
    Without a next task, only a run that found the rule ended wrote a closing day. One before the due date may be of an earlier time.
    """
    due, stored = day_of(task.get("due_date")), stored_day(task.get("completed_date"))
    if not fields:
        return stored if stored and due <= stored <= today and next_due(task.get("recurrence"), due, stored) is None else today
    found = re.match(re.escape(mark + CLOSING).replace(r"\{\}", "([0-9-]{10})"), str(fields.get("notes") or ""))
    noted = stored_day(found[1]) if found else None
    if noted and noted <= today:
        return noted
    for day in (today, stored):
        following = next_due(task.get("recurrence"), due, day) if day and day <= today else None
        if following and following.isoformat() == fields.get("due_date"):
            return day
    return today


def check_next(task_id: str, new: str, fields: dict[str, Any], wanted: dict[str, Any], holder: Callable[..., str | None]) -> None:
    """Refuse a next task, just created or there already, unless it is open, fit, and holds everything that it should."""
    if isinstance(fields.get("status"), str) and is_terminal(fields["status"]):
        raise Refused(f"{new} follows this task but is not open. If the series went on from there, close this task by hand")
    problems = neotoma_io.mismatches({key: value for key, value in wanted.items() if key not in ("status", "notes")}, fields)
    if problems:
        raise Refused(f"{new} follows this task but differs in: {', '.join(p.split(':')[0] for p in problems)}. Running the command again does not "
                      f"repair that. Give {new} the same values there as {task_id}, but the due date {wanted['due_date']}. Then run the command again")
    why = unfit(new, fields, holder)
    if why:
        raise Refused(f"{new} follows this task, but this has to be settled first: {why}. Then run the command again")


def refuse_a_twin(wanted: dict[str, Any], request: Requester) -> None:
    """Nothing follows this task. One that only looks like it does is no next task, but a second one beside it might be a mistake."""
    for ident in search(request, {key: {"op": "eq", "value": wanted[key]} for key in ("title", "due_date")}):
        raise Refused(f"{ident} has the same title and due date, but no run of this command created it for this task. "
                      "If it is the next one, link it with FOLLOWS. If not, change its title")


def create_next(task_id: str, wanted: dict[str, Any], request: Requester) -> str:
    """Create the next task and link it at once, so that a later run finds it however much of it is missing."""
    answer = request("POST", "/store", {
        "entities": [{"entity_type": "task", **wanted}], "observation_source": "workflow_state",
        "idempotency_key": f"recurring-next-{task_id}-{wanted['due_date']}"})
    rows = (answer.get("structured") or answer).get("entities")
    new = rows[0].get("entity_id") if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) else None
    if not isinstance(new, str) or not _ID.fullmatch(new) or new == task_id:
        raise Unclear("the next task was not created as a task of its own")
    link(request, "FOLLOWS", new, task_id)
    return new


def close(task_id: str, status: str, closed: date, request: Requester) -> None:
    """Write the closing day and then the status. A field that is already right is
    left alone: Neotoma refuses a second write under the same key."""
    for field, value in (("completed_date", closed.isoformat()), ("status", status)):
        def right() -> bool:
            stored = read_task(task_id, request).get(field)
            return stored == value or (field == "completed_date" and stored_day(stored) == closed)
        if not right():
            request("POST", "/correct", {"entity_id": task_id, "entity_type": "task", "field": field, "value": value,
                                         "idempotency_key": f"recurring-close-{task_id}-{field}-{value}"})
            if not right():
                raise Refused(f"{field} was not read back, so {task_id} may be open or closed. {AGAIN}")


def already_closed(task_id: str, task: dict[str, Any], closed: date, request: Requester, say: Callable[[str], None]) -> str | None:
    """Say how a closed task stands. Refused if nothing follows it although its rule goes on. Writes nothing."""
    new, linked = follower(task_id, request)
    if new:
        read_task(new, request)
        if not linked:
            raise Refused(f"{task_id} is already closed, and {new} was created as its next one but is not linked. Link it with FOLLOWS")
        say(f"{task_id} is already closed as {task['status']}, and {new} follows it. Nothing is left to do.")
        return new
    if next_due(task.get("recurrence"), day_of(task.get("due_date")), stored_day(task.get("completed_date")) or closed) is None:
        say(f"{task_id} is already closed as {task['status']}, and its rule has ended. Nothing is left to do.")
        return None
    raise Refused(f"{task_id} is already closed, and no task follows it. This command does not reopen it: create the next task and link it with FOLLOWS")


def complete(task_id: str, *, closed: date, done: bool = True, apply: bool = False,
             request: Requester = neotoma_io.request, holder: Callable[..., str | None] = routing.resolve_skill,
             say: Callable[[str], None] = print) -> str | None:
    """Create the next task, then close this one. Returns the id of the next task, if there is one."""
    if not _ID.fullmatch(task_id):
        raise Refused("that is not the id of a task")
    task = read_task(task_id, request)
    why = unfit(task_id, task, holder)
    if why:
        raise Refused(why)
    if is_terminal(task["status"]):
        return already_closed(task_id, task, closed, request, say)
    if not isinstance(task.get("title"), str) or not task["title"].strip():
        raise Refused("the task has no title")
    mark = MARK.format(task_id)
    new, _ = follower(task_id, request)
    fields = read_task(new, request) if new else {}
    today, closed = closed, closing_day(task, fields, mark, closed)
    if closed != today:
        say(f"An earlier run began this on {closed}, so that is the closing day.")
    due = next_due(task.get("recurrence"), day_of(task.get("due_date")), closed)
    status = TaskStatus.DONE.value if done else TaskStatus.DECLINED.value
    if due is None:
        if new:
            raise Refused(f"the rule has ended, but {new} follows this task. If the series goes on, correct the rule. If not, close {new}, "
                          f"and take away its FOLLOWS link and the words \"{mark}\" in its notes")
        say(f"The rule has ended: no task follows {task_id}.")
    else:
        wanted = {key: task[key] for key in COPIED if task.get(key) not in (None, "", [])}
        wanted.update(status=TaskStatus.PENDING.value, due_date=due.isoformat(), notes=mark + CLOSING.format(closed))
        if new:
            check_next(task_id, new, fields, wanted, holder)
        else:
            refuse_a_twin(wanted, request)
        parents = [str(row.get("target_entity_id")) for row in links(request, "PART_OF", source_entity_id=task_id)]
        say(f"Next task: {new or 'to be created'}, due {due.isoformat()}, rule {task['recurrence']!r}, "
            f"{len(parents)} PART_OF link(s).")
        if apply:
            if new:
                link(request, "FOLLOWS", new, task_id)
            else:
                new = create_next(task_id, wanted, request)
                fields = read_task(new, request)
                check_next(task_id, new, fields, wanted, holder)
                if fields.get("notes") != wanted["notes"]:
                    raise Refused(f"the first note of {new} was not read back. {AGAIN}")
            for parent in parents:
                link(request, "PART_OF", new, parent)
            say(f"Next task is in place: {new}.")
    if apply:
        if follower(task_id, request) != (new, new is not None):  # asked again: something else may have written in the meantime
            raise Refused(f"what follows {task_id} changed while this command ran, so it was not closed. {AGAIN}")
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
        print(f"Neotoma answered HTTP {exc.status}. The task may be open or closed. {AGAIN}", file=sys.stderr)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        print(f"Neotoma could not be read ({type(exc).__name__}). The task may be open or closed. {AGAIN}",
              file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
