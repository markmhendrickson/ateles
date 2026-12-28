#!/usr/bin/env python3
"""Re-issue signed, resolvable checkpoints for tasks still held at the gate.

Dry run by default: prints what would happen per task and writes nothing.
``--apply`` files one fresh signed checkpoint per still-held task that lacks a
current one (one that release would still accept for the task and policy as they
are now), then retires that task's obsolete pending briefs.  Re-run it after
repairing the policy: the checkpoints it filed under the old policy are replaced.  It never
releases, approves, or dispatches a task, and never touches a task that is not
at ``awaiting_approval`` right now.

A lost hold and a retired one are told apart.  A blanket run (no ``--task``)
refiles a task with no checkpoint, or whose newest checkpoint is neither live
nor superseded, exactly as before.  A task whose newest checkpoint was
superseded on purpose (``supersede_checkpoint``) is left alone and reported as
``retired``, in the dry run and under ``--apply`` alike, so a clean-up is not
silently undone.  Naming a task with ``--task`` refiles it even then: the caller
asked for it.  A blanket run files nothing and reports ``unknown`` whenever it
cannot tell whether a hold was retired: the checkpoints cannot be read (they
are read strictly, so a malformed listing fails the read), a row is malformed
(not a record, or no ``entity_id`` or status), or a checkpoint was superseded
but the order of the checkpoints is unknown.  Order is by creation time, parsed
as ISO 8601 with an offset (``Z`` accepted) and compared in UTC; a missing,
unparseable or offset-less stamp makes the order unknown.  With no superseded
checkpoint there is no retirement evidence, so the task is refiled as before.

One JSON object per task on stdout, then a summary object.  Exit status is
non-zero when any task ``failed`` (a read or the replacement write did not
succeed), is ``unknown`` (whether its hold was retired could not be told) or is
``incomplete`` (a stale brief could not be retired), so an
operator can re-run (the operation is idempotent) until it is zero.

``--gate-hold-only`` instead inspects one bounded page of recent gate holds.
It leaves the broader explicit reissue behavior untouched. In this mode,
``--apply`` writes eligible missing checkpoints and the default dry run writes
nothing. The summary includes skip reasons. Exit status is 1 whenever any
task is unreconstructable, including during dry run.

``--terminal-holds`` and ``--past-due-holds`` each inspect only the first
bounded page of pending briefs and are read only. Exit status 3 means the
report may be partial because that page was full or its read was unknown.
"""

from __future__ import annotations

import argparse
import collections
import itertools
import json
import sys

from apis import (
    HELD_CHECKPOINT_SWEEP_PAGE_SIZE,
    iter_held_task_ids,
    reissue_held_task_checkpoint,
    report_past_due_checkpoints,
    sweep_missing_gate_checkpoints,
    sweep_terminal_task_checkpoints,
)


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer (1 or more)")
    return number


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write eligible missing checkpoints; default is a dry run that writes nothing",
    )
    parser.add_argument(
        "--task",
        action="append",
        default=[],
        metavar="TASK_ID",
        help="restrict to these task ids (repeatable); default: every held task",
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        metavar="N",
        help=(
            "examine at most N tasks, whether they are named with --task or "
            "enumerated; must be a positive integer"
        ),
    )
    parser.add_argument(
        "--gate-hold-only", action="store_true",
        help=("inspect one bounded page of recent gate holds missing a checkpoint; "
              "default is a dry run that writes nothing; "
              "exit 1 if any hold is unreconstructable, including in dry run"),
    )
    parser.add_argument(
        "--terminal-holds", action="store_true",
        help="list pending briefs on terminal tasks; always read only",
    )
    parser.add_argument(
        "--past-due-holds", action="store_true",
        help="list pending briefs whose task due date passed; always read only",
    )
    args = parser.parse_args()

    if args.terminal_holds or args.past_due_holds:
        if args.terminal_holds and args.past_due_holds:
            parser.error("choose one hold report")
        if args.task or args.limit is not None or args.gate_hold_only:
            parser.error("hold reports cannot be combined with --task, --limit or --gate-hold-only")
        if args.apply:
            parser.error("hold reports are read only; do not combine with --apply")
        if args.terminal_holds:
            counts, rows = sweep_terminal_task_checkpoints(offset=0)
        else:
            counts, rows = report_past_due_checkpoints(offset=0)
        if not counts["unknown"]:
            for row in rows:
                print(json.dumps(row, sort_keys=True))
        print(json.dumps({"counts": counts, "applied": False}, sort_keys=True))
        if counts["unknown"] or counts["scanned"] >= HELD_CHECKPOINT_SWEEP_PAGE_SIZE:
            print(
                f"partial report: the first {counts['scanned']} pending briefs were inspected; "
                "more may exist; this is not a complete report",
                file=sys.stderr,
            )
            return 3
        print(f"complete report: {counts['scanned']} pending briefs inspected", file=sys.stderr)
        return 0

    if args.gate_hold_only:
        if args.task or args.limit is not None:
            parser.error("--gate-hold-only cannot be combined with --task or --limit")
        candidates: list[dict[str, str]] = []
        skip_reasons: dict[str, int] = {}
        counts, next_offset = sweep_missing_gate_checkpoints(
            apply=args.apply, candidates=candidates, skip_reasons=skip_reasons
        )
        for candidate in candidates:
            print(json.dumps(candidate, sort_keys=True))
        print(json.dumps({
            "counts": counts, "next_offset": next_offset,
            "skip_reasons": skip_reasons,
        }, sort_keys=True))
        return 1 if counts["unreconstructable"] else 0

    # One meaning for --limit in both modes: the first N tasks, in order.  The
    # limit also bounds the enumeration itself, so a small batch never pages
    # (or fails) on the whole backlog; without one the whole list is read first.
    task_ids = itertools.islice(
        args.task if args.task else iter_held_task_ids(limit=args.limit), args.limit
    )
    counts: collections.Counter[str] = collections.Counter()
    examined = 0
    enumeration_error: str | None = None
    iterator = iter(task_ids)
    while True:
        try:
            task_id = next(iterator)
        except StopIteration:
            break
        except RuntimeError as exc:
            # The held-task list itself could not be read: report it as a
            # failure with its own record, never as an empty or complete run.
            enumeration_error = str(exc)
            counts["failed"] += 1
            print(
                json.dumps(
                    {
                        "outcome": "failed",
                        "detail": f"enumeration: {enumeration_error}"[:200],
                    },
                    sort_keys=True,
                )
            )
            break
        try:
            # Only a blanket run keeps a deliberately retired hold retired; a
            # task the caller named is refiled as asked.
            result = reissue_held_task_checkpoint(
                task_id, apply=args.apply, keep_retired=not args.task
            )
            record = {
                "task_id": result.task_id,
                "outcome": result.outcome,
                "detail": result.detail,
                "checkpoint_id": result.checkpoint_id,
                "superseded": result.superseded,
                "remaining": result.remaining,
            }
        except Exception as exc:  # noqa: BLE001 - one bad task must not stop the run
            record = {
                "task_id": task_id,
                "outcome": "failed",
                "detail": f"{type(exc).__name__}: {exc}"[:200],
            }
        counts[record["outcome"]] += 1
        examined += 1
        print(json.dumps(record, sort_keys=True))
    print(
        json.dumps(
            {
                "summary": dict(counts),
                "examined": examined,
                "applied": args.apply,
            },
            sort_keys=True,
        )
    )
    # A read or write failure, an unreadable checkpoint list, or a partial
    # retirement means recovery is not
    # complete: exit non-zero so "rerun until zero" is a reliable contract.
    return (
        1
        if counts.get("failed") or counts.get("unknown") or counts.get("incomplete")
        else 0
    )


if __name__ == "__main__":
    raise SystemExit(main())
