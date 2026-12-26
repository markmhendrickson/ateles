"""
lib/daemon_runtime/task_lifecycle.py — the task status state machine.

Task #1 of the "Task-spine loop + cloud-hosted swarm" plan
(Neotoma plan ent_aff87747b49e338790568af6). Promotes `task.status` from an
ad-hoc string the dispatcher only *logged* into a real lifecycle that the
dispatcher *owns* and writes at every transition, so no task can silently fall
off the loop:

    pending ─▶ routed ─▶ executing ─▶ verified ─▶ done        (happy path)
                 │           │
                 │           ├─▶ failed ─▶ routed   (retry, by the watchdog)
                 │           └─▶ failed ─▶ blocked  (retries exhausted)
                 ├─▶ awaiting_approval ─▶ routed | declined   (gate checkpoint)
              blocked ─▶ routed                     (operator remediation)

Design split (so this module stays focused and the SSE loop never blocks):
  * THIS module owns the *vocabulary*, the *transition graph*, the *retry
    policy* (max attempts + backoff schedule), and the status-write I/O.
  * Apis (the dispatcher) writes ROUTED / EXECUTING / DONE / FAILED /
    AWAITING_APPROVAL inline as it dispatches — no inline sleeping.
  * The stall watchdog (plan task ent_3cdd75de7cd279e7170c2ac8) consumes the
    retry policy here to re-dispatch FAILED tasks with backoff out-of-band and
    escalate once attempts are exhausted.

I/O mirrors gating.py exactly: httpx + bearer token, fail-OPEN — a status write
that can't reach Neotoma logs and returns False but never raises into the
dispatch loop. Only declared task-schema fields are written (status,
blocked_reason, result, remediation_id); the persistent per-task attempt counter
needs a new schema field and is tracked as a follow-up (the watchdog can hold
attempts in memory until then).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from enum import Enum

import httpx

log = logging.getLogger(__name__)

NEOTOMA_BASE_URL = os.environ.get(
    "NEOTOMA_BASE_URL", "https://neotoma.markmhendrickson.com"
)
NEOTOMA_BEARER_TOKEN = os.environ.get("NEOTOMA_BEARER_TOKEN", "")


class TaskStatus(str, Enum):
    """Canonical task lifecycle vocabulary.

    Values that already existed in prod data (pending, done, blocked, declined,
    superseded, in_progress) keep their spelling so this layers onto live tasks
    without a migration; the new states (routed, executing, verified, failed,
    awaiting_approval) name the transitions the dispatcher now makes explicit.
    `todo` is a reader alias for pending; `in_progress` is recognized but parked.
    """

    PENDING = "pending"               # created, not yet routed
    ROUTED = "routed"                 # dispatcher resolved an owner/skill
    EXECUTING = "executing"           # T4 agent subprocess spawned
    VERIFIED = "verified"             # effect returned; completion provenance pending
    DONE = "done"                     # terminal success
    FAILED = "failed"                 # transient failure; watchdog may retry
    BLOCKED = "blocked"               # needs operator (retries exhausted / blocker)
    AWAITING_APPROVAL = "awaiting_approval"  # held at a gate checkpoint
    AWAITING_INPUT = "awaiting_input"  # parked: under-specified, needs operator context (readiness gate)
    IN_PROGRESS = "in_progress"       # parked: work already in someone's hands; no automatic dispatch
    DECLINED = "declined"             # operator rejected
    SUPERSEDED = "superseded"         # replaced by another task
    BACKLOG = "backlog"               # kept, not dispatched until moved back to pending


# Synonyms agents actually write for the canonical lifecycle spellings.
#
# `normalize()` is the single chokepoint every comparison in this module already
# passes through, so mapping here makes every consumer correct at once rather
# than each one separately — the same reason `SENTINEL_ASSIGNEES` in
# `execution/daemons/apis/routing.py` gives absence one spelling and normalizes
# to it, instead of each caller remembering that "unassigned" names nobody.
#
# The defect this closes (ateles#1039): `TaskStatus` declares DONE = "done",
# agents write "completed", and "completed" was in neither TERMINAL nor ACTIVE
# and was not a key in `_TRANSITIONS` — so `can_transition` took its permissive
# unknown-origin branch and treated finished tasks as freely movable. A synonym
# nobody mapped is indistinguishable from a status nobody has heard of, and the
# unknown branch is the permissive one.
#
# Terminal synonyms preserve the no-reopen safety property. `todo` is the
# observed not-started spelling of pending; normalizing it here keeps direct
# dispatch and the reconciliation sweep on the same status decision.
_STATUS_SYNONYMS: dict[str, str] = {
    "todo": TaskStatus.PENDING.value,
    "completed": TaskStatus.DONE.value,
    "complete": TaskStatus.DONE.value,
    "finished": TaskStatus.DONE.value,
    "cancelled": TaskStatus.DECLINED.value,
    "canceled": TaskStatus.DECLINED.value,
    "rejected": TaskStatus.DECLINED.value,
    "replaced": TaskStatus.SUPERSEDED.value,
}

# Terminal states the dispatcher/watchdog never transition OUT of automatically.
# (BLOCKED is intentionally NOT terminal — operator remediation reopens it.)
#
# Every member is a CANONICAL value, so a raw snapshot string must never be
# tested against this set directly — a synonym would slip past. Use
# `is_terminal()`, which normalizes first; that is the mistake it exists to make
# unavailable.
TERMINAL: frozenset[str] = frozenset(
    {TaskStatus.DONE.value, TaskStatus.DECLINED.value, TaskStatus.SUPERSEDED.value}
)

# States that mean "work may still be dispatched from here".
ACTIVE: frozenset[str] = frozenset(
    {
        TaskStatus.PENDING.value,
        TaskStatus.ROUTED.value,
        TaskStatus.EXECUTING.value,
        TaskStatus.VERIFIED.value,
        TaskStatus.FAILED.value,
        TaskStatus.BLOCKED.value,
        TaskStatus.AWAITING_APPROVAL.value,
        TaskStatus.AWAITING_INPUT.value,
    }
)

# Allowed transitions. Keyed by from-state → set of legal to-states.
_TRANSITIONS: dict[str, frozenset[str]] = {
    TaskStatus.PENDING.value: frozenset(
        {
            TaskStatus.ROUTED.value,
            TaskStatus.AWAITING_APPROVAL.value,
            TaskStatus.AWAITING_INPUT.value,
            TaskStatus.BLOCKED.value,
            TaskStatus.DECLINED.value,
            TaskStatus.SUPERSEDED.value,
        }
    ),
    TaskStatus.ROUTED.value: frozenset(
        {
            TaskStatus.EXECUTING.value,
            TaskStatus.AWAITING_APPROVAL.value,
            TaskStatus.AWAITING_INPUT.value,
            TaskStatus.BLOCKED.value,
            TaskStatus.DECLINED.value,
        }
    ),
    TaskStatus.EXECUTING.value: frozenset(
        {
            TaskStatus.VERIFIED.value,
            TaskStatus.DONE.value,
            TaskStatus.FAILED.value,
            TaskStatus.BLOCKED.value,
        }
    ),
    TaskStatus.VERIFIED.value: frozenset(
        {TaskStatus.DONE.value, TaskStatus.BLOCKED.value}
    ),
    TaskStatus.FAILED.value: frozenset(
        {TaskStatus.ROUTED.value, TaskStatus.BLOCKED.value, TaskStatus.DECLINED.value}
    ),
    TaskStatus.AWAITING_APPROVAL.value: frozenset(
        {TaskStatus.ROUTED.value, TaskStatus.DECLINED.value, TaskStatus.BLOCKED.value}
    ),
    # Operator supplies the missing context → re-route; or decline/block.
    TaskStatus.AWAITING_INPUT.value: frozenset(
        {TaskStatus.ROUTED.value, TaskStatus.DECLINED.value, TaskStatus.BLOCKED.value}
    ),
    # Kept for later: leaves only by an explicit move back to pending, or by
    # being closed. Nothing automatic routes it (see `is_backlog`).
    TaskStatus.BACKLOG.value: frozenset(
        {TaskStatus.PENDING.value, TaskStatus.DECLINED.value, TaskStatus.SUPERSEDED.value}
    ),
    # Work in another principal's hands is never an automatic retry origin.
    TaskStatus.IN_PROGRESS.value: frozenset(),
    # Operator remediation reopens a blocked task for re-dispatch.
    TaskStatus.BLOCKED.value: frozenset(
        {TaskStatus.ROUTED.value, TaskStatus.DECLINED.value, TaskStatus.SUPERSEDED.value}
    ),
}


def normalize(status: str | None) -> str:
    """Canonicalize a status string: strip, lowercase, and resolve synonyms.

    Synonym resolution lives here rather than at each call site because every
    comparison in this module already funnels through this function — so one
    mapping makes `TERMINAL`, `ACTIVE`, `can_transition` and every consumer
    correct together. A value with no synonym passes through unchanged, so an
    unrecognized status is still recorded rather than rewritten.
    """
    raw = (status or "").strip().lower()
    return _STATUS_SYNONYMS.get(raw, raw)


def is_terminal(status: str | None) -> bool:
    """True when `status` names a finished task, under any spelling.

    The binding form of `TERMINAL`. Callers must use this rather than
    `status in TERMINAL`: the set holds canonical values only, so testing a raw
    snapshot string against it lets every synonym through — which is exactly how
    finished tasks kept being re-dispatched (ateles#1038, ateles#1039).

    Absence is NOT terminal: an unset status is a new task, not a finished one.
    """
    return normalize(status) in TERMINAL


def is_backlog(status: str | None) -> bool:
    """True when `status` says the task is kept but must not be dispatched.

    `backlog` is neither terminal (the work is not done) nor ACTIVE (nothing may
    be dispatched from it): planning parks a stale task here, and every automatic
    path — dispatch, sweeps, watchdog, reconciler, alerting — leaves it alone
    until someone moves it back to `pending`. Normalized like every other
    status, so `" Backlog "` counts. The spelling is the one the live record
    already carries (docs/foundation/status.md, task row).
    """
    return normalize(status) == TaskStatus.BACKLOG.value


def can_transition(from_status: str | None, to_status: str | None) -> bool:
    """True if from→to is a legal lifecycle transition.

    Unknown from-states are permissive (return True) so this never blocks a
    write on legacy/ad-hoc status values it doesn't recognize — the goal is to
    *record* progress, not to police it. Re-entering the same state is allowed
    (idempotent SSE replays / re-dispatch).

    That permissive branch is deliberately NARROW, not closed: `normalize()`
    resolves terminal synonyms first, so a finished task spelled `completed` is
    now recognized as terminal instead of falling through as "unknown". Before
    ateles#1039 it did fall through, which is how `completed -> awaiting_approval`
    read as legal and the gate wrote its reason string over finished work.
    """
    f = normalize(from_status)
    t = normalize(to_status)
    if not t:
        return False
    if f == t:
        return True  # idempotent re-entry / SSE replay
    if f in TERMINAL:
        return False  # terminal states never move (DONE/DECLINED/SUPERSEDED)
    if f not in _TRANSITIONS:
        return True  # unknown (legacy/ad-hoc) origin → don't block
    return t in _TRANSITIONS[f]


# ── Retry policy (consumed by the stall watchdog, plan task ent_3cdd75…) ──────

# Max dispatch attempts before a FAILED task is escalated to BLOCKED.
MAX_ATTEMPTS = max(1, int(os.environ.get("APIS_MAX_TASK_ATTEMPTS", "3")))
# Exponential backoff base + cap (seconds).
_BACKOFF_BASE = max(1, int(os.environ.get("APIS_RETRY_BACKOFF_BASE_SECONDS", "30")))
_BACKOFF_CAP = max(_BACKOFF_BASE, int(os.environ.get("APIS_RETRY_BACKOFF_CAP_SECONDS", "900")))


def backoff_seconds(attempt: int) -> int:
    """Backoff before the Nth retry (attempt is 1-based). 30s, 60s, 120s, … capped."""
    n = max(1, attempt)
    return min(_BACKOFF_CAP, _BACKOFF_BASE * (2 ** (n - 1)))


def attempts_exhausted(attempt: int) -> bool:
    return attempt >= MAX_ATTEMPTS


# ── Status write I/O (fail-open, mirrors gating.mark_task_declined) ───────────


def _correct(entity_id: str, field: str, value, idempotency_key: str) -> bool:
    if not NEOTOMA_BEARER_TOKEN:
        log.warning("[lifecycle] no bearer token — cannot write %s=%r", field, value)
        return False
    body = {
        "entity_id": entity_id,
        "entity_type": "task",
        "field": field,
        "value": value,
        "idempotency_key": idempotency_key,
    }
    try:
        resp = httpx.post(
            f"{NEOTOMA_BASE_URL}/correct",
            headers={"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"},
            json=body,
            timeout=15,
        )
        resp.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001 — fail open, never crash dispatch
        log.warning("[lifecycle] failed to write task %s %s: %s", entity_id, field, exc)
        return False


def set_task_field(
    task_entity_id: str,
    field: str,
    value,
    *,
    handler: str,
    key_suffix: str = "",
) -> bool:
    """Write one task field to Neotoma; True only if the write succeeded.

    For companions of a lifecycle write that `set_task_status` has no parameter
    for. Same best-effort contract as `set_task_status`: never raises, and a False
    return is the caller's to act on.
    """
    suffix = f"-{key_suffix}" if key_suffix else ""
    return _correct(
        task_entity_id, field, value,
        idempotency_key=f"taskfield-{handler}-{task_entity_id}-{field}{suffix}",
    )


@dataclass(frozen=True)
class FieldWrite:
    """Result of a CONDITIONAL field write.

    ``ok``        the correction was committed.
    ``conflict``  Neotoma refused it because the entity changed since the caller's
                  read (409 ERR_FIELD_VERSION_CONFLICT): NOTHING was written, and
                  the caller must re-read and decide again, never overwrite.
    ``version``   the entity's fresh version token after a committed write, to
                  condition the next write of a sequence on. It may be None for a
                  committed write; a caller must then STOP the sequence and
                  re-read from the beginning, never fetch a replacement token and
                  continue (that token belongs to a state it did not validate).
    """

    ok: bool
    conflict: bool = False
    version: str | None = None

    def __bool__(self) -> bool:
        return self.ok


def set_task_field_if_version(
    task_entity_id: str,
    field: str,
    value,
    *,
    expected_version: str | None,
    handler: str,
    key_suffix: str = "",
) -> FieldWrite:
    """Write one task field ONLY IF the task is still at ``expected_version``.

    Uses `POST /correct` with `expected_version` (an entity-level
    optimistic-concurrency token: the `entity_version` a `GET /entities/{id}`
    returns, and that each committed `/correct` returns afresh). A stale token is
    refused with 409 `ERR_FIELD_VERSION_CONFLICT` and writes nothing; `overwrite`
    is never sent. Without a token nothing is written at all: an unconditional
    write is not a degraded form of this one, it is the thing this exists to avoid.
    Best-effort and fail-open like the other writers: never raises.
    """
    if not expected_version:
        log.warning("[lifecycle] no version token — not writing %s on %s", field, task_entity_id)
        return FieldWrite(False)
    if not NEOTOMA_BEARER_TOKEN:
        log.warning("[lifecycle] no bearer token — cannot write %s=%r", field, value)
        return FieldWrite(False)
    suffix = f"-{key_suffix}" if key_suffix else ""
    body = {
        "entity_id": task_entity_id,
        "entity_type": "task",
        "field": field,
        "value": value,
        "idempotency_key": f"taskfield-{handler}-{task_entity_id}-{field}{suffix}",
        "expected_version": expected_version,
    }
    try:
        resp = httpx.post(
            f"{NEOTOMA_BASE_URL}/correct",
            headers={"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"},
            json=body,
            timeout=15,
        )
        if resp.status_code == 409:
            try:
                code = (resp.json() or {}).get("error_code")
            except ValueError:
                code = None
            if code == "ERR_FIELD_VERSION_CONFLICT":
                return FieldWrite(False, conflict=True)
        resp.raise_for_status()
        try:
            version = (resp.json() or {}).get("entity_version")
        except ValueError:
            version = None
        return FieldWrite(True, version=version if isinstance(version, str) else None)
    except Exception as exc:  # noqa: BLE001 — fail open, never crash dispatch
        log.warning("[lifecycle] failed to write task %s %s: %s", task_entity_id, field, exc)
        return FieldWrite(False)


def set_task_status(
    task_entity_id: str,
    status: "TaskStatus | str",
    *,
    handler: str,
    from_status: str | None = None,
    reason: str | None = None,
    result: str | None = None,
    remediation_id: str | None = None,
    key_suffix: str = "",
) -> bool:
    """Write a task's lifecycle status (plus optional companions) to Neotoma.

    Best-effort and fail-open: returns True only if the status write AND every
    companion write that was supplied succeeded. A True is an HTTP-level success,
    not proof the value persisted: a caller that must rely on it reads it back.
    Logs (but does not refuse) a transition the graph considers illegal, so an
    unexpected status value is still recorded rather than dropped.

    Companion fields are written when supplied:
      reason          → blocked_reason   (why it stalled/blocked)
      result          → result           (outcome summary on success)
      remediation_id  → remediation_id   (link to the operator's fix)

    `key_suffix` disambiguates the idempotency key so re-entering a state across
    distinct dispatch triggers (created / approved / retry) is not deduped into a
    no-op. Same logical transition + same suffix is idempotent on SSE replay.
    """
    value = status.value if isinstance(status, TaskStatus) else normalize(status)

    if from_status is not None and not can_transition(from_status, value):
        log.info(
            "[lifecycle] unusual transition %s→%s for task %s (writing anyway)",
            normalize(from_status), value, task_entity_id,
        )

    suffix = f"-{key_suffix}" if key_suffix else ""
    ok = _correct(
        task_entity_id, "status", value,
        idempotency_key=f"taskstatus-{handler}-{task_entity_id}-{value}{suffix}",
    )
    # A companion write that fails is a failed write: this returns True only if
    # EVERY write that was asked for succeeded, so a caller is never told the
    # lifecycle record is complete when its reason, result or link is missing.
    if reason is not None:
        ok = _correct(
            task_entity_id, "blocked_reason", reason,
            idempotency_key=f"taskreason-{handler}-{task_entity_id}-{value}{suffix}",
        ) and ok
    elif value == TaskStatus.DONE.value:
        _clear_blocked_reason(task_entity_id, handler=handler, suffix=suffix)
    if result is not None:
        ok = _correct(
            task_entity_id, "result", result,
            idempotency_key=f"taskresult-{handler}-{task_entity_id}-{value}{suffix}",
        ) and ok
    if remediation_id is not None:
        ok = _correct(
            task_entity_id, "remediation_id", remediation_id,
            idempotency_key=f"taskremediation-{handler}-{task_entity_id}{suffix}",
        ) and ok
    return ok


def _clear_blocked_reason(task_entity_id: str, *, handler: str, suffix: str) -> None:
    """Best effort: a done task must not keep a reason from an earlier block.

    A failure is logged and never changes the caller's outcome, since the
    status and result it reports on landed either way.
    """
    if not _correct(
        task_entity_id, "blocked_reason", "",
        idempotency_key=f"taskreason-{handler}-{task_entity_id}-done{suffix}",
    ):
        log.warning(
            "[lifecycle] could not clear blocked_reason on done task %s", task_entity_id,
        )


@dataclass(frozen=True)
class CompletionOutcome:
    """What ``complete_task_with_result`` actually proved.

    Truthy only when the terminal state was READ BACK as claimed. ``stage``
    names the first step that did not hold, so the caller's reason tells the
    operator whether the result never landed, landed as something else, or the
    terminal status did not stick.
    """

    ok: bool
    stage: str  # done | result_write | result_readback | status_write | status_readback
    detail: str = ""

    def __bool__(self) -> bool:
        return self.ok


def _clip(value, limit: int = 120) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + "..."


def _read_snapshot(fetch_snapshot, task_entity_id: str) -> dict | None:
    """Fetch through the injected reader; a raise is a failed read, not a crash."""
    try:
        snap = fetch_snapshot(task_entity_id)
    except Exception as exc:  # noqa: BLE001 — fail closed on the read, never raise
        log.warning(
            "[lifecycle] read-back fetch failed for task %s: %s", task_entity_id, exc
        )
        return None
    return snap if isinstance(snap, dict) else None


def complete_task_with_result(
    task_entity_id: str,
    *,
    handler: str,
    result: str,
    fetch_snapshot,
    from_status: str | None = None,
    key_suffix: str = "",
    artifact_identity: str = "",
) -> CompletionOutcome:
    """Persist ``result`` BEFORE status=DONE, and prove both by reading them back.

    Two invariants (ateles#1155):

    1. Order. ``result`` lands before ``status``; a crash between the writes must
       not leave a terminal task with no artifact reference.
    2. Read-back. ``_correct`` reports HTTP success, and HTTP success is not
       evidence the field holds the value written (an idempotency-key replay, a
       dropped undeclared field, or a stale earlier write all return 2xx). So:
       after the ``result`` write the snapshot's ``result`` must equal ``result``
       exactly BEFORE ``status=DONE`` is written, and after the status write the
       snapshot must read ``done`` (still carrying that ``result``) before the
       caller may claim the task finished.

    ``fetch_snapshot`` is a required reader (``task_entity_id -> dict | None``)
    rather than a default, so a caller cannot opt out of the read-back by
    omission. Idempotency keys include handler, task, trigger suffix, and the
    canonical artifact identity so replay of one attempt is stable while a
    genuine retry (new key_suffix) is a new mutation.
    """
    value = TaskStatus.DONE.value
    if from_status is not None and not can_transition(from_status, value):
        log.info(
            "[lifecycle] unusual transition %s→%s for task %s (writing anyway)",
            normalize(from_status), value, task_entity_id,
        )
    suffix = f"-{key_suffix}" if key_suffix else ""
    art = f"-{artifact_identity}" if artifact_identity else ""

    if not _correct(
        task_entity_id,
        "result",
        result,
        idempotency_key=f"taskresult-{handler}-{task_entity_id}-{value}{suffix}{art}",
    ):
        log.warning(
            "[lifecycle] refusing DONE for task %s — result write failed "
            "(artifact must land before terminal status)",
            task_entity_id,
        )
        return CompletionOutcome(False, "result_write", "result write was not accepted")

    snap = _read_snapshot(fetch_snapshot, task_entity_id)
    if snap is None or snap.get("result") != result:
        observed = "unreadable" if snap is None else _clip(snap.get("result"))
        log.warning(
            "[lifecycle] refusing DONE for task %s — result did not read back "
            "as written (observed %s)", task_entity_id, observed,
        )
        return CompletionOutcome(
            False, "result_readback",
            f"result did not read back as written (observed {observed})",
        )

    _clear_blocked_reason(task_entity_id, handler=handler, suffix=f"{suffix}{art}")

    if not _correct(
        task_entity_id,
        "status",
        value,
        idempotency_key=f"taskstatus-{handler}-{task_entity_id}-{value}{suffix}{art}",
    ):
        return CompletionOutcome(False, "status_write", "status write was not accepted")

    snap = _read_snapshot(fetch_snapshot, task_entity_id)
    observed_status = None if snap is None else normalize(snap.get("status"))
    if snap is None or observed_status != value or snap.get("result") != result:
        observed = (
            "unreadable" if snap is None
            else f"status={observed_status!r} result={_clip(snap.get('result'))}"
        )
        log.warning(
            "[lifecycle] task %s terminal state did not read back as done "
            "with the artifact (observed %s)", task_entity_id, observed,
        )
        return CompletionOutcome(
            False, "status_readback",
            f"terminal status did not read back as done with the artifact "
            f"(observed {observed})",
        )
    return CompletionOutcome(True, "done")


# ── Self-test (pure logic; run once the model/classifier outage clears) ───────


def _selftest() -> int:
    checks: dict[str, bool] = {}

    # Vocabulary / sets
    checks["done_terminal"] = TaskStatus.DONE.value in TERMINAL
    checks["blocked_not_terminal"] = TaskStatus.BLOCKED.value not in TERMINAL
    checks["executing_active"] = TaskStatus.EXECUTING.value in ACTIVE

    # Happy path
    checks["pending_to_routed"] = can_transition("pending", "routed")
    checks["routed_to_executing"] = can_transition("routed", "executing")
    checks["executing_to_done"] = can_transition("executing", "done")
    checks["verified_to_done"] = can_transition("verified", "done")
    checks["verified_not_retryable"] = not can_transition("verified", "failed")

    # Failure / recovery
    checks["executing_to_failed"] = can_transition("executing", "failed")
    checks["failed_to_routed_retry"] = can_transition("failed", "routed")
    checks["failed_to_blocked"] = can_transition("failed", "blocked")
    checks["blocked_reopen"] = can_transition("blocked", "routed")

    # Gate
    checks["pending_to_awaiting"] = can_transition("pending", "awaiting_approval")
    checks["awaiting_to_declined"] = can_transition("awaiting_approval", "declined")

    # Readiness gate (awaiting_input)
    checks["routed_to_awaiting_input"] = can_transition("routed", "awaiting_input")
    checks["awaiting_input_to_routed"] = can_transition("awaiting_input", "routed")
    checks["awaiting_input_active"] = TaskStatus.AWAITING_INPUT.value in ACTIVE

    # Illegal / guards
    checks["done_is_terminal_move"] = not can_transition("done", "executing")
    checks["no_skip_pending_to_done"] = not can_transition("pending", "done")
    checks["same_state_ok"] = can_transition("executing", "executing")
    checks["unknown_origin_permissive"] = can_transition("weird_legacy", "done")
    checks["case_insensitive"] = can_transition("PENDING", "Routed")

    # Retry policy
    checks["backoff_monotonic"] = backoff_seconds(1) < backoff_seconds(2) < backoff_seconds(3)
    checks["backoff_capped"] = backoff_seconds(99) <= _BACKOFF_CAP
    checks["exhaust"] = attempts_exhausted(MAX_ATTEMPTS) and not attempts_exhausted(1)

    ok = all(checks.values())
    for k, v in checks.items():
        print(f"[{'PASS' if v else 'FAIL'}] {k}")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys

    sys.exit(_selftest())
