"""Conformance checks for the record-double lease slice."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from lib.workflow_engine.lease import claim, read_state, renew, return_lease
from lib.workflow_engine.record import (
    UNKNOWN,
    FakeRecordClient,
    NonProductionCheckpointWriter,
    ProductionWriteRefused,
)


NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)
TTL = timedelta(minutes=5)


def record(assigned_to=None):
    client = FakeRecordClient()
    client.seed_rows("task", [{"entity_id": "task-1", "assigned_to": assigned_to}])
    return client


def writer(client):
    return NonProductionCheckpointWriter(client, client.instance_label)


def competing_claims(client):
    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(lambda i: claim(client, writer(client), "task-1", f"runner-{i}", NOW, TTL), range(20)))
    return results


def test_twenty_runners_one_persisted_holder_wm5():
    client = record()
    results = competing_claims(client)
    assert sum(results) == 1
    assert client.lease_write_count == 1
    state = read_state(client, "task-1", NOW)
    assert state.state == "held"
    assert state.edge.runner_id == f"runner-{results.index(True)}"


def test_last_writer_wins_mutant_makes_wm5_red_wm6():
    class LastWriterWins(FakeRecordClient):
        def compare_and_write_lease(self, task_id, expected, edge, *, new_claim=False):
            self.barrier.wait()
            with self._lease_lock:
                self._leases[task_id] = edge
                self.lease_write_count += 1
            return True

    client = LastWriterWins()
    client.barrier = Barrier(20)
    client.seed_rows("task", [{"entity_id": "task-1"}])
    with pytest.raises(AssertionError):
        results = competing_claims(client)
        assert sum(results) == 1
        assert client.lease_write_count == 1


def test_success_report_with_different_persisted_holder_stops_loser():
    class WrongHolder(FakeRecordClient):
        def compare_and_write_lease(self, task_id, expected, edge, *, new_claim=False):
            super().compare_and_write_lease(task_id, expected, replace(edge, runner_id="other"), new_claim=new_claim)
            return True

    client = WrongHolder()
    client.seed_rows("task", [{"entity_id": "task-1"}])
    assert not claim(client, writer(client), "task-1", "mine", NOW, TTL)
    assert read_state(client, "task-1", NOW).edge.runner_id == "other"


def test_expiry_renewal_return_and_no_lapse_write_wm7_wm8_wm9():
    client = record()
    assert read_state(client, "task-1", NOW) is None
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)
    assert renew(client, writer(client), "task-1", "mine", NOW + TTL / 2, TTL)
    edge = read_state(client, "task-1", NOW).edge
    writes = client.lease_write_count
    assert edge.expires_at == NOW + TTL * 1.5
    assert read_state(client, "task-1", edge.expires_at).state == "lapsed"
    assert client.read_lease("task-1") == edge
    assert client.lease_write_count == writes
    assert claim(client, writer(client), "task-1", "next", edge.expires_at, TTL)
    assert client.lease_edges[0] == edge
    assert len(client.lease_edges) == 2
    assert return_lease(client, writer(client), "task-1", "next", edge.expires_at)
    assert read_state(client, "task-1", edge.expires_at).state == "returned"
    assert client.read_lease("task-1").returned_at == edge.expires_at


@pytest.mark.parametrize("invalid_ttl", [timedelta(0), timedelta(microseconds=-1)])
def test_claim_and_renew_reject_nonpositive_ttl_without_writing_lease(invalid_ttl):
    client = record()
    with pytest.raises(ValueError):
        claim(client, writer(client), "task-1", "mine", NOW, invalid_ttl)
    assert client.lease_write_count == 0

    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)
    writes = client.lease_write_count
    with pytest.raises(ValueError):
        renew(client, writer(client), "task-1", "mine", NOW, invalid_ttl)
    assert client.lease_write_count == writes


def test_assignment_does_not_create_lease_and_restricts_claim_wm4_wm15():
    client = record(assigned_to="mine")
    assert read_state(client, "task-1", NOW) is None
    assert not claim(client, writer(client), "task-1", "other", NOW, TTL)
    assert client.lease_write_count == 0
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)


def test_nonholder_cannot_renew_or_return_wm17():
    client = record()
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)
    before = client.read_lease("task-1")
    assert not renew(client, writer(client), "task-1", "other", NOW, TTL)
    assert not return_lease(client, writer(client), "task-1", "other", NOW)
    assert client.read_lease("task-1") == before


def test_task_field_census_and_production_refusal_pr11():
    client = record()
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)
    fields = client.rows["task"][0]
    assert not any(key in {"claimed_by", "claimed_at", "active", "liveness"} or key.startswith("lease_") for key in fields)
    assert client.rows.get("claim_history") is None
    with pytest.raises(ProductionWriteRefused):
        writer(FakeRecordClient(instance_label="production"))
    with pytest.raises(ProductionWriteRefused):
        claim(client, client, "task-1", "mine", NOW, TTL)


def test_failed_write_and_unreadable_read_do_not_authorize_work():
    class FailedWrite(FakeRecordClient):
        def compare_and_write_lease(self, task_id, expected, edge, *, new_claim=False):
            return False

    client = FailedWrite()
    client.seed_rows("task", [{"entity_id": "task-1"}])
    assert not claim(client, writer(client), "task-1", "mine", NOW, TTL)
    assert read_state(client, "task-1", NOW) is None
    client = record()
    client.unreadable_read_types.add("task")
    assert not claim(client, writer(client), "task-1", "mine", NOW, TTL)
    client.read_lease = lambda task_id: UNKNOWN
    with pytest.raises(RuntimeError):
        read_state(client, "task-1", NOW)
