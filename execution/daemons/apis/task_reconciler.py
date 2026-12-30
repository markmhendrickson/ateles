"""
task_reconciler.py — Apis level-triggered reconciliation sweep (ateles#586).

WHY THIS EXISTS
---------------
Apis dispatches tasks edge-triggered, off the `task.created` SSE event. That is
fine while the event stream is healthy and catastrophic when it is not: a task
created during an outage produces exactly one event, nobody consumes it, and
nothing ever looks at that task again. It stays `pending` forever.

ateles#589 is the proof. `NEOTOMA_SSE_SUBSCRIPTION_ID_APIS` was absent from the
Apis process, `sse_client.py` logged a warning and returned, and the dispatcher
was deaf to task events for 88 days — 67,450 silent skips, last task event
2026-06-04, ~100 tasks stranded `pending`.

Restoring that env var is the repair. This module is the *durability backstop*
that makes the next outage survivable, and it is needed regardless of the env
fix: nothing in the swarm re-examines an existing `pending` task.

`task_watchdog.py` explicitly does NOT cover this. It manages FAILED and stalled
ROUTED/EXECUTING tasks — work that started and got stuck. It classifies
`pending` as NONE ("the SSE create path owns it"), which was true only while the
SSE create path was alive. A task that was NEVER dispatched is invisible to it.
This module owns exactly that hole and nothing else.

WHAT IT DOES
------------
Every APIS_RECONCILE_INTERVAL_SECONDS, read a bounded slice of the task table,
keep the rows that are `pending`, un-owned by any in-flight dispatch, and older
than a grace window, then attempt up to APIS_RECONCILE_MAX_PER_SWEEP of them
through the SAME `dispatch_task` used by the SSE path — so the confidence x
blast-radius execution gate still applies and high-blast work still holds for a
checkpoint. The sweep does not dispatch anything; it hands each task to Apis's
dispatcher.

READING THE TABLE
-----------------
`POST /entities/query` caps hydrated pages at 500 rows and returns an opaque
`next_cursor`. A single fixed query therefore reads the same entity-id-ordered
slice on every pass and can never reach a pending task outside it.

The current Neotoma contract has a server-side `snapshot_filters` field, but a
status-equals-pending query cannot include legacy tasks whose status is absent;
those are intentionally sweepable here. The reconciler therefore keeps status
selection client-side and walks the canonical cursor instead of maintaining two
different candidate paths.

The cursor is resumable and bounded: APIS_RECONCILE_PAGES_PER_SWEEP pages per
pass, resume where the last pass stopped, and restart from the head once the end
is reached. Every pending task is eventually reachable without making any one
pass scan the whole table.

When the per-sweep dispatch-attempt cap is hit part-way through a page, the
cursor is deliberately NOT advanced past that page. The next pass re-reads it
and drains the rest; the claim ledger keeps already-attempted rows from
consuming that pass's budget. A dispatcher exception still consumes one attempt
so a failing backlog cannot bypass the fan-out bound.

Query unavailability is not an empty page. A missing bearer token or a query
error leaves the cursor on the unread page, reports an incomplete scan, and
does not announce that the end of the table was reached.

NOT DOUBLE-DISPATCHING (the correctness crux)
---------------------------------------------
Three independent layers, each covering a case the others miss:

  1. STATUS FILTER. Only `pending` (or an empty/absent status) is eligible.
     `dispatch_task` writes ROUTED before the readiness gate, the execution
     gate, and any spawn — so from the instant the SSE path picks a task up it
     is no longer `pending` and no longer selectable here. Every other status
     (routed/executing/awaiting_*/failed/blocked/done/...) is skipped with a
     logged reason; failed and stalled work belongs to the watchdog, and
     awaiting_approval belongs to the operator.

  2. GRACE WINDOW. Layer 1 has a race: a task created two seconds ago may be
     inside `dispatch_task` right now with its ROUTED correction still in
     flight. So a task must have been untouched for at least
     APIS_RECONCILE_GRACE_SECONDS (default 900s, comfortably longer than a
     dispatch takes to reach its ROUTED write) before the sweep will consider
     it. A live SSE path therefore always wins the race; the sweep only ever
     sees tasks the event path demonstrably did not take.

  3. IN-PROCESS CLAIM LEDGER. Status writes are fail-OPEN by design
     (`set_task_status` logs and returns False rather than raising). If the
     ROUTED write is lost, the task still reads `pending` on the next pass and
     layers 1+2 would both re-select it. So the reconciler records every task
     id it has dispatched and refuses to dispatch a claimed id again, for the
     lifetime of the process. A restart clears the ledger, which is safe: after
     a restart layer 1 governs, and the re-dispatched work is the same
     idempotent skill invocation the watchdog's retry path already performs.

Claims are never released on success. This sweep's job is to give a stranded
task its FIRST dispatch; retry-after-failure is the watchdog's job and stays
there, so a task cannot be retried by two mechanisms on different schedules.

BOUNDED PER PASS
----------------
~100 tasks are waiting right now. Fanning all of them into T4 agents in one
pass would be its own incident. APIS_RECONCILE_MAX_PER_SWEEP (default 5) caps
dispatch attempts per pass; the remainder are logged as deferred and picked up
next pass, so the backlog drains at a visible, controlled rate instead of
stampeding.

OBSERVABILITY
-------------
A silent sweep would reproduce exactly the invisibility this fixes. Every pass
logs its counts, every skip logs a reason at task granularity, and the reasons
are a closed vocabulary (SkipReason) so they can be counted and alerted on.

Environment:
  APIS_RECONCILE_ENABLED           "1" to run the sweep (default: "0" — off).
  APIS_RECONCILE_INTERVAL_SECONDS  Sweep cadence (default: 900).
  APIS_RECONCILE_MAX_PER_SWEEP     Max dispatch attempts per pass (default: 5).
  APIS_RECONCILE_GRACE_SECONDS     Min task age before eligible (default: 900).
  APIS_RECONCILE_QUERY_LIMIT       Rows fetched per page (default: 500).
  APIS_RECONCILE_PAGES_PER_SWEEP   Pages walked per pass (default: 5).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from enum import Enum

import httpx

# Allow standalone execution by putting the repo root on the path; inside the
# daemon, apis.py has already done this before importing us.
import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in _sys.path:
    _sys.path.insert(0, str(_REPO_ROOT))

from lib.daemon_runtime.task_lifecycle import TaskStatus, normalize  # noqa: E402
from lib.daemon_runtime import gating  # noqa: E402

# Sibling daemon module (imported bare, as apis.py does at runtime).
import cloud_only  # noqa: E402
from task_watchdog import _age_seconds as _watchdog_age  # noqa: E402

log = logging.getLogger("apis.reconciler")

NEOTOMA_BASE_URL = os.environ.get(
    "NEOTOMA_BASE_URL", "https://neotoma.markmhendrickson.com"
)
NEOTOMA_BEARER_TOKEN = os.environ.get("NEOTOMA_BEARER_TOKEN", "")

# Off by default. See module docstring + the PR: the first pass runs against a
# ~100-task backlog, so the operator turns this on deliberately, watches one
# pass, and leaves it on.
ENABLED = os.environ.get("APIS_RECONCILE_ENABLED", "0") == "1"

# Sweep cadence. Slower than the watchdog (300s): this is a backstop for a rare
# failure, not a hot loop, and every pass costs a full task query.
INTERVAL_SECONDS = max(
    60, int(os.environ.get("APIS_RECONCILE_INTERVAL_SECONDS", "900"))
)

# Bounded fan-out per pass — the cap that keeps a backlog drain from becoming
# its own incident.
MAX_PER_SWEEP = max(1, int(os.environ.get("APIS_RECONCILE_MAX_PER_SWEEP", "5")))

# Double-dispatch layer 2: a task must be this old (untouched) before the sweep
# will consider it, so a live SSE dispatch always wins the race to ROUTED.
GRACE_SECONDS = max(60, int(os.environ.get("APIS_RECONCILE_GRACE_SECONDS", "900")))

# Rows fetched per page. Status stays client-side so absent-status legacy tasks
# and explicit `pending` tasks follow the same dispatch path.
QUERY_LIMIT = max(50, int(os.environ.get("APIS_RECONCILE_QUERY_LIMIT", "500")))

# Bound query work independently from dispatch fan-out. The cursor resumes on
# the next pass, so every row remains reachable without one pass scanning the
# whole task table.
PAGES_PER_SWEEP = max(1, int(os.environ.get("APIS_RECONCILE_PAGES_PER_SWEEP", "5")))

# Double-dispatch layer 1: the only statuses this sweep will act on. An absent
# or empty status counts as pending — legacy rows predate the lifecycle field.
_SWEEPABLE = frozenset({TaskStatus.PENDING.value, ""})

_FINISHED_HOLD_TASKS = frozenset({"done", "superseded", "cancelled"})
TERMINAL_HOLD_PAGE_SIZE = 10
TERMINAL_HOLD_INTERVAL_SECONDS = 900


def sweep_terminal_holds(
    *, dry_run: bool = True, offset: int = 0,
    dry_run_output: list[tuple[str, str, str]] | None = None,
) -> tuple[dict[str, int], int]:
    """Examine one filtered checkpoint page; only retire proven finished tasks.

    Offset pagination cannot share a cursor with snapshot filters. A changing
    result set can move rows during a pass, so every completed pass restarts at
    zero; no checkpoint is treated as absent because one page failed.
    """
    counts = {key: 0 for key in (
        "scanned", "closed", "would_close", "live", "unreadable_task",
        "unreadable_checkpoint", "failed_close", "query_failed",
    )}
    with gating.paced_requests(1.0):
        page = gating.query_entities(
            "checkpoint_brief",
            snapshot_filters={"status": gating.CHECKPOINT_AWAITING_OPERATOR},
            offset=offset,
            limit=TERMINAL_HOLD_PAGE_SIZE,
        )
        if page is None:
            counts["query_failed"] += 1
            return counts, offset
        rows = page.get("entities")
        total = page.get("total")
        if (
            not isinstance(rows, list)
            or not isinstance(total, int) or isinstance(total, bool)
            or (rows and total < offset + len(rows))
            or (not rows and offset < total)
            or any(not isinstance(row, dict) for row in rows)
            or ("has_more" in page and (
                not isinstance(page["has_more"], bool)
                or page["has_more"] != (offset + len(rows) < total)
            ))
        ):
            counts["query_failed"] += 1
            return counts, offset
        if not rows and total <= offset:
            return counts, 0
        for row in rows:
            counts["scanned"] += 1
            hold_id = row.get("entity_id")
            snapshot = row.get("snapshot")
            if isinstance(snapshot, dict) and isinstance(snapshot.get("snapshot"), dict):
                snapshot = snapshot["snapshot"]
            task_id = snapshot.get("task_entity_id") if isinstance(snapshot, dict) else None
            if (
                not isinstance(hold_id, str) or not hold_id
                or not isinstance(task_id, str) or not task_id
                or not isinstance(snapshot, dict)
                or snapshot.get("status") != gating.CHECKPOINT_AWAITING_OPERATOR
            ):
                counts["unreadable_checkpoint"] += 1
                continue
            task = None
            for _ in range(2):
                try:
                    task = gating.fetch_task_snapshot(task_id)
                except Exception:  # noqa: BLE001 — read failures leave the hold
                    task = None
                if task is not None:
                    break
            if task is None:
                counts["unreadable_task"] += 1
                continue
            status = str(task.get("status") or "").strip().lower()
            if status not in _FINISHED_HOLD_TASKS:
                counts["live"] += 1
                continue
            if dry_run:
                counts["would_close"] += 1
                if dry_run_output is not None:
                    dry_run_output.append((hold_id, task_id, status))
                continue
            if gating.supersede_checkpoint(
                hold_id, handler="apis-terminal-hold-sweep",
                reason="task finished", task_status=status,
            ):
                counts["closed"] += 1
            else:
                counts["failed_close"] += 1
    next_offset = offset + len(rows)
    return counts, 0 if next_offset >= total else next_offset


async def run_terminal_hold_sweep() -> None:
    """Run the automatic sweep without blocking Apis's event loop."""
    offset = 0
    while True:
        try:
            counts, offset = await asyncio.to_thread(
                sweep_terminal_holds, dry_run=False, offset=offset
            )
            log.info("[terminal-holds] sweep: %s next_offset=%s", counts, offset)
        except Exception as exc:  # noqa: BLE001
            log.warning("[terminal-holds] sweep failed: %s", exc)
        await asyncio.sleep(TERMINAL_HOLD_INTERVAL_SECONDS)


class SkipReason(str, Enum):
    """Closed vocabulary of why a scanned task was not dispatched.

    Closed so skips can be counted and alerted on. A silent sweep reproduces the
    invisibility this module exists to fix, so every scanned-but-skipped task
    resolves to exactly one of these and is logged with it.
    """

    NOT_PENDING = "not_pending"  # layer 1: another mechanism owns it
    WITHIN_GRACE = "within_grace"  # layer 2: SSE may still be dispatching it
    ALREADY_CLAIMED = "already_claimed"  # layer 3: this sweep dispatched it before
    CAP_REACHED = "cap_reached"  # bounded fan-out: deferred to next pass


class QueryUnavailableError(RuntimeError):
    """The task table could not be queried; this is not an empty result."""


@dataclass
class TaskReconciler:
    """Level-triggered sweeper for tasks the edge-triggered path never saw.

    Holds the in-process claim ledger (double-dispatch layer 3).
    """

    max_per_sweep: int = MAX_PER_SWEEP
    grace_seconds: int = GRACE_SECONDS
    pages_per_sweep: int = PAGES_PER_SWEEP
    _claimed: set[str] = field(default_factory=set)
    _cursor: str | None = None

    # ── pure decision logic (unit-tested) ──────────────────────────────────

    def is_claimed(self, task_id: str) -> bool:
        return task_id in self._claimed

    def claim(self, task_id: str) -> None:
        """Record a dispatch. Never released — first dispatch only; retries are
        the watchdog's job, so a task is never retried by two mechanisms."""
        self._claimed.add(task_id)

    def should_dispatch(
        self, task_id: str, status: str, age_seconds: float | None
    ) -> SkipReason | None:
        """Return None when the task should be dispatched, else why it is skipped.

        Applies double-dispatch layers 1-3 in order. The cap (bounded fan-out) is
        applied by the caller, since it depends on how many were dispatched
        earlier in the same pass.
        """
        # Layer 1 — status. dispatch_task writes ROUTED before any gate or spawn,
        # so anything the SSE path has touched has already left `pending`.
        if normalize(status) not in _SWEEPABLE:
            return SkipReason.NOT_PENDING

        # Layer 2 — grace window. An unknown age (no parseable timestamp) is
        # treated as within grace: fail SAFE toward not dispatching, since the
        # cost of a missed pass is one more sweep interval and the cost of a
        # wrong dispatch is duplicated agent work.
        if age_seconds is None or age_seconds < self.grace_seconds:
            return SkipReason.WITHIN_GRACE

        # Layer 3 — claim ledger. Covers a lost (fail-open) ROUTED write.
        if self.is_claimed(task_id):
            return SkipReason.ALREADY_CLAIMED

        return None

    # ── I/O (fail-open) ────────────────────────────────────────────────────

    async def sweep(self, dispatch_fn) -> dict:
        """One pass. Returns a counts dict; never raises.

        `dispatch_fn(task_id, snapshot, trigger)` is Apis's dispatch_task
        closure — the SAME entry point the SSE path uses, so the readiness gate
        and the confidence x blast-radius execution gate both still apply and
        high-blast work is held for an operator checkpoint rather than executed.
        """
        now = time.time()
        counts = {
            "scanned": 0,
            "pages_read": 0,
            "scan_complete": False,
            "query_unavailable": 0,
            "query_errors": 0,
            "dispatch_attempted": 0,
            "dispatched": 0,
            "dispatch_failed": 0,
            SkipReason.NOT_PENDING.value: 0,
            SkipReason.WITHIN_GRACE.value: 0,
            SkipReason.ALREADY_CLAIMED.value: 0,
            SkipReason.CAP_REACHED.value: 0,
        }
        page_cursor = self._cursor
        for _ in range(self.pages_per_sweep):
            try:
                page, next_cursor = _query_tasks(QUERY_LIMIT, page_cursor)
            except QueryUnavailableError as exc:
                counts["query_unavailable"] += 1
                log.warning(
                    "[reconciler] query-unavailable cursor=%r: %s",
                    page_cursor,
                    exc,
                )
                break
            except Exception as exc:  # noqa: BLE001 — a query error never kills the loop
                # Fail-open per iteration, but not fail-past: keep the cursor at
                # this page so the next pass retries instead of stranding it.
                counts["query_errors"] += 1
                log.warning(
                    "[reconciler] query-error cursor=%r: %s: %s",
                    page_cursor,
                    type(exc).__name__,
                    exc,
                )
                break

            counts["pages_read"] += 1
            deferred_here = await self._process_page(page, counts, now, dispatch_fn)

            if deferred_here:
                self._cursor = page_cursor
                break

            if next_cursor is not None and next_cursor == page_cursor:
                counts["query_errors"] += 1
                log.warning(
                    "[reconciler] query-error cursor did not advance: %r",
                    page_cursor,
                )
                break

            page_cursor = next_cursor
            self._cursor = page_cursor
            if page_cursor is None:
                counts["scan_complete"] = True
                log.info(
                    "[reconciler] reached the end of the task table — next pass "
                    "restarts from the head"
                )
                break
        else:
            log.info(
                "[reconciler] scan deferred after %s page(s); next pass resumes "
                "at cursor=%r",
                self.pages_per_sweep,
                self._cursor,
            )

        # Always log the pass, even an empty one: "the sweep ran and found
        # nothing" and "the sweep did not run" must not look the same.
        log.info("[reconciler] sweep: %s", counts)
        deferred = counts[SkipReason.CAP_REACHED.value]
        if deferred:
            log.info(
                "[reconciler] %s eligible task(s) deferred by the per-sweep cap "
                "(%s) — next pass in %ss",
                deferred,
                self.max_per_sweep,
                INTERVAL_SECONDS,
            )
        return counts

    async def _process_page(self, tasks, counts: dict, now: float, dispatch_fn) -> bool:
        """Process one page and report whether its eligible rows were deferred."""
        deferred_before = counts[SkipReason.CAP_REACHED.value]
        for entity_id, snapshot in tasks:
            counts["scanned"] += 1
            status = snapshot.get("status", "")
            age = _age_seconds(snapshot, now)
            title = str(snapshot.get("title", "(untitled)"))[:60]

            skip = self.should_dispatch(entity_id, status, age)

            # Bounded fan-out: an otherwise-eligible task past the cap is
            # DEFERRED, not skipped for cause — it is picked up next pass.
            if skip is None and counts["dispatch_attempted"] >= self.max_per_sweep:
                skip = SkipReason.CAP_REACHED

            if skip is not None:
                counts[skip.value] += 1
                # Per-task granularity for the skips that represent a JUDGEMENT
                # about that task (it is owned elsewhere / it may be racing SSE
                # / we already dispatched it). The two bulk reasons log at DEBUG
                # and are reported as totals below instead: NOT_PENDING is every
                # done/routed task in the page, and CAP_REACHED is the undrained
                # backlog — hundreds of identical lines would bury the few that
                # matter.
                _log = (
                    log.debug
                    if skip in (SkipReason.NOT_PENDING, SkipReason.CAP_REACHED)
                    else log.info
                )
                _log(
                    "[reconciler] skip %s (%s): status=%s age=%ss title=%r",
                    entity_id,
                    skip.value,
                    normalize(status) or "(none)",
                    int(age) if age is not None else "unknown",
                    title,
                )
                continue

            # Claim BEFORE dispatching. If the dispatch raises, the task stays
            # claimed for this process — deliberate: a task that crashed the
            # dispatcher must not be re-thrown at it every 15 minutes. The
            # watchdog and the operator own recovery from there.
            self.claim(entity_id)
            log.info(
                "[reconciler] dispatching stranded task %s (age=%ss, pending since "
                "creation, never seen by the event path): %r",
                entity_id,
                int(age or 0),
                title,
            )
            try:
                counts["dispatch_attempted"] += 1
                await dispatch_fn(entity_id, snapshot, "reconcile")
                counts["dispatched"] += 1
            except Exception as exc:  # noqa: BLE001 — one bad task never kills the sweep
                counts["dispatch_failed"] += 1
                log.warning(
                    "[reconciler] dispatch of %s failed: %s: %s",
                    entity_id,
                    type(exc).__name__,
                    exc,
                )

        return counts[SkipReason.CAP_REACHED.value] > deferred_before

    async def run(self, dispatch_fn) -> None:
        """Sweep forever on INTERVAL_SECONDS. Fail-open per iteration."""
        if cloud_only.skip_catch_up("task reconciliation sweep", log):
            return
        if not ENABLED:
            log.info(
                "[reconciler] DISABLED (APIS_RECONCILE_ENABLED != 1) — stranded "
                "pending tasks will NOT be reconciled. See ateles#586."
            )
            return
        log.info(
            "[reconciler] starting (interval=%ss, cap=%s/sweep, grace=%ss, "
            "page=%s rows x %s pages/sweep)",
            INTERVAL_SECONDS,
            self.max_per_sweep,
            self.grace_seconds,
            QUERY_LIMIT,
            self.pages_per_sweep,
        )
        while True:
            try:
                await self.sweep(dispatch_fn)
            except Exception as exc:  # noqa: BLE001 — never crash the daemon
                log.warning("[reconciler] sweep error (ignored): %s", exc)
            await asyncio.sleep(INTERVAL_SECONDS)


# ── module-level I/O helpers ────────────────────────────────────────────────


def _query_tasks(
    limit: int, cursor: str | None = None
) -> tuple[list[tuple[str, dict]], str | None]:
    """Return one task page and its opaque continuation cursor.

    Raises on transport error or query unavailability (the caller records and
    swallows it). A missing bearer token is unavailable, never an empty page.
    """
    if not NEOTOMA_BEARER_TOKEN:
        raise QueryUnavailableError("no bearer token — cannot query tasks")
    body: dict = {"entity_type": "task", "limit": limit}
    if cursor:
        body["cursor"] = cursor
    resp = httpx.post(
        f"{NEOTOMA_BASE_URL}/entities/query",
        headers={"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"},
        json=body,
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    rows = data.get("entities") or data.get("results") or []
    out: list[tuple[str, dict]] = []
    for row in rows:
        eid = row.get("entity_id") or row.get("id")
        snap = _unwrap_snapshot(row)
        if eid and isinstance(snap, dict):
            out.append((eid, snap))
    return out, data.get("next_cursor") or None


# Stamps that live at the ROW level of an EntitySnapshot, as siblings of
# `snapshot` rather than inside it (openapi.yaml: `computed_at` and
# `last_observation_at` are declared alongside `snapshot` on EntitySnapshot).
# Dropping them is not cosmetic: `_age_seconds` looks for exactly these keys,
# so a row whose own snapshot carries no stamp read as ageless, which
# should_dispatch maps to WITHIN_GRACE — skipped on every pass, forever. The
# fail-safe had no expiry because nothing would ever give that row an age, and
# on the measured backlog that was 463 of 474 pending tasks (ateles#598 pm
# lens, confirmed at contract level by the steward).
_ROW_LEVEL_STAMPS = ("last_observation_at", "computed_at")


def _unwrap_snapshot(row: dict) -> dict:
    """Tolerate the several snapshot nesting shapes Neotoma returns.

    Row-level stamps are carried down into the returned dict so the age
    calculation can see them, WITHOUT letting them shadow a stamp the snapshot
    already carries: `updated_at` inside the snapshot is the semantically
    correct signal (it moves when the SSE path writes ROUTED), and the
    row-level stamps are the weaker fallback because they move on any
    observation write, not just a dispatch. `_age_seconds` already encodes that
    precedence; this only ensures the fallbacks are present to be considered.
    """
    snap = row.get("snapshot")
    if isinstance(snap, dict):
        inner = snap.get("snapshot")
        base = inner if isinstance(inner, dict) else snap
        carried = {
            k: row[k]
            for k in _ROW_LEVEL_STAMPS
            if k in row and k not in base and row[k] is not None
        }
        return {**base, **carried} if carried else base
    return row


# Timestamp parsing is shared verbatim with the watchdog — same entity, same
# stamp fields, same tolerance for Neotoma's several shapes. `updated_at` is
# preferred there, which is exactly what the grace window needs: that stamp moves
# when the SSE path writes ROUTED, so a task actively being dispatched reads as
# young and stays inside the window.
_age_seconds = _watchdog_age


def _iso_ago(seconds_ago: float) -> str:
    """ISO-8601 UTC stamp `seconds_ago` in the past. Test/diagnostic helper —
    the sweep's age logic is driven entirely by these stamps, so constructing
    them correctly is part of the module's contract rather than the tests'."""
    from datetime import datetime, timezone

    return datetime.fromtimestamp(
        time.time() - seconds_ago, tz=timezone.utc
    ).isoformat()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Inspect pending terminal-task checkpoints")
    parser.add_argument("--terminal-holds-dry-run", action="store_true", required=True)
    parser.parse_args()
    scan_offset = 0
    while True:
        proposed: list[tuple[str, str, str]] = []
        summary, following_offset = sweep_terminal_holds(
            dry_run=True, offset=scan_offset, dry_run_output=proposed
        )
        for hold_id, task_id, status in proposed:
            print(f"would close checkpoint {hold_id} for task {task_id} ({status})")
        print(f"page offset={scan_offset}: {summary}")
        if summary["query_failed"]:
            raise SystemExit(1)
        if following_offset == 0:
            break
        scan_offset = following_offset
        time.sleep(1)
