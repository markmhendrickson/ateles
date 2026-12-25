"""Record-double lease primitive. No live LEASE writer exists in this slice."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from lib.workflow_engine.record import (
    UNKNOWN,
    FakeRecordClient,
    LeaseEdge,
    NonProductionCheckpointWriter,
    ProductionWriteRefused,
)


@dataclass(frozen=True)
class LeaseState:
    state: str
    edge: LeaseEdge


def read_state(record: FakeRecordClient, task_id: str, now: datetime) -> LeaseState | None:
    edge = record.read_lease(task_id)
    if edge is None:
        return None
    if edge is UNKNOWN:
        raise RuntimeError("lease read is unknown")
    if edge.returned_at is not None:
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
) -> bool:
    _writer(record, writer)
    if ttl <= timedelta(0):
        raise ValueError("lease ttl must be positive")
    tasks = record.read_rows("task", scope=task_id)
    if tasks is UNKNOWN or not isinstance(tasks, list):
        return False
    task = next((row for row in tasks if row.get("entity_id") == task_id), None)
    if task is None or task.get("assigned_to") not in (None, runner_id):
        return False
    state = read_state(record, task_id, now)
    if state is not None and state.state == "held":
        return state.edge.runner_id == runner_id
    expected = state.edge if state is not None else None
    edge = LeaseEdge(task_id, runner_id, now, now + ttl)
    if not writer.compare_and_write_lease(task_id, expected, edge, new_claim=True):
        return False
    persisted = read_state(record, task_id, now)
    return persisted is not None and persisted.state == "held" and persisted.edge.runner_id == runner_id


def renew(
    record: FakeRecordClient,
    writer: NonProductionCheckpointWriter,
    task_id: str,
    runner_id: str,
    now: datetime,
    ttl: timedelta,
) -> bool:
    _writer(record, writer)
    if ttl <= timedelta(0):
        raise ValueError("lease ttl must be positive")
    state = read_state(record, task_id, now)
    if state is None or state.state != "held" or state.edge.runner_id != runner_id:
        return False
    edge = LeaseEdge(task_id, runner_id, state.edge.claimed_at, max(state.edge.expires_at, now + ttl))
    if not writer.compare_and_write_lease(task_id, state.edge, edge):
        return False
    persisted = read_state(record, task_id, now)
    return persisted is not None and persisted.state == "held" and persisted.edge == edge


def return_lease(
    record: FakeRecordClient,
    writer: NonProductionCheckpointWriter,
    task_id: str,
    runner_id: str,
    now: datetime,
) -> bool:
    _writer(record, writer)
    state = read_state(record, task_id, now)
    if state is None or state.state != "held" or state.edge.runner_id != runner_id:
        return False
    edge = LeaseEdge(task_id, runner_id, state.edge.claimed_at, state.edge.expires_at, now)
    if not writer.compare_and_write_lease(task_id, state.edge, edge):
        return False
    persisted = read_state(record, task_id, now)
    return persisted is not None and persisted.state == "returned" and persisted.edge == edge
