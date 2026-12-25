"""Restart recovery of Fly queued builds, with every external read faked."""

import asyncio
import copy
import json
import socket
from types import SimpleNamespace

import pytest

import apis
import build_delivery
import cloud_only
import fly_runner
from lib.daemon_runtime import artifact_resolver

TASK = "ent_queue_recovery"
RUN = "fly-queued-old"
HEAD = "a" * 40
KEY = "owner/repo#42"


class Notice:
    def __init__(self):
        self.sent = []

    def send(self, message, **kwargs):
        self.sent.append((message, kwargs))
        return True


@pytest.fixture(autouse=True)
def network_guard(monkeypatch):
    original_connect = socket.socket.connect

    def no_network(self, address):
        if self.family == socket.AF_UNIX:
            return original_connect(self, address)
        raise AssertionError(f"unexpected network connection to {address!r}")

    monkeypatch.setattr(socket.socket, "connect", no_network)


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "open_or_merge_pr")
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    row = {"status": "executing", "title": "Build", "repo": "owner/repo",
           "assigned_to": "cicada", "action_type": "open_or_merge_pr",
           "task_type": "existing_pr_correction", "pr_number": 42,
           "head_sha": HEAD,
           "context": json.dumps({"branch": "cicada/fix", "base_branch": "main"})}
    receipt = {"status": "launching", "run_id": "", "token": "old-token",
               "task_id": TASK, "branch": "cicada/fix",
               "dispatch_digest": getattr(apis, "_queue_dispatch_digest",
                                          lambda snapshot, skill: "approved")(row, "cicada"),
               "existing_pr": {"pr_number": "42", "head_sha": HEAD,
                               "branch": "cicada/fix", "base_branch": "main"}}
    doc = {"queue_waiters": {RUN: {"provider": "codex", "task_id": TASK,
                                   "owner": "old", "entered_at": 1., "updated_at": 2.}},
           "owners": {"old": {"id": "old"}, "current": {"id": "current"}},
           "in_flight": {}, "deliveries": {KEY: receipt}}
    initial_waiter = dict(doc["queue_waiters"][RUN])
    notes, dispatches = [], []

    class Ledger:
        def snapshot(self):
            return copy.deepcopy(doc)

        def queue_claim_dead(self, run_id, expected, owner, now):
            if doc["queue_waiters"].get(run_id) != expected:
                return False
            doc["queue_waiters"][run_id] = {**expected, "owner": owner,
                                            "updated_at": now}
            return True

        def queue_leave(self, run_id):
            doc["queue_waiters"].pop(run_id, None)

        def queue_leave_if(self, run_id, expected):
            if doc["queue_waiters"].get(run_id) != expected:
                return False
            doc["queue_waiters"].pop(run_id)
            return True

    class Client:
        async def list(self):
            return []

        async def get(self, machine_id):
            return None

    executor = SimpleNamespace(ledger=Ledger(), client=Client(),
                               instance_id="current",
                               config=SimpleNamespace(login_machines={}))
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    monkeypatch.setattr(fly_runner, "owner_provably_dead",
                        lambda owner: bool(owner and owner["id"] == "old"))
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version",
                        lambda task_id: (copy.deepcopy(row), "v1"))

    def note(task_id, message):
        notes.append(message)
        return copy.deepcopy(row)

    async def dispatch(task_id, snapshot, trigger, **kwargs):
        dispatches.append((task_id, trigger, kwargs))
        new_run = "fly-new" if task_id == TASK else f"fly-new-{task_id}"
        doc["queue_waiters"][new_run] = {**initial_waiter, "task_id": task_id,
                                         "owner": "current"}

    real_note = apis._queue_recovery_note
    monkeypatch.setattr(apis, "_queue_recovery_note", note)
    monkeypatch.setattr(apis, "dispatch_task", dispatch)
    monkeypatch.setattr(artifact_resolver, "read_back_delivered_pr",
                        lambda **kwargs: "")
    return SimpleNamespace(row=row, receipt=receipt, doc=doc, notes=notes,
                           dispatches=dispatches, notice=Notice(), real_note=real_note)


def recover(world):
    async def run():
        counts = await apis.recover_fly_queue_waiters(world.notice)
        if apis._queue_recovery_runs:
            await asyncio.gather(*list(apis._queue_recovery_runs))
        return counts

    return asyncio.run(asyncio.wait_for(run(), timeout=3))


def assert_reconciliation_without_dispatch(world, *, waiter_removed=True):
    assert world.dispatches == []
    assert len(world.notice.sent) == 1
    assert world.notice.sent[0][1]["dedupe_key"] == f"fly-queue-recovery:{TASK}:{RUN}"
    assert (RUN not in world.doc["queue_waiters"]) is waiter_removed


@pytest.mark.parametrize("cloud_mode", ["0", "1"])
def test_dead_waiter_requeues_once_under_the_same_receipt(world, monkeypatch, cloud_mode):
    monkeypatch.setenv(cloud_only.ENV_VAR, cloud_mode)
    counts = recover(world)
    assert counts["requeued"] == 1
    assert len(world.dispatches) == 1
    task, trigger, arguments = world.dispatches[0]
    assert (task, trigger) == (TASK, "fly_queue_recovery")
    assert arguments["_queue_recovery_receipt"] == world.receipt
    assert arguments["_queue_recovery_provider"] == "codex"
    assert "recovered after dispatcher restart" in world.notes[0]
    assert RUN not in world.doc["queue_waiters"]


def test_moved_pr_head_alerts_once_without_dispatch(world, monkeypatch):
    monkeypatch.setattr(artifact_resolver, "read_back_delivered_pr",
                        lambda **kwargs: "head moved")
    recover(world)
    assert not world.dispatches
    assert len(world.notice.sent) == 1
    assert "head moved" in world.notes[0]
    assert RUN not in world.doc["queue_waiters"]


def test_missing_machine_get_alerts_once_and_removes_claimed_waiter(world, monkeypatch):
    executor = fly_runner.get_executor()

    async def listed():
        return [{"id": "machine-1"}]

    monkeypatch.setattr(executor.client, "list", listed)
    assert asyncio.run(apis._queue_recovery_machine_state(executor, RUN)) is None
    recover(world)
    assert_reconciliation_without_dispatch(world)


@pytest.mark.parametrize("snapshot, version", [
    (None, None), ({"status": "blocked"}, "v2"),
])
def test_unreadable_or_nonexecuting_task_alerts_once_and_removes_claimed_waiter(
        world, monkeypatch, snapshot, version):
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version",
                        lambda task_id: (snapshot, version))
    recover(world)
    assert_reconciliation_without_dispatch(world)


@pytest.mark.parametrize("receipts", ["missing", "ambiguous"])
def test_missing_or_ambiguous_receipt_alerts_once_and_removes_claimed_waiter(
        world, receipts):
    if receipts == "missing":
        world.doc["deliveries"].clear()
    else:
        world.doc["deliveries"]["owner/other#task:" + TASK] = copy.deepcopy(world.receipt)
    recover(world)
    assert_reconciliation_without_dispatch(world)


def test_failed_note_confirmation_alerts_once_and_removes_claimed_waiter(world, monkeypatch):
    monkeypatch.setattr(apis, "_queue_recovery_note", lambda task_id, message: None)
    recover(world)
    assert_reconciliation_without_dispatch(world)


def test_note_readback_mismatch_refuses_confirmation(world, monkeypatch):
    monkeypatch.setattr(apis, "_queue_recovery_note", world.real_note)
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version",
                        lambda task_id: (copy.deepcopy(world.row), "v1"))
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *args, **kwargs: SimpleNamespace(ok=True, version="v2"))
    assert apis._queue_recovery_note(TASK, "recovered") is None
    recover(world)
    assert_reconciliation_without_dispatch(world)


@pytest.mark.parametrize("field, value", [
    ("head_sha", "b" * 40), ("repo", "other/repo"), ("pr_number", 43),
    ("context", json.dumps({"branch": "cicada/other", "base_branch": "main"})),
])
def test_target_changed_during_note_alerts_once_and_removes_claimed_waiter(
        world, monkeypatch, field, value):
    def changed_note(task_id, message):
        snapshot = copy.deepcopy(world.row)
        snapshot[field] = value
        return snapshot

    monkeypatch.setattr(apis, "_queue_recovery_note", changed_note)
    recover(world)
    assert_reconciliation_without_dispatch(world)


def test_live_owner_is_untouched(world, monkeypatch):
    monkeypatch.setattr(fly_runner, "owner_provably_dead", lambda owner: False)
    recover(world)
    assert RUN in world.doc["queue_waiters"]
    assert not world.notes and not world.dispatches and not world.notice.sent


def test_in_flight_run_only_adds_note(world):
    world.doc["in_flight"][RUN] = {"run_id": RUN, "task_id": TASK}
    recover(world)
    assert not world.dispatches and not world.notice.sent
    assert "a run is in flight" in world.notes[0]


def test_fly_machine_carrying_run_only_adds_note_and_removes_waiter(world, monkeypatch):
    executor = fly_runner.get_executor()

    async def listed():
        return [{"id": "machine-1"}]

    async def machine(machine_id):
        return {"config": {"metadata": {"ateles_run_id": RUN}}}

    monkeypatch.setattr(executor.client, "list", listed)
    monkeypatch.setattr(executor.client, "get", machine)
    counts = recover(world)
    assert counts["noted"] == 1
    assert world.dispatches == []
    assert "a run is in flight" in world.notes[0]
    assert world.notice.sent == []
    assert RUN not in world.doc["queue_waiters"]


@pytest.mark.parametrize("field, value", [
    ("action_type", "local_edit"), ("assigned_to", "waxwing"),
    ("description", "Different approved work"),
])
def test_changed_approved_dispatch_identity_refuses_requeue(world, field, value):
    world.row[field] = value
    recover(world)
    assert world.dispatches == []
    assert "approved dispatch identity" in world.notes[0]
    assert RUN not in world.doc["queue_waiters"]


def test_missing_dispatch_digest_refuses_requeue(world):
    world.receipt.pop("dispatch_digest")
    recover(world)
    assert world.dispatches == []
    assert "approved dispatch identity" in world.notes[0]
    assert RUN not in world.doc["queue_waiters"]


def test_prior_recovery_claim_refuses_requeue_after_restart(world):
    world.receipt["recovery_claimed"] = True
    recover(world)
    assert world.dispatches == []
    assert "recovery claim" in world.notes[0]
    assert len(world.notice.sent) == 1
    assert RUN not in world.doc["queue_waiters"]


def test_routing_no_longer_fly_refuses_requeue(world, monkeypatch):
    monkeypatch.delenv("APIS_FLY_RUNNER_CLASSES")
    recover(world)
    assert world.dispatches == []
    assert "Fly routing changed" in world.notes[0]
    assert RUN not in world.doc["queue_waiters"]


def test_original_task_dispatch_binds_digest_to_delivery_plan(world, monkeypatch):
    seen = []

    def plan(*args, **kwargs):
        seen.append(kwargs)
        return None

    monkeypatch.setattr(build_delivery, "plan_fly_delivery", plan)
    asyncio.run(apis._run_fly_delivery_task(
        "cicada", "work", entity_id=TASK, role="cicada",
        repository="owner/repo", key=("owner/repo", 42),
        run_agent_session_id=None, notifier=world.notice,
        action_class="open_or_merge_pr", task_snapshot=world.row))
    assert seen[0]["dispatch_digest"] == world.receipt["dispatch_digest"]


def test_two_starts_do_not_double_queue(world):
    recover(world)
    recover(world)
    assert len(world.dispatches) == 1
    assert len(world.notes) == 1
    assert "fly-new" in world.doc["queue_waiters"]


def test_crash_after_new_waiter_entry_replays_only_newest(world):
    world.doc["queue_waiters"]["fly-newer"] = {
        **world.doc["queue_waiters"][RUN], "entered_at": 10., "updated_at": 10.}
    recover(world)
    assert len(world.dispatches) == 1
    assert RUN not in world.doc["queue_waiters"]
    assert "fly-newer" not in world.doc["queue_waiters"]


def test_two_dead_tasks_keep_their_own_recovery_inputs(world, monkeypatch):
    second_task = "ent_queue_second"
    second_key = "owner/repo#43"
    second_run = "fly-queued-second"
    world.doc["queue_waiters"][second_run] = {
        **world.doc["queue_waiters"][RUN], "task_id": second_task}
    world.doc["deliveries"][second_key] = {
        **world.receipt, "task_id": second_task,
        "existing_pr": {**world.receipt["existing_pr"], "pr_number": "43"}}

    def read(task_id):
        row = copy.deepcopy(world.row)
        if task_id == second_task:
            row["pr_number"] = 43
        return row, "v1"

    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", read)
    monkeypatch.setattr(apis, "_queue_recovery_note",
                        lambda task_id, message: read(task_id)[0])
    recover(world)
    assert {task for task, _, _ in world.dispatches} == {TASK, second_task}
    assert {args["_queue_recovery_receipt"]["task_id"]
            for _, _, args in world.dispatches} == {TASK, second_task}
    assert not world.notice.sent


def test_ledger_keeps_waiter_owner_and_claims_it_once(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    old = {"id": "old", "pid": 101, "start": "old-start", "host": "local"}
    current = {"id": "current", "pid": 102, "start": "new-start", "host": "local"}
    old_ledger = fly_runner.FlyLedger(path, owner=old)
    old_ledger.queue_enter(RUN, "codex", TASK, "old", 1.)
    ledger = fly_runner.FlyLedger(path, owner=current)
    ledger.heartbeat()
    snap = ledger.snapshot()
    assert "old" in snap["owners"]
    monkeypatch.setattr(fly_runner, "owner_provably_dead",
                        lambda owner: bool(owner and owner["id"] == "old"))
    expected = snap["queue_waiters"][RUN]
    assert ledger.queue_claim_dead(RUN, expected, "current", 3.)
    assert not ledger.queue_claim_dead(RUN, expected, "current", 3.)
    assert ledger.snapshot()["queue_waiters"][RUN]["owner"] == "current"


def test_recovered_delivery_uses_original_receipt_and_settles_once(
        tmp_path, monkeypatch):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    plan = build_delivery.FlyDeliveryPlan(
        repository="owner/repo", branch="cicada/fix", base_branch="main",
        key=KEY, issue_number=42,
        target=build_delivery.ExistingPRTarget(42, "cicada/fix", "main", HEAD),
        task_id=TASK, dispatch_digest="approved")
    receipt = build_delivery._reservation_entry(plan, "original-token")
    assert ledger.reserve_delivery(KEY, receipt)
    monkeypatch.setattr(build_delivery, "_delivery_ledger", lambda: ledger)
    launches = []

    async def launch():
        launches.append(True)
        return SimpleNamespace(
            fly_delivery_status="not_delivered", remote_run_id="fly-new",
            remote_outcome_unknown=False, fly_delivery_commit="",
            fly_delivery_reason="", fly_pr_number=None, fly_pr_url="",
            fly_pr_description="", fly_delivery_readback_reason="")

    first = asyncio.run(build_delivery.run_fly_delivery(
        plan, launch, lambda reason: reason, recovery_receipt=receipt))
    second = asyncio.run(build_delivery.run_fly_delivery(
        plan, launch, lambda reason: reason, recovery_receipt=receipt))
    settled = ledger.snapshot()["deliveries"][KEY]
    assert first.remote_run_id == "fly-new"
    assert isinstance(second, str) and "changed" in second
    assert launches == [True]
    assert settled["token"] != "original-token"
    assert settled["dispatch_digest"] == "approved"
    assert settled["run_id"] == "fly-new"


def test_changed_target_after_recovery_preflight_refuses_launch(tmp_path, monkeypatch):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    admitted = build_delivery.FlyDeliveryPlan(
        repository="owner/repo", branch="cicada/fix", base_branch="main",
        key=KEY, issue_number=42,
        target=build_delivery.ExistingPRTarget(42, "cicada/fix", "main", HEAD),
        task_id=TASK, dispatch_digest="approved")
    receipt = build_delivery._reservation_entry(admitted, "original-token")
    assert ledger.reserve_delivery(KEY, receipt)
    monkeypatch.setattr(build_delivery, "_delivery_ledger", lambda: ledger)
    launched = []

    async def launch():
        launched.append(True)
        return None

    changed = build_delivery.FlyDeliveryPlan(
        repository="owner/repo", branch="cicada/fix", base_branch="main",
        key=KEY, issue_number=42,
        target=build_delivery.ExistingPRTarget(42, "cicada/fix", "main", "b" * 40),
        task_id=TASK, dispatch_digest="approved")
    result = asyncio.run(build_delivery.run_fly_delivery(
        changed, launch, lambda reason: reason, recovery_receipt=receipt))
    assert "changed" in result
    assert launched == []


def test_changed_receipt_after_recovery_preflight_refuses_launch(tmp_path, monkeypatch):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    plan = build_delivery.FlyDeliveryPlan(
        repository="owner/repo", branch="cicada/fix", base_branch="main",
        key=KEY, issue_number=42,
        target=build_delivery.ExistingPRTarget(42, "cicada/fix", "main", HEAD),
        task_id=TASK, dispatch_digest="approved")
    receipt = build_delivery._reservation_entry(plan, "original-token")
    assert ledger.reserve_delivery(KEY, receipt)
    monkeypatch.setattr(build_delivery, "_delivery_ledger", lambda: ledger)
    launched = []

    async def launch():
        launched.append(True)
        return None

    # A second ledger read at the delivery entrance sees a different receipt.
    changed = {**receipt, "token": "another-token"}
    assert ledger.replace_delivery(KEY, receipt, changed)
    result = asyncio.run(build_delivery.run_fly_delivery(
        plan, launch, lambda reason: reason, recovery_receipt=receipt))
    assert "changed" in result
    assert launched == []


@pytest.mark.parametrize("mutation", ["clear", "replace", "write_error"])
def test_receipt_mutated_before_atomic_recovery_claim_never_launches(
        tmp_path, monkeypatch, mutation):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    binding = ({"dispatch_digest": "approved"}
               if "dispatch_digest" in build_delivery.FlyDeliveryPlan.__dataclass_fields__ else {})
    plan = build_delivery.FlyDeliveryPlan(
        repository="owner/repo", branch="cicada/fix", base_branch="main",
        key=KEY, issue_number=42,
        target=build_delivery.ExistingPRTarget(42, "cicada/fix", "main", HEAD),
        task_id=TASK, **binding)
    receipt = build_delivery._reservation_entry(plan, "original-token")
    assert ledger.reserve_delivery(KEY, receipt)
    monkeypatch.setattr(build_delivery, "_delivery_ledger", lambda: ledger)
    original_replace = ledger.replace_delivery
    launched = []

    def interleaved_replace(key, expected, entry):
        if mutation == "clear":
            assert ledger.release_delivery(KEY, "original-token")
        elif mutation == "write_error":
            raise fly_runner.FlyLedgerError("write outcome unknown")
        else:
            assert original_replace(KEY, receipt, {**receipt, "token": "another-token"})
        return original_replace(key, expected, entry)

    monkeypatch.setattr(ledger, "replace_delivery", interleaved_replace)

    async def launch():
        launched.append(True)
        return None

    result = asyncio.run(build_delivery.run_fly_delivery(
        plan, launch, lambda reason: reason, recovery_receipt=receipt))
    assert ("could not be claimed" if mutation == "write_error" else "changed") in result
    assert launched == []
