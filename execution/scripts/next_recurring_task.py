#!/usr/bin/env python3
"""Show what closing one instance of a recurring task means. Reads only; it has no way to write.

Design: docs/foundation/work_model.md, "A recurring task is one live instance,
and its completion creates the next". The next task is created, linked with
FOLLOWS and read back, and only then is this one closed. This command says which
task follows, or what to create and in which order, and refuses a task for which
that is not certain.

    next_recurring_task.py ent_...

Exit codes: 0 shown, 1 refused or failed. Output names ids, dates and the rule,
never the text of a task. Two kinds of task are refused. A task about a payment,
and that includes yoga and therapy, which by a standing rule are never closed:
the payment run moves its due date. And a task that no person and no session
holds: the dispatcher starts a new task at once, whatever its due date, so the
next one would run too early and could go round without end.

This is for the tasks of today, which entered no workflow and have no
`admission_class`. The design wants a task that enters a workflow to be created as
one unit with its intake batch; nothing in this repository can do that yet. A task
that has an `admission_class` is therefore refused.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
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
TASK_ID = re.compile(r"ent_[0-9a-f]{24}")
MARK = "Next occurrence after {}."  # how the notes of a next task begin: it is known by that before the link is there
CLOSING = " Closing day: {}."  # and on which day, so that the closing can be finished on a later day
KNOWN = {status.value for status in TaskStatus} | {"in_progress"}  # the last one is what sessions write


class Refused(RuntimeError):
    """The task may not be closed, or not yet."""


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


def read_task(task_id: str, request: Requester, before: str = "") -> dict[str, Any]:
    """The fields of this task. `before` is the task that it follows, if it was found by its link."""
    try:
        row = request("GET", f"/entities/{task_id}")
    except neotoma_http.NeotomaRequestError as exc:
        if exc.status != 404:
            raise
        raise Refused(f"{task_id} is linked as the next task but was deleted. Restore it, or take away its FOLLOWS link to {before}. "
                      "Then run the command again" if before else f"Neotoma holds no task {task_id}, or it was deleted") from None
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
    if len(pairs) != len(rows) or not all(isinstance(end, str) and TASK_ID.fullmatch(end) for pair in pairs for end in pair) or len(set(pairs)) != len(pairs):
        raise Unclear(f"the list of {kind} links is damaged")
    return rows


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
        if not isinstance(ident, str) or not TASK_ID.fullmatch(ident):
            raise Unclear("the search found a task without a usable id")
        if ident in found:
            raise Unclear("the search found the same task twice")
        found[ident] = str((row.get("snapshot") or {}).get("notes") or "")
    return found


def follower(task_id: str, request: Requester) -> tuple[str | None, bool]:
    """The one task that follows this one, and whether it is linked. Refused if there is more than one.

    Both signs are always looked for: the FOLLOWS link, and the words with which the notes of a next task begin.
    Work that stopped before the link leaves only the words, whatever the title, the date or the status of that
    task is by now.
    """
    mark = MARK.format(task_id)
    linked = {str(row["source_entity_id"]) for row in links(request, "FOLLOWS", target_entity_id=task_id)} - {task_id}
    everyone = set(linked)
    for ident, notes in search(request, {"notes": {"op": "contains", "value": mark}}).items():
        if mark.lower() not in notes.lower():
            raise Unclear("the search for an existing next task gave something else")
        if ident not in linked and not notes.startswith(mark):
            raise Refused(f"{ident} names this task in its notes as the one before it, but its notes do not begin with that and it is not linked. "
                          f"If it is the next one, link it with FOLLOWS. If not, take the words \"{mark}\" out of its notes")
        everyone.add(ident)
    if len(everyone) > 1:
        raise Refused(f"more than one task follows {task_id}: {', '.join(sorted(everyone))}. Keep one of them. Close each other one, "
                      f"and take away its FOLLOWS link and the words \"{mark}\" in its notes")
    return (everyone.pop(), bool(linked)) if everyone else (None, False)


def unfit(task_id: str, task: dict[str, Any], holder: Callable[..., str | None]) -> str | None:
    """Why an open task is none that may be closed this way, or left behind as the next one. None if it is fit."""
    if task.get("admission_class") is not None:
        return f"{task_id} was admitted to a workflow; its next one has to be admitted there too, which nothing here can do yet"
    if is_about_a_payment(task):
        return f"{task_id} is a payment task, or yoga or therapy; it is never closed this way, and the payment run moves its due date"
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


def day_if_ended(task: dict[str, Any], today: date) -> date:
    """The day on which a task without a next one counts as closed: today, or the closing day that it holds already.

    That one is kept only if the rule has ended by it, so that it explains why there is no next task. One before the
    due date may be of an earlier time.
    """
    due, stored = day_of(task.get("due_date")), stored_day(task.get("completed_date"))
    return stored if stored and due <= stored <= today and next_due(task.get("recurrence"), due, stored) is None else today


def day_noted(task_id: str, new: str, fields: dict[str, Any], today: date) -> date:
    """The day on which the closing of this task began. The notes of the next task begin with it.

    With "skip missed" the next due date depends on it, and a guess on a later day could be wrong, so it has to be there.
    """
    mark = MARK.format(task_id)
    found = re.match(re.escape(mark + CLOSING).replace(r"\{\}", "([0-9-]{10})"), str(fields.get("notes") or ""))
    noted = stored_day(found[1]) if found else None
    if not noted or noted > today:
        raise Refused(f"{new} follows this task, but its notes do not say on which day {task_id} counts as closed. If a command created {new}, "
                      f"it is the day on which {new} was created. Put this in front of the notes, with that day, which is not after today: \"{mark}{CLOSING.format('YYYY-MM-DD')}\" Then run the command again")
    return noted


def check_next(task_id: str, new: str, fields: dict[str, Any], wanted: dict[str, Any], holder: Callable[..., str | None]) -> None:
    """Refuse a next task unless it is fit and holds everything that it should."""
    problems = neotoma_io.mismatches({key: value for key, value in wanted.items() if key not in ("status", "notes")}, fields)
    if problems:
        raise Refused(f"{new} follows this task but differs in: {', '.join(p.split(':')[0] for p in problems)}. Running the command again does not "
                      f"repair that. Give {new} the same values there as {task_id}, but the due date {wanted['due_date']}, which follows from the closing day in its notes; if that day is wrong, correct it there instead. Then run the command again")
    why = unfit(new, fields, holder)
    if why:
        raise Refused(f"{new} follows this task, but this has to be settled first: {why}. Then run the command again")


def refuse_a_twin(task_id: str, wanted: dict[str, Any], request: Requester) -> None:
    """Nothing follows this task. One that only looks like it does is no next task, but a second one beside it might be a mistake."""
    for ident, notes in search(request, {key: {"op": "eq", "value": wanted[key]} for key in ("title", "due_date")}).items():
        if notes.startswith(MARK.format(task_id)):
            raise Refused(f"{ident} was created as the next task just now. Run the command again")
        raise Refused(f"{ident} has the same title and due date, but neither a link nor its notes say that it follows this task. "
                      "If it is the next one, link it with FOLLOWS. If not, change its title. Then run the command again")


def already_closed(task_id: str, task: dict[str, Any], today: date, request: Requester) -> str:
    """How a closed task stands. Refused if nothing follows it although its rule goes on."""
    new, linked = follower(task_id, request)
    if new:
        read_task(new, request, task_id)
        if not linked:
            raise Refused(f"{task_id} is already closed, and {new} is its next one but is not linked. Link it with FOLLOWS")
        return f"{task_id} is already closed as {task['status']}, and {new} follows it. Nothing is left to do."
    if next_due(task.get("recurrence"), day_of(task.get("due_date")), stored_day(task.get("completed_date")) or today) is None:
        return f"{task_id} is already closed as {task['status']}, and its rule has ended. Nothing is left to do."
    raise Refused(f"{task_id} is already closed, and no task follows it. Create the next task and link it with FOLLOWS")


@dataclass(frozen=True)
class Plan:
    """What closing an open task means, as Neotoma stands now."""
    task_id: str
    task: dict[str, Any]
    closed: date  # the day on which it counts as closed
    wanted: dict[str, Any] | None  # what the next task has to hold; None if the rule has ended
    new: str | None  # the next task, if it is there already
    linked: bool
    parents: tuple[str, ...]  # what this task is a part of and the next one is not yet

    def text(self) -> str:
        """What is there and what is left to do, in the order in which it has to be done."""
        closing = f"close {self.task_id}: completed_date {self.closed}, and then status done, or declined if this occurrence did not happen."
        if self.wanted is None:
            return f"The rule has ended: no task follows {self.task_id}.\nLeft to do: {closing}"
        due, steps = self.wanted["due_date"], []
        if not self.new:
            same = ", ".join(key for key in COPIED if key in self.wanted)
            steps.append(f"create the next task with the same {same} as {self.task_id}, status {self.wanted['status']}, due_date {due} and the notes \"{self.wanted['notes']}\"")
        if not self.linked:
            steps.append(f"link {self.new or 'it'} with FOLLOWS to {self.task_id}")
        if self.parents:
            steps.append(f"link {self.new or 'it'} with PART_OF to {', '.join(self.parents)}")
        if steps:
            steps.append("run this command again, which reads it back")
        return (f"Next task: {self.new or 'not there yet'}, due {due}, rule {self.task['recurrence']!r}.\n"
                f"Left to do, in this order: {'; '.join([*steps, closing])}")


def plan(task_id: str, *, today: date, request: Requester = neotoma_io.request,
         holder: Callable[..., str | None] = routing.resolve_skill) -> Plan | str:
    """What closing this task means, or how it stands if it is closed already. Refused if that is not certain. Reads only."""
    if not TASK_ID.fullmatch(task_id):
        raise Refused("that is not the id of a task")
    task = read_task(task_id, request)
    why = unfit(task_id, task, holder)
    if why:
        raise Refused(why)
    if is_terminal(task["status"]):
        return already_closed(task_id, task, today, request)
    if not isinstance(task.get("title"), str) or not task["title"].strip():
        raise Refused("the task has no title")
    mark = MARK.format(task_id)
    new, linked = follower(task_id, request)
    fields = read_task(new, request, task_id) if new else {}
    if new and isinstance(fields.get("status"), str) and is_terminal(fields["status"]):
        raise Refused(f"{new} follows this task but is not open. If the series went on from there, close this task by hand")
    closed = day_noted(task_id, new, fields, today) if new else day_if_ended(task, today)
    due = next_due(task.get("recurrence"), day_of(task.get("due_date")), closed)
    if due is None:
        if new:
            raise Refused(f"the rule has ended, but {new} follows this task. If the series goes on, correct the rule. If not, close {new}, "
                          f"and take away its FOLLOWS link and the words \"{mark}\" in its notes")
        return Plan(task_id, task, closed, None, None, False, ())
    wanted = {key: task[key] for key in COPIED if task.get(key) not in (None, "", [])}
    wanted.update(status=TaskStatus.PENDING.value, due_date=due.isoformat(), notes=mark + CLOSING.format(closed))
    if new:
        check_next(task_id, new, fields, wanted, holder)
    else:
        refuse_a_twin(task_id, wanted, request)
    parents = [str(row["target_entity_id"]) for row in links(request, "PART_OF", source_entity_id=task_id)]
    there = {row["target_entity_id"] for row in links(request, "PART_OF", source_entity_id=new)} if new and parents else set()
    return Plan(task_id, task, closed, wanted, new, linked, tuple(parent for parent in parents if parent not in there))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Show what closing one instance of a recurring task means. Writes nothing.")
    parser.add_argument("task_id")
    args = parser.parse_args(argv)
    try:
        found = plan(args.task_id, today=date.today())
        print(found if isinstance(found, str) else found.text())
    except (Refused, RecurrenceError, neotoma_http.NeotomaConfigError, routing.OperatorIdentityUnavailable) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
    except neotoma_http.NeotomaRequestError as exc:
        print(f"Neotoma answered HTTP {exc.status}. Run the command again.", file=sys.stderr)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        print(f"Neotoma could not be read ({type(exc).__name__}). Run the command again.", file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
