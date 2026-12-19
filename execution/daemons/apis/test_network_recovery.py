"""Synthetic recovery checks: no network or child process is used."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import apis  # noqa: E402
import build_delivery  # noqa: E402
import fly_runner  # noqa: E402
from lib.daemon_runtime import artifact_resolver  # noqa: E402
from lib.daemon_runtime.task_lifecycle import FieldWrite, TaskStatus  # noqa: E402

TASK = "ent_synthetic_recovery"
_REAL_STATUS_WRITE = apis._write_dispatch_status  # conftest makes it unverified for other tests


@pytest.fixture(autouse=True)
def _real_dispatch_status_write(monkeypatch):
    monkeypatch.setattr(apis, "_write_dispatch_status", _REAL_STATUS_WRITE)



class Notice:
    def __init__(self):
        self.sent = []

    def send(self, message, **kwargs):
        self.sent.append(message)


@pytest.fixture
def world(monkeypatch):
    row = {"status": "executing", "title": "Build", "repo": "owner/repo",
           "assigned_to": "cicada", "action_type": "open_or_merge_pr"}
    version = {"n": 1}
    writes = []
    ledger = {"deliveries": {}, "in_flight": {}, "owners": {}}

    def query(*args, **kwargs):
        wanted = kwargs["snapshot_filters"]["status"]["value"]
        return [{"entity_id": TASK, "snapshot": dict(row)}] if row["status"] == wanted else []

    def save(task_id, status, **kwargs):
        assert task_id == TASK
        row["status"] = status.value
        if kwargs.get("reason") is not None:
            row["blocked_reason"] = kwargs["reason"]
        writes.append(("status", status.value))
        version["n"] += 1
        return True

    def read_versioned(task_id):
        return dict(row), f"v{version['n']}"

    def save_if_version(task_id, field, value, *, expected_version, **kwargs):
        assert task_id == TASK
        if expected_version != f"v{version['n']}":
            return FieldWrite(False, conflict=True)
        row[field] = value
        writes.append((field, value))
        version["n"] += 1
        return FieldWrite(True, version=f"v{version['n']}")

    monkeypatch.setattr(apis, "query_all_entities", query)
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda _: dict(row))
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", read_versioned)
    monkeypatch.setattr(apis, "set_task_status", save)
    monkeypatch.setattr(apis, "set_task_field_if_version", save_if_version)
    monkeypatch.setattr(build_delivery, "_delivery_ledger",
                        lambda: SimpleNamespace(snapshot=lambda: ledger))
    monkeypatch.setattr(apis, "_tasks_in_dispatch", {})
    monkeypatch.setattr(apis, "_detached_runs_in_progress", set())
    return row, writes, ledger


def _statuses(writes):
    return [value for field, value in writes if field == "status"]


def test_transient_prelaunch_failure_then_success_starts_once(monkeypatch):
    sleeps = []
    attempts = []

    async def sleep(delay):
        sleeps.append(delay)

    async def spawn():
        attempts.append(1)
        if len(attempts) == 1:
            return SimpleNamespace(error="agent_policy unavailable: agent_policy for 'cicada' "
                                   "is unavailable (query, transport_error)",
                                   policy_unavailable=True, definition_unavailable=False,
                                   fly_nothing_launched=False)
        return SimpleNamespace(ok=True, error="", policy_unavailable=False,
                               definition_unavailable=False, fly_nothing_launched=False)

    monkeypatch.setattr(apis.asyncio, "sleep", sleep)
    result = asyncio.run(apis._spawn_with_prelaunch_retry(spawn))
    assert result.ok and len(attempts) == 2 and sleeps == [10]


def test_persistent_prelaunch_failure_is_bounded_and_routes_for_retry(world, monkeypatch):
    row, writes, _ = world
    async def sleep(_):
        pass
    async def spawn():
        return SimpleNamespace(error="agent_policy unavailable: agent_policy for 'cicada' "
                               "is unavailable (query, transport_error)",
                               policy_unavailable=True, definition_unavailable=False,
                               fly_nothing_launched=False)
    monkeypatch.setattr(apis.asyncio, "sleep", sleep)
    result = asyncio.run(apis._spawn_with_prelaunch_retry(spawn))
    assert apis._transient_prelaunch_refusal(result)
    assert asyncio.run(apis._requeue_stranded_task(TASK, row, "lookup unavailable",
                                                  allow_recent=True))
    assert row["status"] == "routed"
    assert "lookup unavailable" in row["blocked_reason"]
    assert _statuses(writes) == ["routed"]


def test_stranded_pass_requeues_once_per_hour_and_starts_no_process(world, monkeypatch):
    row, writes, _ = world
    monkeypatch.setenv("APIS_CLOUD_ONLY", "1")
    async def forbidden(*args, **kwargs):
        raise AssertionError("recovery started a process")
    monkeypatch.setattr(apis, "_spawn_harness_skill", forbidden)
    notice = Notice()
    first = asyncio.run(apis.recover_stranded_tasks(notice))
    assert first["requeued"] == 1 and row["status"] == "routed"
    row["status"] = "executing"  # a later dispatcher died before its run
    second = asyncio.run(apis.recover_stranded_tasks(notice))
    assert second["requeued"] == 0 and _statuses(writes) == ["routed"]
    assert len(notice.sent) == 1  # no repeated operator note for an hourly skip


def test_finished_delivered_run_is_marked_done_without_relaunch(world, monkeypatch):
    row, writes, ledger = world
    ledger["deliveries"]["owner/repo#task:" + TASK] = {
        "task_id": TASK, "status": "opened", "run_id": "fly-done",
        "pr_number": 42,
        "pr_url": "https://github.com/owner/repo/pull/42", "readback": "passed"}
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert counts["done"] == 1 and row["status"] == "done"
    assert row["result"] == "https://github.com/owner/repo/pull/42"
    assert [f for f, _ in writes] == ["result", "blocked_reason", "status"]


def test_dead_run_owner_with_reservation_in_flight_is_never_requeued(world, monkeypatch):
    """A dead dispatcher owner does not prove its Fly machine stopped."""
    row, writes, ledger = world
    ledger["deliveries"]["owner/repo#task:" + TASK] = {
        "task_id": TASK, "status": "not_delivered", "run_id": "fly-dead"}
    ledger["in_flight"]["fly-dead"] = {"owner": "old-dispatcher"}
    ledger["owners"]["old-dispatcher"] = {"id": "old-dispatcher"}
    monkeypatch.setattr(fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(fly_runner, "get_executor",
                        lambda: SimpleNamespace(_active=set()))
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert counts["requeued"] == 0 and counts["unknown"] == 1
    assert writes == [] and row["status"] == "executing"
    # Once the reaper settles the reservation, the proven no-delivery receipt allows a retry.
    del ledger["in_flight"]["fly-dead"]
    assert asyncio.run(apis.recover_stranded_tasks(Notice()))["requeued"] == 1
    assert row["status"] == "routed"


def test_pushed_branch_is_done_only_after_a_matching_remote_head(world, monkeypatch):
    row, _, ledger = world
    commit = "a" * 40
    ledger["deliveries"]["owner/repo#task:" + TASK] = {
        "task_id": TASK, "status": "pr_failed", "run_id": "fly-done",
        "branch": "cicada/recovery", "commit": commit}
    calls = []
    monkeypatch.setattr(artifact_resolver, "read_back_delivered_branch",
                        lambda **kw: calls.append(kw["commit"]) or True)
    def complete(task_id, **kwargs):
        row["status"] = "done"
        return True
    monkeypatch.setattr(apis, "complete_task_with_result", complete)
    assert asyncio.run(apis.recover_stranded_tasks(Notice()))["done"] == 1
    assert calls == [commit] and row["status"] == "done"


def test_failed_executing_write_prevents_a_launch(world, monkeypatch):
    row, _, _ = world
    row["status"] = "routed"
    monkeypatch.setattr(apis, "set_task_field_if_version", lambda *a, **k: FieldWrite(False))
    async def sleep(_):
        pass
    monkeypatch.setattr(apis.asyncio, "sleep", sleep)
    assert not asyncio.run(apis._write_dispatch_status(
        TASK, TaskStatus.EXECUTING, from_status="routed", key_suffix="synthetic"))
    assert row["status"] == "routed"


def test_lens_identity_is_rechecked_after_boot_failure(monkeypatch):
    calls = []
    sleeps = []
    async def check():
        calls.append(1)
        if len(calls) == 1:
            return SimpleNamespace(authors=frozenset(), failed=("lookup",))
        return SimpleNamespace(authors=frozenset({"agent"}), failed=())
    async def sleep(seconds):
        sleeps.append(seconds)
    monkeypatch.setattr(apis.asyncio, "sleep", sleep)
    assert asyncio.run(apis.retry_lens_comment_identities(
        SimpleNamespace(check_lens_comment_identities=check)))
    assert len(calls) == 2 and sleeps == [60]


def test_unreadable_inventory_makes_no_writes_and_sends_one_notice(world, monkeypatch):
    _, writes, _ = world
    def broken(*args, **kwargs):
        raise OSError("inventory unavailable")
    monkeypatch.setattr(apis, "query_all_entities", broken)
    notice = Notice()
    counts = asyncio.run(apis.recover_stranded_tasks(notice))
    assert writes == [] and counts["unknown"] == 1 and len(notice.sent) == 1


@pytest.mark.parametrize("ledger_doc", ["raise", {"deliveries": {}},
                                        {"deliveries": {}, "in_flight": {}},
                                        {"in_flight": {}, "owners": {}}])
def test_unreadable_or_partial_ledger_makes_no_writes(world, monkeypatch, ledger_doc):
    row, writes, _ = world
    def snapshot():
        if ledger_doc == "raise":
            raise OSError("ledger unavailable")
        return ledger_doc
    monkeypatch.setattr(build_delivery, "_delivery_ledger",
                        lambda: SimpleNamespace(snapshot=snapshot))
    notice = Notice()
    counts = asyncio.run(apis.recover_stranded_tasks(notice))
    assert writes == [] and row["status"] == "executing"
    assert counts["unknown"] == 1 and len(notice.sent) == 1


@pytest.mark.parametrize("read", ["raise", None, "done", "routed"])
def test_unreadable_task_read_is_unresolved_not_requeued(world, monkeypatch, read):
    _, writes, _ = world
    def fetch(_):
        if read == "raise":
            raise OSError("task unavailable")
        return None if read is None else {"status": read}
    monkeypatch.setattr(apis, "fetch_task_snapshot", fetch)
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert writes == [] and counts["unknown"] == 1 and counts["requeued"] == 0


def test_duplicate_receipts_for_one_task_are_unknown(world):
    row, writes, ledger = world
    for run in ("fly-a", "fly-b"):
        ledger["deliveries"][f"owner/repo#{run}"] = {
            "task_id": TASK, "status": "not_delivered", "run_id": run}
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert writes == [] and counts["unknown"] == 1 and row["status"] == "executing"


@pytest.mark.parametrize("status", ["unknown", "unreported", "launching", "pr_failed",
                                    "push_failed", "no_time", "opened", "updated",
                                    "a-future-status", ""])
def test_unrecognized_or_unproven_receipt_status_is_unknown(world, status):
    row, writes, ledger = world
    ledger["deliveries"]["owner/repo#task:" + TASK] = {
        "task_id": TASK, "status": status, "run_id": "fly-x"}
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert writes == [] and counts["unknown"] == 1 and row["status"] == "executing"


def test_no_delivery_receipt_with_a_commit_is_unknown(world):
    row, writes, ledger = world
    ledger["deliveries"]["owner/repo#task:" + TASK] = {
        "task_id": TASK, "status": "no_changes", "run_id": "fly-x", "commit": "b" * 40}
    assert asyncio.run(apis.recover_stranded_tasks(Notice()))["unknown"] == 1
    assert writes == [] and row["status"] == "executing"


def test_task_completed_between_read_and_requeue_is_not_reopened(world, monkeypatch):
    """The recovery write is conditioned on the version read with ``executing``."""
    row, writes, _ = world
    real_read = apis.fetch_task_snapshot_and_version
    def read_then_complete(task_id):
        snap, version = real_read(task_id)
        row["status"] = "done"  # another worker completes the task right after the read
        return snap, version + "-stale"
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", read_then_complete)
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert counts["requeued"] == 0 and counts["unknown"] == 1
    assert row["status"] == "done" and writes == []


def test_task_already_terminal_at_write_time_is_never_moved(world, monkeypatch):
    row, writes, _ = world
    real_fetch = apis.fetch_task_snapshot
    calls = []
    def fetch(task_id):
        calls.append(1)
        snap = real_fetch(task_id)
        row["status"] = "done"  # completed after the scan's own read
        return snap
    monkeypatch.setattr(apis, "fetch_task_snapshot", fetch)
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert counts["requeued"] == 0 and row["status"] == "done" and writes == []


def test_status_write_that_does_not_read_back_prevents_a_launch(world, monkeypatch):
    """The write reports success but the read-back shows another status."""
    row, _, _ = world
    row["status"] = "routed"
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: FieldWrite(True, version="v9"))  # nothing persisted
    async def sleep(_):
        pass
    monkeypatch.setattr(apis.asyncio, "sleep", sleep)
    assert not asyncio.run(apis._write_dispatch_status(
        TASK, TaskStatus.EXECUTING, from_status="routed", key_suffix="synthetic"))
    assert row["status"] == "routed"


def _no_sleep(monkeypatch):
    sleeps = []

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(apis.asyncio, "sleep", sleep)
    return sleeps


def test_prelaunch_write_is_conditional_and_reads_back(world, monkeypatch):
    row, writes, _ = world
    row["status"] = "routed"
    _no_sleep(monkeypatch)
    assert asyncio.run(apis._write_dispatch_status(
        TASK, TaskStatus.EXECUTING, from_status="routed", key_suffix="synthetic"))
    assert row["status"] == "executing" and writes == [("status", "executing")]


@pytest.mark.parametrize("target,observed", [(TaskStatus.EXECUTING, "routed"),
                                             (TaskStatus.ROUTED, "pending")])
def test_task_completed_during_prelaunch_backoff_is_never_reopened(world, monkeypatch,
                                                                   target, observed):
    """A failed attempt, then another worker completes the task during the backoff:
    the retry must not overwrite ``done``, and no launch may follow."""
    row, writes, _ = world
    row["status"] = observed
    real_write = apis.set_task_field_if_version
    attempts = []

    def fail_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            return FieldWrite(False)  # transport failure: nothing written
        return real_write(*args, **kwargs)

    async def complete_during_backoff(_):
        row["status"] = "done"

    monkeypatch.setattr(apis, "set_task_field_if_version", fail_once)
    monkeypatch.setattr(apis.asyncio, "sleep", complete_during_backoff)
    assert not asyncio.run(apis._write_dispatch_status(
        TASK, target, from_status=observed, key_suffix="synthetic"))
    assert row["status"] == "done" and writes == [] and len(attempts) == 1


def test_prelaunch_version_conflict_stops_without_retry(world, monkeypatch):
    row, writes, _ = world
    row["status"] = "routed"
    sleeps = _no_sleep(monkeypatch)
    calls = []
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: calls.append(1) or FieldWrite(False, conflict=True))
    assert not asyncio.run(apis._write_dispatch_status(
        TASK, TaskStatus.EXECUTING, from_status="routed", key_suffix="synthetic"))
    assert len(calls) == 1 and sleeps == [] and row["status"] == "routed"


def test_prelaunch_write_without_observed_status_writes_nothing(world, monkeypatch):
    row, writes, _ = world
    row["status"] = "routed"
    _no_sleep(monkeypatch)
    assert not asyncio.run(apis._write_dispatch_status(
        TASK, TaskStatus.EXECUTING, from_status=None, key_suffix="synthetic"))
    assert writes == [] and row["status"] == "routed"


def test_routed_write_stops_when_a_committed_write_returns_no_version(world, monkeypatch):
    """The routed write that also clears a hold reason is a two-write sequence; a
    committed status write with no version must end it, not re-read and continue."""
    row, writes, _ = world
    row["status"] = "awaiting_approval"
    row["blocked_reason"] = "held"
    sleeps = _no_sleep(monkeypatch)

    def no_version(task_id, field, value, *, expected_version, **kwargs):
        row[field] = value
        writes.append((field, value))
        return FieldWrite(True, version=None)

    monkeypatch.setattr(apis, "set_task_field_if_version", no_version)
    assert not asyncio.run(apis._write_dispatch_status(
        TASK, TaskStatus.ROUTED, from_status="awaiting_approval", reason="",
        key_suffix="synthetic"))
    assert writes == [("status", "routed")] and row["blocked_reason"] == "held"
    assert sleeps == []


def test_recovery_sequence_stops_when_a_committed_write_returns_no_version(world, monkeypatch):
    """A later write is never conditioned on a re-read made after the version proof
    was lost, even when the task still reads ``executing``."""
    row, writes, ledger = world
    ledger["deliveries"]["owner/repo#task:" + TASK] = {
        "task_id": TASK, "status": "opened", "run_id": "fly-done", "pr_number": 42,
        "pr_url": "https://github.com/owner/repo/pull/42", "readback": "passed"}

    def no_version(task_id, field, value, *, expected_version, **kwargs):
        row[field] = value
        writes.append((field, value))
        return FieldWrite(True, version=None)

    monkeypatch.setattr(apis, "set_task_field_if_version", no_version)
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert counts["done"] == 0 and counts["unknown"] == 1
    assert [f for f, _ in writes] == ["result"] and row["status"] == "executing"


@pytest.mark.parametrize("key,entry_task", [
    ("owner/repo#task:" + TASK, "ent_another_task"),      # key names us, receipt another task
    ("owner/repo#task:" + TASK, None),                      # receipt records no task
    ("other/repo#task:" + TASK, TASK),                      # another repository's key
    ("owner/repo#task:ent_another_task", TASK),             # key for another task
    ("owner/repo#7", TASK),                                 # issue key this task does not derive
])
def test_receipt_with_disagreeing_identifiers_is_not_delivery_proof(world, key, entry_task):
    row, writes, ledger = world
    entry = {"status": "opened", "run_id": "fly-other", "pr_number": 42,
             "pr_url": "https://github.com/owner/repo/pull/42", "readback": "passed"}
    if entry_task is not None:
        entry["task_id"] = entry_task
    ledger["deliveries"][key] = entry
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert counts["done"] == 0 and counts["requeued"] == 0 and counts["unknown"] == 1
    assert writes == [] and row["status"] == "executing"


@pytest.mark.parametrize("entry_task", ["ent_another_task", None])
def test_receipt_with_disagreeing_identifiers_never_proves_a_branch(world, monkeypatch,
                                                                    entry_task):
    row, writes, ledger = world
    entry = {"status": "pr_failed", "run_id": "fly-x", "branch": "b", "commit": "c" * 40}
    if entry_task:
        entry["task_id"] = entry_task
    ledger["deliveries"]["owner/repo#task:" + TASK] = entry
    monkeypatch.setattr(artifact_resolver, "read_back_delivered_branch",
                        lambda **kw: pytest.fail("a foreign receipt was used as proof"))
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert counts["unknown"] == 1 and writes == [] and row["status"] == "executing"


def test_prelaunch_launch_retry_stops_when_the_task_changed_during_backoff(monkeypatch):
    """A transient refusal, then the task is completed during the backoff: no relaunch."""
    attempts = []
    _no_sleep(monkeypatch)

    async def spawn():
        attempts.append(1)
        return SimpleNamespace(error="agent_policy unavailable: agent_policy for 'cicada' "
                               "is unavailable (query, transport_error)",
                               policy_unavailable=True, definition_unavailable=False,
                               fly_nothing_launched=False)

    async def changed():
        return False

    result = asyncio.run(apis._spawn_with_prelaunch_retry(spawn, changed))
    assert len(attempts) == 1 and apis._transient_prelaunch_refusal(result)
