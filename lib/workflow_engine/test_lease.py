"""Conformance checks for the record-double lease slice."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from lib.workflow_engine.lease import LeaseStatus, claim, read_state, renew, return_lease
from lib.workflow_engine.record import (
    UNKNOWN,
    FakeRecordClient,
    LeaseEdge,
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
        results = list(pool.map(lambda i: bool(claim(client, writer(client), "task-1", f"runner-{i}", NOW, TTL)), range(20)))
    return results


def test_twenty_runners_one_persisted_holder_wm5():
    client = record()
    results = competing_claims(client)
    assert sum(results) == 1
    assert client.lease_write_count == 1
    state = read_state(client, "task-1", NOW)
    assert state.state == "held"
    assert state.edge.runner_id == f"runner-{results.index(True)}"


def test_reclaim_by_current_holder_is_idempotent():
    client = record()
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL).status is LeaseStatus.ACCEPTED
    before = read_state(client, "task-1", NOW).edge
    writes = client.lease_write_count

    assert claim(client, writer(client), "task-1", "mine", NOW + TTL / 2, TTL).status is LeaseStatus.ACCEPTED
    assert read_state(client, "task-1", NOW + TTL / 2).edge is before
    assert client.lease_write_count == writes


def test_future_return_makes_lease_unreadable_until_return_time():
    client = record()
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)
    assert return_lease(client, writer(client), "task-1", "mine", NOW + timedelta(minutes=2))

    with pytest.raises(RuntimeError):
        read_state(client, "task-1", NOW + timedelta(minutes=1))
    assert claim(client, writer(client), "task-1", "other", NOW + timedelta(minutes=1), TTL).status is LeaseStatus.UNREADABLE_LEASE
    assert client.lease_write_count == 2


@pytest.mark.parametrize("changes,at", [
    ({"task_id": ""}, NOW),
    ({"task_id": 1}, NOW),
    ({"task_id": "task-2"}, NOW),
    ({"runner_id": ""}, NOW),
    ({"runner_id": 1}, NOW),
    ({"claimed_at": None}, NOW),
    ({"claimed_at": "bad"}, NOW),
    ({"expires_at": None}, NOW),
    ({"expires_at": "bad"}, NOW),
    ({"expires_at": NOW - TTL}, NOW),
    ({"returned_at": "bad"}, NOW),
    ({"returned_at": NOW - timedelta(seconds=1)}, NOW),
    ({"returned_at": NOW + TTL + timedelta(seconds=1)}, NOW),
    ({"returned_at": NOW + timedelta(seconds=1)}, NOW),
    ({}, NOW - timedelta(seconds=1)),
])
def test_malformed_lease_edge_refuses_claim_without_write(changes, at):
    client = record()
    client._leases["task-1"] = replace(LeaseEdge("task-1", "mine", NOW, NOW + TTL), **changes)

    assert claim(client, writer(client), "task-1", "mine", at, TTL).status is LeaseStatus.UNREADABLE_LEASE
    assert client.lease_write_count == 0


@pytest.mark.parametrize("runner_id", ["", None, 1])
def test_claim_refuses_invalid_runner_even_when_unassigned(runner_id):
    client = record()
    assert not claim(client, writer(client), "task-1", runner_id, NOW, TTL)
    assert client.lease_write_count == 0


@pytest.mark.parametrize("surface", ["fake", "wrapper"])
@pytest.mark.parametrize("runner_id", ["", None, 1])
def test_sink_refuses_invalid_runner_even_when_unassigned(surface, runner_id):
    client = record()
    sink = client if surface == "fake" else writer(client)
    edge = LeaseEdge("task-1", runner_id, NOW, NOW + TTL)
    assert not sink.compare_and_write_lease("task-1", None, edge, new_claim=True)
    assert client.lease_write_count == 0


@pytest.mark.parametrize("surface", ["fake", "wrapper"])
def test_direct_sink_rejects_claim_before_prior_return(surface):
    client = record()
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)
    assert return_lease(client, writer(client), "task-1", "mine", NOW + timedelta(minutes=2))
    before = client.read_lease("task-1")
    sink = client if surface == "fake" else writer(client)
    edge = LeaseEdge("task-1", "other", NOW + timedelta(minutes=1), NOW + timedelta(minutes=1) + TTL)

    assert not sink.compare_and_write_lease("task-1", before, edge, new_claim=True)
    assert client.read_lease("task-1") is before
    assert client.lease_write_count == 2


@pytest.mark.parametrize("operation", ["claim", "renew", "return"])
def test_wrong_task_lease_cannot_authorize_runner(operation):
    client = record()
    edge = LeaseEdge("task-2", "mine", NOW, NOW + TTL)
    client._leases["task-1"] = edge

    with pytest.raises(RuntimeError):
        read_state(client, "task-1", NOW)
    result = {
        "claim": lambda: claim(client, writer(client), "task-1", "mine", NOW, TTL),
        "renew": lambda: renew(client, writer(client), "task-1", "mine", NOW, TTL),
        "return": lambda: return_lease(client, writer(client), "task-1", "mine", NOW),
    }[operation]()
    assert result.status is LeaseStatus.UNREADABLE_LEASE
    assert client.lease_write_count == 0


@pytest.mark.parametrize("surface", ["fake", "wrapper"])
def test_direct_sink_rejects_expected_edge_for_other_task(surface):
    client = record()
    expected = LeaseEdge("task-2", "mine", NOW, NOW + TTL, NOW + timedelta(minutes=2))
    client._leases["task-1"] = expected
    sink = client if surface == "fake" else writer(client)
    edge = LeaseEdge("task-1", "other", NOW + timedelta(minutes=3), NOW + timedelta(minutes=3) + TTL)

    assert not sink.compare_and_write_lease("task-1", expected, edge, new_claim=True)
    assert client.read_lease("task-1") is expected
    assert client.lease_write_count == 0


def test_wrapper_contains_last_writer_wins_mutant_wm5_wm6():
    class LastWriterWins(FakeRecordClient):
        def compare_and_write_lease(self, task_id, expected, edge, *, new_claim=False, at=None):
            with self._lease_lock:
                self._leases[task_id] = edge
                self.lease_write_count += 1
            return True

    client = LastWriterWins()
    client.seed_rows("task", [{"entity_id": "task-1"}])
    results = competing_claims(client)
    assert sum(results) == 1
    assert client.lease_write_count == 1


def test_success_report_with_different_persisted_holder_stops_loser():
    class WrongHolder(FakeRecordClient):
        def compare_and_write_lease(self, task_id, expected, edge, *, new_claim=False, at=None):
            super().compare_and_write_lease(task_id, expected, replace(edge, runner_id="other"), new_claim=new_claim, at=at)
            return True

    client = WrongHolder()
    client.seed_rows("task", [{"entity_id": "task-1"}])
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL).status is LeaseStatus.FAILED_READBACK
    assert read_state(client, "task-1", NOW) is None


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
        def compare_and_write_lease(self, task_id, expected, edge, *, new_claim=False, at=None):
            return False

    client = FailedWrite()
    client.seed_rows("task", [{"entity_id": "task-1"}])
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL).status is LeaseStatus.CONFLICT
    assert read_state(client, "task-1", NOW) is None
    client = record()
    client.unreadable_read_types.add("task")
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL).status is LeaseStatus.UNREADABLE_TASK
    client.read_lease = lambda task_id: UNKNOWN
    with pytest.raises(RuntimeError):
        read_state(client, "task-1", NOW)


@pytest.mark.parametrize("surface", ["fake", "wrapper"])
def test_direct_sink_rejects_ineligible_task(surface):
    client = record(assigned_to="other")
    sink = client if surface == "fake" else writer(client)
    edge = LeaseEdge("task-1", "mine", NOW, NOW + TTL)
    assert not sink.compare_and_write_lease("task-1", None, edge, new_claim=True)
    assert client.lease_write_count == 0
    assert client.read_lease("task-1") is None


@pytest.mark.parametrize("surface", ["fake", "wrapper"])
def test_direct_sink_rejects_wrong_expected_holder(surface):
    client = record()
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)
    before = client.read_lease("task-1")
    sink = client if surface == "fake" else writer(client)
    edge = LeaseEdge("task-1", "other", before.claimed_at, before.expires_at)
    assert not sink.compare_and_write_lease("task-1", before, edge, at=NOW)
    assert client.read_lease("task-1") == before
    assert client.lease_write_count == 1


@pytest.mark.parametrize("surface", ["fake", "wrapper"])
@pytest.mark.parametrize("returned", [False, True])
def test_direct_sink_rejects_nonclaim_update_after_lapse(surface, returned):
    client = record()
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)
    before = client.read_lease("task-1")
    sink = client if surface == "fake" else writer(client)
    edge = replace(
        before,
        expires_at=before.expires_at + TTL,
        returned_at=before.expires_at if returned else None,
    )

    assert not sink.compare_and_write_lease("task-1", before, edge, at=before.expires_at)
    assert client.read_lease("task-1") == before
    assert client.lease_write_count == 1


@pytest.mark.parametrize("surface", ["fake", "wrapper"])
def test_direct_sink_requires_time_for_nonclaim_update(surface):
    client = record()
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)
    before = client.read_lease("task-1")
    sink = client if surface == "fake" else writer(client)

    assert not sink.compare_and_write_lease("task-1", before, replace(before, expires_at=before.expires_at + TTL))
    assert client.read_lease("task-1") is before
    assert client.lease_write_count == 1


@pytest.mark.parametrize("surface", ["claim", "fake", "wrapper"])
@pytest.mark.parametrize("bad_row", [None, {"entity_id": "task-1", "assigned_to": "other"}, {"assigned_to": "mine"}, {"entity_id": "task-2", "assigned_to": []}])
@pytest.mark.parametrize("bad_first", [False, True])
def test_entire_task_authorization_read_must_be_valid_and_unambiguous(surface, bad_row, bad_first):
    client = record()
    rows = [{"entity_id": "task-1", "assigned_to": "mine"}, bad_row]
    client.seed_rows("task", list(reversed(rows)) if bad_first else rows)

    if surface == "claim":
        assert claim(client, writer(client), "task-1", "mine", NOW, TTL).status is LeaseStatus.UNREADABLE_TASK
    else:
        sink = client if surface == "fake" else writer(client)
        edge = LeaseEdge("task-1", "mine", NOW, NOW + TTL)
        assert not sink.compare_and_write_lease("task-1", None, edge, new_claim=True)
    assert client.read_lease("task-1") is None
    assert client.lease_write_count == 0


@pytest.mark.parametrize("surface", ["fake", "wrapper"])
@pytest.mark.parametrize("bad_row", [None, {"entity_id": "task-1", "assigned_to": "other"}])
def test_nonclaim_sink_rejects_bad_later_authorization_row(surface, bad_row):
    client = record()
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL)
    before = client.read_lease("task-1")
    client.seed_rows("task", [{"entity_id": "task-1"}, bad_row])
    sink = client if surface == "fake" else writer(client)

    assert not sink.compare_and_write_lease(
        "task-1", before, replace(before, expires_at=before.expires_at + TTL), at=NOW
    )
    assert client.read_lease("task-1") is before
    assert client.lease_write_count == 1


@pytest.mark.parametrize("surface", ["fake", "wrapper"])
@pytest.mark.parametrize("failure", ["unknown", "error"])
def test_direct_sink_failed_readback_rolls_back(surface, failure):
    class FailedReadback(FakeRecordClient):
        def read_lease(self, task_id):
            if self.lease_write_count:
                if failure == "error":
                    raise OSError("read failed")
                return UNKNOWN
            return super().read_lease(task_id)

    client = FailedReadback()
    client.seed_rows("task", [{"entity_id": "task-1"}])
    sink = client if surface == "fake" else writer(client)
    edge = LeaseEdge("task-1", "mine", NOW, NOW + TTL)
    result = sink.compare_and_write_lease("task-1", None, edge, new_claim=True)
    assert not result
    assert client._leases == {}
    assert client.lease_edges == []
    assert client.lease_write_count == 0


def test_typed_recovery_outcomes():
    client = record(assigned_to="other")
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL).status is LeaseStatus.INELIGIBLE_TASK
    client = record()
    assert claim(client, writer(client), "task-1", "mine", NOW, TTL).status is LeaseStatus.ACCEPTED
    assert claim(client, writer(client), "task-1", "other", NOW, TTL).status is LeaseStatus.OTHER_HOLDER
    assert renew(client, writer(client), "task-1", "other", NOW, TTL).status is LeaseStatus.OTHER_HOLDER
    assert return_lease(client, writer(client), "task-1", "other", NOW).status is LeaseStatus.OTHER_HOLDER
    assert renew(client, writer(client), "missing", "mine", NOW, TTL).status is LeaseStatus.ABSENT_LEASE
    assert claim(client, writer(client), "missing", "mine", NOW, TTL).status is LeaseStatus.ABSENT_TASK
    client.read_lease = lambda task_id: UNKNOWN
    assert renew(client, writer(client), "task-1", "mine", NOW, TTL).status is LeaseStatus.UNREADABLE_LEASE


def test_failed_sink_readback_has_distinct_recovery_status():
    class FailedReadback(FakeRecordClient):
        def read_lease(self, task_id):
            if self.lease_write_count:
                return UNKNOWN
            return super().read_lease(task_id)

    client = FailedReadback()
    client.seed_rows("task", [{"entity_id": "task-1"}])
    result = claim(client, writer(client), "task-1", "mine", NOW, TTL)
    assert result.status is LeaseStatus.FAILED_READBACK
    assert not result.accepted
    assert result.recovery_action
    assert client.lease_write_count == 0
