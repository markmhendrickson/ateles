"""Record-double lease primitive. No live LEASE writer exists in this slice."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

from lib.workflow_engine.record import (
    EMPTY,
    UNKNOWN,
    FakeRecordClient,
    LeaseEdge,
    LeaseWriteStatus,
    NonProductionCheckpointWriter,
    ProductionWriteRefused,
    lease_task_row,
    valid_lease_edge,
)


@dataclass(frozen=True)
class LeaseState:
    state: str
    edge: LeaseEdge


class LeaseStatus(str, Enum):
    ACCEPTED = "accepted"
    UNREADABLE_TASK = "unreadable_task"
    ABSENT_TASK = "absent_task"
    INELIGIBLE_TASK = "ineligible_task"
    UNREADABLE_LEASE = "unreadable_lease"
    ABSENT_LEASE = "absent_lease"
    OTHER_HOLDER = "other_holder"
    LAPSED_LEASE = "lapsed_lease"
    RETURNED_LEASE = "returned_lease"
    CONFLICT = "conflict"
    FAILED_READBACK = "failed_readback"


_RECOVERY = {
    LeaseStatus.ACCEPTED: "Continue with the lease.",
    LeaseStatus.UNREADABLE_TASK: "Retry the task read.",
    LeaseStatus.ABSENT_TASK: "Create or locate the task before claiming.",
    LeaseStatus.INELIGIBLE_TASK: "Confirm the task assignment.",
    LeaseStatus.UNREADABLE_LEASE: "Retry the lease read.",
    LeaseStatus.ABSENT_LEASE: "Claim the task before renewing or returning.",
    LeaseStatus.OTHER_HOLDER: "Wait for the current holder to return or lapse.",
    LeaseStatus.LAPSED_LEASE: "Claim the task again.",
    LeaseStatus.RETURNED_LEASE: "Claim the task again.",
    LeaseStatus.CONFLICT: "Retry after reading the current lease.",
    LeaseStatus.FAILED_READBACK: "Reconcile the persisted lease before working.",
}


@dataclass(frozen=True)
class LeaseResult:
    status: LeaseStatus

    @property
    def accepted(self) -> bool:
        return self.status is LeaseStatus.ACCEPTED

    @property
    def recovery_action(self) -> str:
        return _RECOVERY[self.status]

    def __bool__(self) -> bool:
        return self.accepted


def _state_or_status(record: FakeRecordClient, task_id: str, now: datetime) -> LeaseState | None | LeaseStatus:
    try:
        return read_state(record, task_id, now)
    except Exception:
        return LeaseStatus.UNREADABLE_LEASE


def _persisted_result(record: FakeRecordClient, task_id: str, now: datetime, edge: LeaseEdge, state: str) -> LeaseResult:
    persisted = _state_or_status(record, task_id, now)
    if isinstance(persisted, LeaseState) and persisted.state == state and persisted.edge == edge:
        return LeaseResult(LeaseStatus.ACCEPTED)
    return LeaseResult(LeaseStatus.FAILED_READBACK)


def read_state(record: FakeRecordClient, task_id: str, now: datetime) -> LeaseState | None:
    edge = record.read_lease(task_id)
    if edge is None:
        return None
    if edge is UNKNOWN:
        raise RuntimeError("lease read is unknown")
    if not valid_lease_edge(edge, task_id, now):
        raise RuntimeError("lease edge is unreadable")
    if edge.returned_at is not None and edge.returned_at <= now:
        state = "returned"
    elif edge.expires_at <= now:
        state = "lapsed"
    else:
        state = "held"
    return LeaseState(state, edge)


def _writer(record: FakeRecordClient, writer: NonProductionCheckpointWriter) -> None:
    if (
        not isinstance(writer, NonProductionCheckpointWriter)
        or not isinstance(record, FakeRecordClient)
        or writer.writer is not record
    ):
        raise ProductionWriteRefused("lease writes require a guarded in-memory record double")
    writer._check_label(writer._current_label())


def claim(
    record: FakeRecordClient,
    writer: NonProductionCheckpointWriter,
    task_id: str,
    runner_id: str,
    now: datetime,
    ttl: timedelta,
) -> LeaseResult:
    _writer(record, writer)
    if ttl <= timedelta(0):
        raise ValueError("lease ttl must be positive")
    if not isinstance(runner_id, str) or not runner_id:
        return LeaseResult(LeaseStatus.INELIGIBLE_TASK)
    try:
        tasks = record.read_rows("task", scope=task_id)
    except Exception:
        return LeaseResult(LeaseStatus.UNREADABLE_TASK)
    if tasks is UNKNOWN:
        return LeaseResult(LeaseStatus.UNREADABLE_TASK)
    if tasks is EMPTY:
        return LeaseResult(LeaseStatus.ABSENT_TASK)
    task, valid = lease_task_row(tasks, task_id)
    if not valid:
        return LeaseResult(LeaseStatus.UNREADABLE_TASK)
    if task is None:
        return LeaseResult(LeaseStatus.ABSENT_TASK)
    if task.get("assigned_to") not in (None, runner_id):
        return LeaseResult(LeaseStatus.INELIGIBLE_TASK)
    state = _state_or_status(record, task_id, now)
    if state is LeaseStatus.UNREADABLE_LEASE:
        return LeaseResult(LeaseStatus.UNREADABLE_LEASE)
    if state is not None and state.state == "held":
        return LeaseResult(LeaseStatus.ACCEPTED if state.edge.runner_id == runner_id else LeaseStatus.OTHER_HOLDER)
    expected = state.edge if state is not None else None
    edge = LeaseEdge(task_id, runner_id, now, now + ttl)
    written = writer.compare_and_write_lease(task_id, expected, edge, new_claim=True)
    if not written:
        return LeaseResult(LeaseStatus.FAILED_READBACK if written is LeaseWriteStatus.FAILED_READBACK else LeaseStatus.CONFLICT)
    return _persisted_result(record, task_id, now, edge, "held")


def renew(
    record: FakeRecordClient,
    writer: NonProductionCheckpointWriter,
    task_id: str,
    runner_id: str,
    now: datetime,
    ttl: timedelta,
) -> LeaseResult:
    _writer(record, writer)
    if ttl <= timedelta(0):
        raise ValueError("lease ttl must be positive")
    state = _state_or_status(record, task_id, now)
    if state is LeaseStatus.UNREADABLE_LEASE:
        return LeaseResult(LeaseStatus.UNREADABLE_LEASE)
    if state is None:
        return LeaseResult(LeaseStatus.ABSENT_LEASE)
    if state.state != "held":
        return LeaseResult(LeaseStatus.LAPSED_LEASE if state.state == "lapsed" else LeaseStatus.RETURNED_LEASE)
    if state.edge.runner_id != runner_id:
        return LeaseResult(LeaseStatus.OTHER_HOLDER)
    edge = LeaseEdge(task_id, runner_id, state.edge.claimed_at, max(state.edge.expires_at, now + ttl))
    written = writer.compare_and_write_lease(task_id, state.edge, edge, at=now)
    if not written:
        return LeaseResult(LeaseStatus.FAILED_READBACK if written is LeaseWriteStatus.FAILED_READBACK else LeaseStatus.CONFLICT)
    return _persisted_result(record, task_id, now, edge, "held")


def return_lease(
    record: FakeRecordClient,
    writer: NonProductionCheckpointWriter,
    task_id: str,
    runner_id: str,
    now: datetime,
) -> LeaseResult:
    _writer(record, writer)
    state = _state_or_status(record, task_id, now)
    if state is LeaseStatus.UNREADABLE_LEASE:
        return LeaseResult(LeaseStatus.UNREADABLE_LEASE)
    if state is None:
        return LeaseResult(LeaseStatus.ABSENT_LEASE)
    if state.state != "held":
        return LeaseResult(LeaseStatus.LAPSED_LEASE if state.state == "lapsed" else LeaseStatus.RETURNED_LEASE)
    if state.edge.runner_id != runner_id:
        return LeaseResult(LeaseStatus.OTHER_HOLDER)
    edge = LeaseEdge(task_id, runner_id, state.edge.claimed_at, state.edge.expires_at, now)
    written = writer.compare_and_write_lease(task_id, state.edge, edge, at=now)
    if not written:
        return LeaseResult(LeaseStatus.FAILED_READBACK if written is LeaseWriteStatus.FAILED_READBACK else LeaseStatus.CONFLICT)
    return _persisted_result(record, task_id, now, edge, "returned")
