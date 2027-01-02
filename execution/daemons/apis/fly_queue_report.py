"""Report Fly queue waiters whose owning dispatcher process has died."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import fly_machine_status
import fly_runner
from lib.daemon_runtime.gating import fetch_task_snapshot_and_version
from lib.daemon_runtime.task_lifecycle import set_task_field_if_version
from lib.notify import Priority


PREFIX = "Fly queued build found after dispatcher restart; not re-queued: "
log = logging.getLogger("apis.fly_queue_report")


def _send(notifier, message: str, key: str) -> None:
    try:
        sent = notifier.send(message, priority=Priority.BLOCKER, handler="apis",
                             dedupe_key=key, retryable=True)
        if sent is not True:
            log.error("Fly queue report alert was not accepted: %s", key)
    except Exception:
        log.exception("Fly queue report alert could not be sent: %s", key)


def _note_once(task_id: str, run_id: str, reason: str) -> bool:
    """Use the task's existing notes and versioned write as the receipt."""
    snapshot, version = fetch_task_snapshot_and_version(task_id)
    if not isinstance(snapshot, dict) or not isinstance(version, str) or not version:
        return False
    previous = snapshot.get("notes")
    if previous is None:
        previous = ""
    if not isinstance(previous, str):
        return False
    line = PREFIX + reason
    if f"{PREFIX}waiter {run_id}:" in previous:
        return True
    dated = datetime.now(timezone.utc).isoformat(timespec="seconds") + ": " + line
    value = previous + ("\n" if previous else "") + dated
    written = set_task_field_if_version(task_id, "notes", value,
                                        expected_version=version, handler="apis",
                                        key_suffix=f"fly-queue-report-{run_id}-{version}")
    if not written.ok:
        return False
    saved, _ = fetch_task_snapshot_and_version(task_id)
    return isinstance(saved, dict) and saved.get("notes") == value


async def report_dead_waiters(notifier, *,
                              suppress_unknown_causes: frozenset[str] | set[str] = frozenset()) -> None:
    """Observe only; an unknown ledger or Fly read produces one blocker alert."""
    affected: set[str] = set()
    ledger = None
    snapshot_loaded = False
    try:
        ledger = fly_runner.FlyLedger(fly_runner.FlyConfig.from_env().ledger_path)
        if not ledger.path.exists():
            raise fly_runner.FlyLedgerError("missing ledger")
        doc = await asyncio.to_thread(ledger.snapshot)
        snapshot_loaded = True
        waiters = doc.get("queue_waiters", {})
        affected = {row["task_id"] for row in waiters.values()}
        owners = doc["owners"]
        if any(row["owner"] not in owners for row in waiters.values()
               if not row.get("review", False)):
            raise ValueError("queue owner record missing")
        claims = doc["recovery_claims"] if "recovery_claims" in doc else {}
        dead = [(run_id, row) for run_id, row in waiters.items()
                if not row.get("review", False)
                and row["task_id"] not in claims
                and fly_runner.owner_provably_dead(owners.get(row["owner"]))]
        if not dead:
            return
        affected = {row["task_id"] for _, row in dead}
        if any(fly_machine_status._run_id_view(run_id) is None
               or fly_machine_status._safe_id(row["task_id"]) is None
               for run_id, row in dead):
            raise ValueError("unreportable queue identity")
        providers = tuple(sorted({row["provider"] for _, row in dead}))
        machines = await fly_machine_status.collect(providers)
        fly_machine_status._check_envelope(machines)
        if not machines["complete"]:
            raise ValueError("incomplete Fly machine read")
        active = {value for row in machines["machines"]
                  for value in (row["run_id"], row["job_run_id"]) if value}
    except Exception:
        if ledger is not None and not snapshot_loaded:
            affected = fly_runner.queued_task_ids_in_unreadable_ledger(ledger)
        affected = {task_id for task_id in affected
                    if fly_machine_status._safe_id(task_id) is not None}
        # A startup alert may cover only the task ids it actually named.
        uncovered = affected - suppress_unknown_causes
        if uncovered or not affected:
            task_text = (" Affected queued tasks: " + ", ".join(sorted(uncovered)) + "."
                         if uncovered else " Queued task ids unavailable.")
            key = ("fly-queue-report:unknown:" + ",".join(sorted(uncovered))
                   if uncovered else "fly-queue-report:unknown")
            _send(notifier, "Fly queued build report blocked: ledger or machine state is unknown; "
                  "no task note was written." + task_text, key)
        return

    for run_id, row in dead:
        task_id = row["task_id"]
        reason = (f"waiter {run_id}: a run is in flight, so it was not re-queued"
                  if run_id in active else f"waiter {run_id}: owner process is dead")
        try:
            saved = await asyncio.to_thread(_note_once, task_id, run_id, reason)
        except Exception:
            saved = False
        if not saved:
            _send(notifier, f"Fly queued build report blocked for task {task_id}: "
                  "task note could not be confirmed.", f"fly-queue-report:note:{run_id}")
        elif run_id not in active:
            _send(notifier, f"Fly queued build found after dispatcher restart: task "
                  f"{task_id}; {reason}; not re-queued.", f"fly-queue-report:{run_id}")
