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
    assert len(writes) == 1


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
    assert second["requeued"] == 0 and len(writes) == 1
    assert len(notice.sent) == 1  # no repeated operator note for an hourly skip


def test_finished_delivered_run_is_marked_done_without_relaunch(world, monkeypatch):
    row, writes, ledger = world
    ledger["deliveries"]["owner/repo#task:" + TASK] = {
        "task_id": TASK, "status": "opened", "run_id": "fly-done",
        "pr_number": 42,
        "pr_url": "https://github.com/owner/repo/pull/42", "readback": "passed"}
    seen = []
    def complete(task_id, **kwargs):
        seen.append(kwargs["result"])
        row["status"] = "done"
        return True
    monkeypatch.setattr(apis, "complete_task_with_result", complete)
    counts = asyncio.run(apis.recover_stranded_tasks(Notice()))
    assert counts["done"] == 1 and row["status"] == "done"
    assert seen == ["https://github.com/owner/repo/pull/42"] and writes == []


def test_dead_run_owner_is_requeued_only_without_a_live_process(world, monkeypatch):
    row, writes, ledger = world
    ledger["deliveries"]["owner/repo#task:" + TASK] = {
        "task_id": TASK, "status": "not_delivered", "run_id": "fly-dead"}
    ledger["in_flight"]["fly-dead"] = {"owner": "old-dispatcher"}
    ledger["owners"]["old-dispatcher"] = {"id": "old-dispatcher"}
    monkeypatch.setattr(fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(fly_runner, "get_executor",
                        lambda: SimpleNamespace(_active={"fly-dead"}))
    assert asyncio.run(apis.recover_stranded_tasks(Notice()))["requeued"] == 0
    assert writes == [] and row["status"] == "executing"
    monkeypatch.setattr(fly_runner, "get_executor",
                        lambda: SimpleNamespace(_active=set()))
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
    monkeypatch.setattr(apis, "set_task_status", lambda *a, **k: False)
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
