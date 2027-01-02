"""
lib/workflow_engine/record.py — the record seam the engine reads through.

The engine never talks HTTP directly. It calls a `RecordReader` for reads
and a `CheckpointWriter` for the one write this slice performs. So the same
declaration-reading and hydration logic runs against:

  * `FakeRecordClient` — an in-memory double, used by every test in this
    package. No dev Neotoma instance is configured anywhere in this repo
    (only `NEOTOMA_ENV=production` exists), and the conformance suite's own
    disposable instance (#921) is itself unbuilt, so this is the only
    reachable target for a first slice that must not write prod.
  * a real client added later (#921's disposable instance, or a genuine dev
    instance if one is ever provisioned) that implements the same protocols
    against Neotoma's HTTP API.

`Unknown` is a real return value, never a stand-in for empty. Conflating the
two is exactly GW-11's row ("`unknown` distinct from empty at every read")
and GW-42's row (an unreadable workflow must not be read as an empty step
tuple). Python's `None` is not used for this because `None` is what a
present-but-empty read would also produce in careless code — a distinct
sentinel type makes the two cases impossible to confuse by accident.

Read/write split (pm + qa review on PR #1310, 2026-09-26): `RecordClient`
used to bundle reads and the checkpoint write in one protocol, which meant
"this PR only has a fake implementation" was the entire production-write
boundary — nothing in the type system stopped a caller from handing
`open_steps()` a client wired to a real, production base URL. That is now
structural: `RecordReader` carries no write method at all, and the only
write path (`CheckpointWriter.raise_checkpoint`) must be reached through
`NonProductionCheckpointWriter`, which refuses — by raising, before any
write is attempted — unless the wrapped writer declares a non-production
`instance_label`. `open_steps()` (engine.py) type-hints its `checkpoints`
parameter as `NonProductionCheckpointWriter`, not as any writer, so passing
a bare writer is a type error as well as a runtime refusal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from threading import RLock
from typing import Protocol


class Unknown:
    """
    Sentinel: the read could not be performed (unreachable record, failing
    proxy, etc.) — as opposed to a read that succeeded and found nothing.

    A single shared instance (`UNKNOWN`) is exported below; identity
    comparison (`is UNKNOWN`) is how callers test for it, the same pattern
    Python's own `None` uses.
    """

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return "UNKNOWN"


UNKNOWN = Unknown()


class Empty:
    """Sentinel: the read succeeded and found zero rows."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return "EMPTY"


EMPTY = Empty()


@dataclass(frozen=True)
class WorkflowDeclaration:
    """
    The declared shape of a workflow: its steps, in order, each naming the
    types it reads to enter. This is deliberately narrower than Anthus's
    `WorkflowDefinition` (orchestrator.py) — that dataclass carries the
    old gate/phase/fast_path model this engine does not use. A later slice
    that needs gate-parity fields extends this rather than importing the
    Anthus one, per the spec's "extends, not replaces" framing applied at
    the type level too: the *reader* moves into this package, not the old
    shape.
    """

    entity_id: str
    declaration_scope: str
    workflow_type: str
    steps: tuple["StepDeclaration", ...]
    version: str | None = None

    def step_by_name(self, name: str) -> "StepDeclaration | None":
        for step in self.steps:
            if step.name == name:
                return step
        return None


@dataclass(frozen=True)
class StepDeclaration:
    name: str
    owner_role: str
    reads_to_enter: tuple[str, ...] = ()
    successors: tuple[str, ...] = ()
    none_permitted: bool = False


@dataclass(frozen=True)
class CheckpointRaised:
    """
    What the engine recorded when it raised a checkpoint on a task.

    `idempotency_key` names the logical halt this checkpoint represents —
    e.g. "unreadable_workflow:<task_id>:<declaration_scope>:<workflow_type>".
    A second `raise_checkpoint` call with the same key must return the
    already-open checkpoint rather than create a second one (pm/qa
    finding 1 on PR #1310: repeated polling of a still-unreadable workflow
    must not multiply checkpoints).
    """

    task_id: str
    reason: str
    idempotency_key: str
    needed_input: str | None = None


@dataclass(frozen=True)
class LeaseEdge:
    """The principal-to-task LEASE relationship, separate from task fields."""

    task_id: str
    runner_id: str
    claimed_at: datetime
    expires_at: datetime
    returned_at: datetime | None = None


def valid_lease_edge(edge: object, task_id: str, now: datetime) -> bool:
    """A lease edge may authorize only after its complete lifecycle is readable."""
    if not isinstance(edge, LeaseEdge) or not isinstance(task_id, str) or not task_id:
        return False
    if not isinstance(edge.task_id, str) or not edge.task_id or edge.task_id != task_id:
        return False
    if not isinstance(edge.runner_id, str) or not edge.runner_id:
        return False
    if (
        not isinstance(now, datetime)
        or not isinstance(edge.claimed_at, datetime)
        or not isinstance(edge.expires_at, datetime)
    ):
        return False
    if edge.returned_at is not None and not isinstance(edge.returned_at, datetime):
        return False
    try:
        return (
            edge.claimed_at <= edge.expires_at
            and edge.claimed_at <= now
            and (
                edge.returned_at is None
                or (
                    edge.claimed_at <= edge.returned_at <= edge.expires_at
                    and edge.returned_at <= now
                )
            )
        )
    except (TypeError, ValueError):
        return False


class LeaseWriteStatus(str, Enum):
    COMMITTED = "committed"
    CONFLICT = "conflict"
    FAILED_READBACK = "failed_readback"

    def __bool__(self) -> bool:
        return self is LeaseWriteStatus.COMMITTED


def lease_task_row(tasks: object, task_id: str) -> tuple[dict | None, bool]:
    """Validate the entire scoped authorization read before selecting one task."""
    if not isinstance(tasks, list):
        return None, False
    match = None
    for row in tasks:
        if not isinstance(row, dict):
            return None, False
        entity_id = row.get("entity_id")
        assigned_to = row.get("assigned_to")
        if not isinstance(entity_id, str) or not entity_id or (
            assigned_to is not None and (not isinstance(assigned_to, str) or not assigned_to)
        ):
            return None, False
        if entity_id == task_id:
            if match is not None:
                return None, False
            match = row
    return match, True


class RecordReader(Protocol):
    """
    The read-only half of the seam. Carries no write method — structurally,
    not by convention, so nothing that only holds a `RecordReader` can
    write anything, checkpoints included. Every method returns `UNKNOWN` on
    an unreadable target rather than raising or returning an empty
    collection — the caller (the engine) is the only place that decides
    what an unreadable read means.
    """

    def get_workflow_declaration(
        self, declaration_scope: str, workflow_type: str
    ) -> WorkflowDeclaration | Unknown:
        ...

    def read_rows(self, entity_type: str, *, scope: str) -> list[dict] | Empty | Unknown:
        ...


class CheckpointWriter(Protocol):
    """
    The one write this slice performs. Never handed to `open_steps()`
    directly — always wrapped in `NonProductionCheckpointWriter` below,
    which is the actual parameter type `open_steps()` declares. A raw
    `CheckpointWriter` is for a test double or a future real adapter to
    implement; it is not itself a safe thing to give the engine.
    """

    def raise_checkpoint(
        self,
        task_id: str,
        reason: str,
        *,
        idempotency_key: str,
        needed_input: str | None = None,
    ) -> CheckpointRaised:
        ...

    def open_checkpoints_for_task(self, task_id: str) -> list[CheckpointRaised]:
        ...


class ProductionWriteRefused(RuntimeError):
    """
    Raised by `NonProductionCheckpointWriter` when the wrapped writer's
    `instance_label` is not on the allowed (non-production) list, or is
    missing. This is the structural half of pm/qa finding 2: "cannot write
    to prod" must hold even if a real `CheckpointWriter` implementation is
    later added and someone constructs it against a production URL — the
    guard raises before the underlying `raise_checkpoint` is ever called,
    it does not rely on the fake being the only implementation that exists.
    """


# Labels a writer may declare that this guard accepts. Deliberately an
# allow-list, not a deny-list keyed on "not literally containing the word
# production" — the fail-closed posture the corpus's verification-
# discipline section requires for any field carrying safety meaning
# (CLAUDE.md "Fail closed on the field that carries the safety meaning").
# An unrecognized or absent label refuses, it does not default-permit.
_ALLOWED_INSTANCE_LABELS = frozenset({"test-double", "disposable"})


@dataclass(frozen=True)
class NonProductionCheckpointWriter:
    """
    Wraps a `CheckpointWriter` and refuses every write unless the wrapped
    writer's `instance_label` is on `_ALLOWED_INSTANCE_LABELS`. This is the
    only way `open_steps()` is willing to accept a checkpoint writer
    (engine.py type-hints its parameter as this class, not as
    `CheckpointWriter`), so a caller cannot route around the check by
    skipping the wrapper — there is no other constructor path into
    `open_steps()`'s write side.

    Two mutation paths, two closures (pm/qa follow-up, PR #1310, round 3,
    2026-09-26):

    1. **The wrapper's own fields.** `frozen=True` (matching every other
       dataclass in this file) makes `writer.instance_label = "production"`
       or `writer.writer = other_writer` raise `dataclasses.FrozenInstanceError`
       after construction — the class used to be a plain mutable
       `@dataclass`, so a caller holding a legitimately-constructed,
       already-approved wrapper could silently redirect it to a
       production-labelled record by reassigning either field, with the
       `__post_init__` check never running again.
    2. **The wrapped writer's own state.** Freezing THIS class's fields
       does not freeze the *inner* `CheckpointWriter` object — nothing
       stops `writer.writer.instance_label = "production"` (mutating the
       wrapped object in place, never touching this wrapper's own frozen
       attributes) from being true at write time even though it was
       `"test-double"` at construction time. So `instance_label` is no
       longer cached at construction and trusted forever: every write
       method re-reads `self.writer.instance_label` live and refuses if
       it is not on the allow-list at that moment, not only at
       `__post_init__`. `__post_init__`'s check is kept as a fail-fast
       — a wrapper is never even usably constructed around an
       already-bad label — but it is no longer the ONLY check.
    """

    writer: CheckpointWriter
    instance_label: str

    def __post_init__(self) -> None:
        self._check_label(self.instance_label)

    @staticmethod
    def _check_label(label: str) -> None:
        if label not in _ALLOWED_INSTANCE_LABELS:
            raise ProductionWriteRefused(
                f"refusing to write through a checkpoint writer labelled "
                f"{label!r}: not one of {sorted(_ALLOWED_INSTANCE_LABELS)}. "
                f"This slice must not write to production or any "
                f"unrecognized instance."
            )

    def _current_label(self) -> str:
        """
        The label to judge THIS write by: the wrapped writer's live
        `instance_label`, not `self.instance_label` frozen at construction.
        If the wrapped object no longer exposes `instance_label` at all
        (e.g. some other `CheckpointWriter` implementation that never
        carried one), that is treated the same as an unrecognized label —
        fail-closed, never "no attribute means assume it's still fine."
        """
        return getattr(self.writer, "instance_label", "<no instance_label>")

    def raise_checkpoint(
        self,
        task_id: str,
        reason: str,
        *,
        idempotency_key: str,
        needed_input: str | None = None,
    ) -> CheckpointRaised:
        self._check_label(self._current_label())
        return self.writer.raise_checkpoint(
            task_id, reason, idempotency_key=idempotency_key, needed_input=needed_input
        )

    def open_checkpoints_for_task(self, task_id: str) -> list[CheckpointRaised]:
        self._check_label(self._current_label())
        return self.writer.open_checkpoints_for_task(task_id)

    def compare_and_write_lease(
        self, task_id: str, expected: LeaseEdge | None, edge: LeaseEdge, *, new_claim: bool = False,
        at: datetime | None = None,
    ) -> LeaseWriteStatus:
        self._check_label(self._current_label())
        if not isinstance(self.writer, FakeRecordClient):
            raise ProductionWriteRefused("lease writes require the in-memory record double")
        with self.writer._lease_lock:
            if not self.writer._lease_write_is_eligible(task_id, expected, edge, new_claim, at):
                return LeaseWriteStatus.CONFLICT
            previous_leases = self.writer._leases.copy()
            previous_edges = self.writer.lease_edges.copy()
            previous_count = self.writer.lease_write_count
            try:
                result = self.writer.compare_and_write_lease(task_id, expected, edge, new_claim=new_claim, at=at)
                persisted = self.writer.read_lease(task_id)
            except Exception:
                result = LeaseWriteStatus.FAILED_READBACK
                persisted = UNKNOWN
            if not result or persisted != edge:
                self.writer._leases = previous_leases
                self.writer.lease_edges = previous_edges
                self.writer.lease_write_count = previous_count
                return result if not result else LeaseWriteStatus.FAILED_READBACK
            return LeaseWriteStatus.COMMITTED


def guess_instance_label(base_url: str | None) -> str:
    """
    Classify a base URL as an `instance_label` for the guard above. Used by
    a future real `CheckpointWriter` implementation to self-label rather
    than trusting a caller-supplied string — but the guard itself never
    calls this; it only ever trusts the label the writer declares at
    construction, so this helper is offered for that writer to use on
    itself, not a bypass path.

    Fail-closed: anything not recognisably a disposable/test target reads
    as "production" — including `None`, an empty string, and localhost,
    since a local dev server can still be pointed at a copied-down
    production database. There is deliberately no "unknown -> allowed"
    branch.
    """
    if not base_url:
        return "production"
    lowered = base_url.lower()
    if "disposable" in lowered or "conformance" in lowered:
        return "disposable"
    return "production"


@dataclass
class FakeRecordClient:
    """
    In-memory double implementing `RecordReader` and `CheckpointWriter`.
    Used by every test in this package; never points at a real Neotoma
    instance of any kind. `instance_label` defaults to `"test-double"`, the
    only label an in-memory dict-backed double could honestly claim — a
    test that wants to exercise `NonProductionCheckpointWriter`'s refusal
    constructs a second instance with `instance_label="production"` (see
    `test_engine.py`'s production-boundary tests) rather than this class
    silently accepting any label.

    Failure injection: set `unreadable_workflows` to a set of
    `(declaration_scope, workflow_type)` pairs whose declaration read should
    return `UNKNOWN` (simulating `RP` failing the workflow read per GW-42's
    own fixture, `T-routed(feature)` with `RP` failing reads). Set
    `unreadable_read_types` to a set of entity_type strings whose
    `read_rows` call should return `UNKNOWN` (simulating an unreadable
    `reads_to_enter` dependency).
    """

    instance_label: str = "test-double"
    declarations: dict[tuple[str, str], WorkflowDeclaration] = field(default_factory=dict)
    rows: dict[str, list[dict]] = field(default_factory=dict)
    unreadable_workflows: set[tuple[str, str]] = field(default_factory=set)
    unreadable_read_types: set[str] = field(default_factory=set)
    checkpoints: list[CheckpointRaised] = field(default_factory=list)
    _checkpoints_by_key: dict[str, CheckpointRaised] = field(default_factory=dict)
    write_call_count: int = 0
    _leases: dict[str, LeaseEdge] = field(default_factory=dict)
    lease_edges: list[LeaseEdge] = field(default_factory=list)
    _lease_lock: RLock = field(default_factory=RLock)
    lease_write_count: int = 0

    def read_lease(self, task_id: str) -> LeaseEdge | None:
        with self._lease_lock:
            return self._leases.get(task_id)

    def _lease_write_is_eligible(
        self, task_id: str, expected: LeaseEdge | None, edge: LeaseEdge, new_claim: bool,
        at: datetime | None = None,
    ) -> bool:
        write_at = getattr(edge, "claimed_at", None) if new_claim else at
        if not valid_lease_edge(edge, task_id, write_at) or (
            expected is not None and not valid_lease_edge(expected, task_id, write_at)
        ):
            return False
        try:
            tasks = self.read_rows("task", scope=task_id)
            task, valid = lease_task_row(tasks, task_id)
        except Exception:
            return False
        if not valid or task is None or task.get("assigned_to") not in (None, edge.runner_id):
            return False
        if edge.task_id != task_id or edge.expires_at <= edge.claimed_at or self._leases.get(task_id) is not expected:
            return False
        if new_claim:
            if expected is not None and expected.task_id != task_id:
                return False
            return edge.returned_at is None and (
                expected is None
                or (
                    edge.claimed_at >= expected.claimed_at
                    and (
                        (expected.returned_at is not None and expected.returned_at <= edge.claimed_at)
                        or expected.expires_at <= edge.claimed_at
                    )
                )
            )
        if expected is None or not isinstance(at, datetime):
            return False
        try:
            if at < expected.claimed_at or expected.expires_at <= at:
                return False
        except TypeError:
            return False
        return (
            expected.runner_id == edge.runner_id
            and expected.task_id == task_id
            and expected.returned_at is None
            and edge.claimed_at == expected.claimed_at
            and edge.expires_at >= expected.expires_at
            and (edge.returned_at is None or edge.returned_at >= edge.claimed_at)
        )

    def compare_and_write_lease(
        self, task_id: str, expected: LeaseEdge | None, edge: LeaseEdge, *, new_claim: bool = False,
        at: datetime | None = None,
    ) -> LeaseWriteStatus:
        """Validate and atomically replace an eligible task's lease edge."""
        with self._lease_lock:
            if not self._lease_write_is_eligible(task_id, expected, edge, new_claim, at):
                return LeaseWriteStatus.CONFLICT
            try:
                readable = self.read_lease(task_id)
            except Exception:
                return LeaseWriteStatus.FAILED_READBACK
            if readable is UNKNOWN:
                return LeaseWriteStatus.FAILED_READBACK
            index = None
            if not new_claim:
                try:
                    index = next(i for i, previous in enumerate(self.lease_edges) if previous is expected)
                except StopIteration:
                    return LeaseWriteStatus.CONFLICT
            self._leases[task_id] = edge
            if new_claim:
                self.lease_edges.append(edge)
            else:
                self.lease_edges[index] = edge
            self.lease_write_count += 1
            try:
                persisted = self.read_lease(task_id)
            except Exception:
                persisted = UNKNOWN
            if persisted != edge:
                if expected is None:
                    del self._leases[task_id]
                else:
                    self._leases[task_id] = expected
                if new_claim:
                    self.lease_edges.pop()
                else:
                    self.lease_edges[index] = expected
                self.lease_write_count -= 1
                return LeaseWriteStatus.FAILED_READBACK
            return LeaseWriteStatus.COMMITTED

    def register_declaration(self, decl: WorkflowDeclaration) -> None:
        self.declarations[(decl.declaration_scope, decl.workflow_type)] = decl

    def seed_rows(self, entity_type: str, rows: list[dict]) -> None:
        self.rows[entity_type] = rows

    def get_workflow_declaration(
        self, declaration_scope: str, workflow_type: str
    ) -> WorkflowDeclaration | Unknown:
        key = (declaration_scope, workflow_type)
        if key in self.unreadable_workflows:
            return UNKNOWN
        decl = self.declarations.get(key)
        if decl is None:
            return UNKNOWN
        return decl

    def read_rows(self, entity_type: str, *, scope: str) -> list[dict] | Empty | Unknown:
        if entity_type in self.unreadable_read_types:
            return UNKNOWN
        found = self.rows.get(entity_type, [])
        if not found:
            return EMPTY
        return list(found)

    def raise_checkpoint(
        self,
        task_id: str,
        reason: str,
        *,
        idempotency_key: str,
        needed_input: str | None = None,
    ) -> CheckpointRaised:
        """
        Idempotent on `idempotency_key`: a second call with a key already
        seen returns the existing checkpoint unchanged and performs no new
        write (`write_call_count` does not advance) — this is what makes
        the "exactly one checkpoint" acceptance criterion hold across
        repeated polls, not only within a single `open_steps()` call.
        """
        existing = self._checkpoints_by_key.get(idempotency_key)
        if existing is not None:
            return existing
        cp = CheckpointRaised(
            task_id=task_id,
            reason=reason,
            idempotency_key=idempotency_key,
            needed_input=needed_input,
        )
        self.checkpoints.append(cp)
        self._checkpoints_by_key[idempotency_key] = cp
        self.write_call_count += 1
        return cp

    def open_checkpoints_for_task(self, task_id: str) -> list[CheckpointRaised]:
        return [c for c in self.checkpoints if c.task_id == task_id]
