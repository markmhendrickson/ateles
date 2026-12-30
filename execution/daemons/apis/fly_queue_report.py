"""Report Fly queue waiters whose owning dispatcher process has died."""

from __future__ import annotations

import asyncio
import argparse
import copy
import json
import sys
import time
from datetime import datetime, timezone

import fly_delivery_receipt
import fly_machine_status
import fly_runner
from lib.daemon_runtime.gating import fetch_task_snapshot_and_version
from lib.daemon_runtime.task_lifecycle import set_task_field_if_version
from lib.notify import Priority


PREFIX = "Fly queued build found after dispatcher restart; not re-queued: "


def queue_counts(doc: dict) -> dict[str, int]:
    """Count live and provably dead waiters from one validated ledger view."""
    owners = doc["owners"]
    waiters = doc.get("queue_waiters", {})
    stale = sum(fly_runner.owner_provably_dead(owners.get(row["owner"]))
                for row in waiters.values())
    return {"live": len(waiters) - stale, "stale": stale}


def prune_stale(ledger: fly_runner.FlyLedger, *, confirm: bool = False) -> dict:
    """Dry-run by default; remove dead non-review waiters under the ledger lock."""
    with ledger._locked():
        if not ledger.path.exists():
            raise fly_runner.FlyLedgerError("missing ledger")
        snap = ledger._snapshot(time.time())
        _, before = ledger._read_document()
        waiters = snap.queue_waiters
        owners = snap.owners
        candidates = [key for key, row in waiters.items()
                      if not row.get("review", False)
                      and fly_runner.owner_provably_dead(owners.get(row["owner"]))]
        counts = queue_counts(snap.document())
        if not confirm or not candidates:
            return {**counts, "candidates": candidates, "removed": []}

        expected = copy.deepcopy(before)
        for key in candidates:
            del expected["queue_waiters"][key]
        # Audit intents are durable before the ledger replacement. An audit
        # failure leaves the ledger untouched; an interrupted write is visible.
        for key in candidates:
            fly_delivery_receipt._append_audit(ledger, {
                "action": "prune_stale_queue_waiter", "stage": "removing",
                "key": key, "at": datetime.now(timezone.utc).isoformat()})
        ledger._save(expected)
        _, saved = ledger._read_document()
        if saved != expected:
            raise fly_runner.FlyLedgerError("queue prune read-back differs from expected ledger")
        for key in candidates:
            fly_delivery_receipt._append_audit(ledger, {
                "action": "prune_stale_queue_waiter", "stage": "removed",
                "key": key, "at": datetime.now(timezone.utc).isoformat()})
        return {**counts, "candidates": candidates, "removed": candidates}


def main(argv: list[str] | None = None, *, ledger=None, out=None, err=None) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    parser = argparse.ArgumentParser(description="Report Fly queue waiters and prune stale rows")
    parser.add_argument("--prune-stale", action="store_true", help="show removable stale keys")
    parser.add_argument("--confirm", action="store_true", help="remove stale non-review keys")
    args = parser.parse_args(argv)
    if args.confirm and not args.prune_stale:
        parser.error("--confirm requires --prune-stale")
    try:
        ledger = ledger or fly_runner.FlyLedger(fly_runner.FlyConfig.from_env().ledger_path)
        result = prune_stale(ledger, confirm=args.confirm)
        if not args.prune_stale:
            result = {key: result[key] for key in ("live", "stale")}
    except Exception as exc:
        print(f"Fly queue report unknown: {type(exc).__name__}", file=err)
        return 2
    print(json.dumps(result, sort_keys=True), file=out)
    return 0


def _send(notifier, message: str, key: str) -> None:
    notifier.send(message, priority=Priority.BLOCKER, handler="apis",
                  dedupe_key=key, retryable=True)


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


async def report_dead_waiters(notifier) -> None:
    """Observe only; an unknown ledger or Fly read produces one blocker alert."""
    try:
        ledger = fly_runner.FlyLedger(fly_runner.FlyConfig.from_env().ledger_path)
        if not ledger.path.exists():
            raise fly_runner.FlyLedgerError("missing ledger")
        doc = await asyncio.to_thread(ledger.snapshot)
        waiters = doc.get("queue_waiters", {})
        owners = doc["owners"]
        if any(row["owner"] not in owners for row in waiters.values()
               if not row.get("review", False)):
            raise ValueError("queue owner record missing")
        dead = [(run_id, row) for run_id, row in waiters.items()
                if not row.get("review", False)
                and fly_runner.owner_provably_dead(owners.get(row["owner"]))]
        if not dead:
            return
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
        _send(notifier, "Fly queued build report blocked: ledger or machine state is unknown; "
              "no task note was written.", "fly-queue-report:unknown")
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


if __name__ == "__main__":
    raise SystemExit(main())
