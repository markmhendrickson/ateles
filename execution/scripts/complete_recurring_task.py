#!/usr/bin/env python3
"""Close one instance of a recurring task and create the next one.

Design: docs/foundation/work_model.md, "A recurring task is one live instance,
and its completion creates the next". next_recurring_task.py decides which task
follows, which tasks are refused, and on which day this one counts as closed.
This command does what that one shows, in the same order: the next task is
created, linked and read back, and only then is this one closed.

    complete_recurring_task.py ent_...                shows what would happen
    complete_recurring_task.py ent_... --apply        does it
    ... --not-done                                    this occurrence did not happen

If a step fails, this task stays open and the same command can be run again, also
on a later day. Two runs at the same moment cannot each create a next task: Neotoma
accepts that store only once for each closed task. They cannot close it on
something that has changed either: the closing is one transaction, which Neotoma
refuses if this task or the next one was written to since it was looked at.

That transaction cannot watch links, and Neotoma has nothing that can. So the
links are read once more after the closing. If one is missing by then, if a second
next task is there, or if that cannot be read, this command opens this task again
and ends with 1. It takes back only its own closing: if something else was written
to this task since, it changes nothing and says so. A closing without an answer is
checked in the same way. It says "is closed" only after that check.

Exit codes: 0 done (or shown), 1 refused or failed. Output names ids, dates and
the rule, never the text of a task.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from execution.daemons.apis import routing  # noqa: E402
from execution.scripts import next_recurring_task as reading  # noqa: E402
from execution.scripts.metrics import neotoma_io  # noqa: E402
from execution.scripts.next_recurring_task import Plan, Refused, Requester, Unclear  # noqa: E402
from lib.capabilities import neotoma_http  # noqa: E402
from lib.daemon_runtime.task_lifecycle import TaskStatus  # noqa: E402
from lib.recurrence import RecurrenceError  # noqa: E402

AGAIN = "Run the command again: it says what is done and does the rest."
UNUSABLE = (neotoma_http.NeotomaRequestError, neotoma_http.NeotomaConfigError, OSError, ValueError, TypeError, AttributeError)


def reason(exc: BaseException) -> str:
    """What went wrong, without the text of an answer."""
    if isinstance(exc, (Refused, neotoma_http.NeotomaConfigError)):
        return str(exc)
    if isinstance(exc, neotoma_http.NeotomaRequestError):
        return f"Neotoma answered HTTP {exc.status}"
    return f"Neotoma could not be used ({type(exc).__name__})"


def create_next(found: Plan, request: Requester) -> str:
    """Create the next task. The key names the closed task alone, so whatever a second run wants to create, only one is."""
    wanted = found.wanted or {}
    due = wanted["due_date"]

    def spent(which: str) -> Refused:
        return Refused(f"{which} was created as the next task of {found.task_id} already, maybe just now by another run. Run the command again. If it says the same, "
                       f"that one was deleted, or no longer says what it follows: restore it, or link it with FOLLOWS to {found.task_id}, and run it again")
    try:
        answer = request("POST", "/store", {
            "entities": [{"entity_type": "task", **wanted}], "observation_source": "workflow_state",
            "expected_entity_absent": True, "idempotency_key": f"recurring-next-{found.task_id}"})
    except neotoma_http.NeotomaRequestError as exc:
        if exc.status != 409:
            raise
        if re.search(r'"code"\s*:\s*"CONFLICT"', exc.body):
            raise Refused(f"a task that was created with this title and the due date {due} is there already, maybe deleted or changed since. Run the command again. "
                          f"If it says the same, change the title of {found.task_id} a little, which gives the next task that title too, and run it again") from None
        raise spent("a task") from None
    rows = answer.get("entities")
    new = rows[0].get("entity_id") if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) else None
    if not isinstance(new, str) or not reading.TASK_ID.fullmatch(new) or new == found.task_id:
        raise Unclear("the next task was not created as a task of its own")
    if answer.get("replayed") is not False:  # Neotoma repeats its first answer, also if that task is gone or was made something else
        raise spent(new)
    return new


def version(task_id: str, request: Requester) -> dict[str, Any]:
    """This task as it stands now, for a transaction that is refused if anything was written to it since."""
    row = request("GET", f"/entities/{task_id}")
    fields, count = row.get("snapshot"), row.get("observation_count")
    if row.get("entity_id") != task_id or not isinstance(fields, dict) or type(count) is not int or not isinstance(fields.get("status"), str):
        raise Unclear(f"{task_id} was not read back as a task")
    return {"entity_id": task_id, "entity_type": "task", "expected_observation_count": count,
            "expected_snapshot": {"status": fields["status"]}, "changes": []}


def close(both: list[dict[str, Any]], closed: date, status: str, request: Requester) -> dict[str, Any] | None:
    """Write the closing day and the status of the first one together, or nothing. Returns the version of it which that produced.

    None if the answer does not say so. Only an answer that the closing was applied just now does: a repeated one shows the
    task as it is by then, maybe with what others wrote.
    """
    this = both[0]
    this["changes"] = [{"field": "completed_date", "value": closed.isoformat()}, {"field": "status", "value": status}]
    try:
        answer = request("POST", "/corrections/transaction", {
            "idempotency_key": f"recurring-close-{this['entity_id']}-{this['expected_observation_count']}", "entities": both})
    except neotoma_http.NeotomaRequestError as exc:
        if exc.status != 409:
            raise
        raise Refused(f"something else was written to {' or '.join(one['entity_id'] for one in both)} in the meantime, so this run closed nothing. {AGAIN}") from None
    rows = answer.get("entities") if answer.get("status") == "applied" else None
    counts = [row.get("observation_count") for row in rows or [] if row.get("entity_id") == this["entity_id"]]
    if len(counts) != 1 or type(counts[0]) is not int:
        return None
    return {"entity_id": this["entity_id"], "entity_type": "task", "expected_observation_count": counts[0], "expected_snapshot": {"status": status}}


def confirm(task_id: str, new: str | None, status: str, closed: date, request: Requester) -> None:
    """Refused unless this task is closed as written and the next one, and no other, follows it and is part of the same things."""
    this = reading.read_task(task_id, request)
    if (this.get("status"), reading.stored_day(this.get("completed_date"))) != (status, closed):
        raise Refused(f"{task_id} was not read back as closed")
    if reading.follower(task_id, request) != (new, new is not None):
        raise Refused(f"the FOLLOWS link of {new} to {task_id} is not there any more" if new else f"a next task of {task_id} has appeared")
    if new:
        reading.read_task(new, request, task_id)
        whole, there = ({row["target_entity_id"] for row in reading.links(request, "PART_OF", source_entity_id=one)} for one in (task_id, new))
        if whole - there:
            raise Refused(f"{new} is not linked with PART_OF to {', '.join(sorted(whole - there))}")


def open_again(closed: dict[str, Any] | None, before: dict[str, Any], request: Requester) -> bool:
    """Take back exactly the closing that this run wrote: status and closing day. True if both were read back as they were before.

    `closed` is this task in the version which that closing produced. If anything was written to it since, even the
    same values again, Neotoma refuses this, and nothing is changed.
    """
    if not closed:
        return False
    try:
        request("POST", "/corrections/transaction", {
            "idempotency_key": f"recurring-open-{closed['entity_id']}-{closed['expected_observation_count']}",
            "entities": [{**closed, "changes": [{"field": field, "value": value} for field, value in before.items()]}]})
        now = reading.read_task(closed["entity_id"], request)
        return {field: now.get(field) for field in before} == before
    except (Refused, *UNUSABLE):
        return False


def complete(task_id: str, *, today: date, done: bool = True, apply: bool = False, request: Requester = neotoma_io.request,
             holder: Callable[..., str | None] = routing.resolve_skill, say: Callable[[str], None] = print) -> None:
    """Create the next task, then close this one. Every decision is made by plan(), which is asked again before the closing."""
    def look() -> Plan:
        return reading.plan(task_id, today=today, request=request, holder=holder)

    status = TaskStatus.DONE.value if done else TaskStatus.DECLINED.value
    found = look()
    if not apply:
        return say(f"{found.text()}\nNothing was written. With --apply this is done, and {task_id} is closed as {status}.")
    new = found.new
    if found.wanted:
        new = new or create_next(found, request)
        for kind, target in [("FOLLOWS", task_id)] * (not found.linked) + [("PART_OF", parent) for parent in found.parents]:
            request("POST", "/create_relationship", {"relationship_type": kind, "source_entity_id": new, "target_entity_id": target})
    both = [version(one, request) for one in (task_id, new) if one]  # before the last look, so that the closing is refused if that saw something else
    ready = look()
    if (ready.new, ready.linked, ready.parents, ready.closed) != (new, new is not None, (), found.closed):
        raise Refused(f"the next task {new or ''} was not read back as it should be, or something changed in the meantime, so {task_id} was not closed. {AGAIN}")
    if new:
        say(f"Next task is in place: {new}, due {ready.wanted['due_date']}.")
    written, doubt = None, ""
    try:
        written = close(both, found.closed, status, request)
    except UNUSABLE as exc:  # it may have closed this task all the same, so what follows is checked in any case
        doubt = f"the closing had no usable answer: {reason(exc)}; "
    try:
        confirm(task_id, new, status, found.closed, request)
    except (Refused, *UNUSABLE) as exc:
        before = {field: ready.task.get(field) for field in ("status", "completed_date")}
        state = "is open again, as it was before" if open_again(written, before, request) else (
            "may still be closed, or something else was written to it since, which stays. Look at it. If it should be open, "
            f"set its status to {before['status']} and its completed_date to {before['completed_date'] or 'nothing'}")
        raise Refused(f"{doubt}the check after the closing did not pass: {reason(exc)}. {task_id} {state}. {AGAIN}") from None
    say(f"{task_id} is closed as {status}, completed_date {found.closed}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Close one instance of a recurring task and create the next one.")
    parser.add_argument("task_id")
    parser.add_argument("--apply", action="store_true", help="write; without it the command only shows what it would do")
    parser.add_argument("--not-done", action="store_true", help="this occurrence did not happen")
    args = parser.parse_args(argv)
    try:
        complete(args.task_id, today=date.today(), done=not args.not_done, apply=args.apply)
    except (Refused, RecurrenceError, neotoma_http.NeotomaConfigError, routing.OperatorIdentityUnavailable) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
    except UNUSABLE as exc:
        print(f"{reason(exc)}. The task may be open or closed. {AGAIN}", file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
