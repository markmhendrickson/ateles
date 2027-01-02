"""The Apis event stream does not wait for agent runs.

``handle_event`` is awaited by the SSE loop one event at a time. The created
and checkpoint_brief branches used to await the whole agent run (up to 30
minutes), so the stream heard nothing else meanwhile. They now pass
``detach_after_accept=True``: reading, gating and the hold path stay on the
stream, and only the run after the task durably enters EXECUTING is detached.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import apis  # noqa: E402
from lib.daemon_runtime.sse_client import NeotomaEvent  # noqa: E402
from test_checkpoint_release import (  # noqa: E402,F401 — fixture re-export
    CHECKPOINT_TYPE,
    _cicada_delivers_a_pr,
    _Notifier,
    release_store,
)

# Bounded wait for "handle_event returned": far below any real run.
RETURN_TIMEOUT = 0.5


async def _no_hydrate(event):
    return event


def _event(entity_type: str, entity_id: str, action: str, snapshot: dict):
    return NeotomaEvent(
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        snapshot=snapshot,
        hydrated=True,
    )


async def _drain_background():
    background = list(apis._background_dispatch_tasks)
    if background:
        await asyncio.gather(*background, return_exceptions=True)


@pytest.fixture
def fake_created_dispatch(monkeypatch):
    """Model dispatch_task's detach point: the run is held open on an event.

    Honors ``detach_after_accept`` exactly as the real dispatch_task does (a
    background task in ``_background_dispatch_tasks`` vs an inline await), so a
    handle_event that drops the argument blocks on the held run.
    """
    monkeypatch.setattr(apis, "hydrate_snapshot", _no_hydrate)
    monkeypatch.setattr(apis, "_created_seen", {})
    monkeypatch.setattr(apis, "_announced", {})
    release = asyncio.Event()
    started: list[str] = []

    async def fake_dispatch(entity_id, snapshot, trigger, notifier, **kwargs):
        async def _finish_dispatch():
            started.append(entity_id)
            await release.wait()

        if kwargs.get("detach_after_accept"):
            task = asyncio.create_task(
                _finish_dispatch(), name=f"apis-dispatch-{entity_id}-{trigger}"
            )
            apis._background_dispatch_tasks.add(task)
            task.add_done_callback(apis._background_dispatch_done)
            return None
        await _finish_dispatch()
        return None

    monkeypatch.setattr(apis, "dispatch_task", fake_dispatch)
    yield started, release
    release.set()


@pytest.mark.asyncio
async def test_created_event_returns_while_run_held_open(fake_created_dispatch):
    started, release = fake_created_dispatch
    notifier = _Notifier()
    try:
        await asyncio.wait_for(
            apis.handle_event(
                _event("task", "ent_task_a", "created", {"title": "A"}), notifier
            ),
            timeout=RETURN_TIMEOUT,
        )
        await asyncio.wait_for(
            apis.handle_event(
                _event("task", "ent_task_b", "created", {"title": "B"}), notifier
            ),
            timeout=RETURN_TIMEOUT,
        )
        await asyncio.sleep(0)
        assert started == ["ent_task_a", "ent_task_b"]
    finally:
        release.set()
        await _drain_background()


@pytest.mark.asyncio
async def test_duplicate_created_does_not_start_second_run(fake_created_dispatch):
    started, release = fake_created_dispatch
    notifier = _Notifier()
    try:
        for _ in range(2):
            await asyncio.wait_for(
                apis.handle_event(
                    _event("task", "ent_task_a", "created", {"title": "A"}),
                    notifier,
                ),
                timeout=RETURN_TIMEOUT,
            )
        await asyncio.sleep(0)
        assert started == ["ent_task_a"]
        assert len(apis._background_dispatch_tasks) == 1
    finally:
        release.set()
        await _drain_background()


def _approve_and_run_real(monkeypatch, records, brief_id, spawn):
    monkeypatch.setattr(apis, "hydrate_snapshot", _no_hydrate)
    monkeypatch.setattr(apis, "DRY_RUN", False)
    monkeypatch.setattr(apis, "RUN_CONVERSATIONS", False)
    monkeypatch.setattr(apis, "RUN_EMAIL", False)
    _cicada_delivers_a_pr(monkeypatch, records)
    monkeypatch.setattr(apis, "_spawn_harness_skill", spawn)
    records[brief_id]["snapshot"]["status"] = "approved"


@pytest.mark.asyncio
async def test_approved_checkpoint_event_returns_while_run_held_open(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    finish = asyncio.Event()
    spawn_started = asyncio.Event()
    _Success = _cicada_delivers_a_pr(monkeypatch, records)

    async def slow_spawn(*args, **kwargs):
        spawn_started.set()
        await finish.wait()
        return _Success()

    _approve_and_run_real(monkeypatch, records, brief_id, slow_spawn)
    monkeypatch.setattr(apis, "_created_seen", {})
    later_dispatches: list[str] = []
    real_dispatch = apis.dispatch_task

    async def spy_dispatch(entity_id, *args, **kwargs):
        if entity_id != task_id:
            later_dispatches.append(entity_id)
            return None
        return await real_dispatch(entity_id, *args, **kwargs)

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)
    notifier = _Notifier()
    try:
        await asyncio.wait_for(
            apis.handle_event(
                _event(CHECKPOINT_TYPE, brief_id, "updated", {}), notifier
            ),
            timeout=RETURN_TIMEOUT,
        )
        await asyncio.wait_for(spawn_started.wait(), timeout=RETURN_TIMEOUT)
        assert records[task_id]["snapshot"]["status"] == "executing"
        assert records[brief_id]["snapshot"]["resolved_dispatched"] is True

        await asyncio.wait_for(
            apis.handle_event(
                _event("task", "ent_task_other", "created", {"title": "B"}),
                notifier,
            ),
            timeout=RETURN_TIMEOUT,
        )
        assert later_dispatches == ["ent_task_other"]
    finally:
        finish.set()
        await _drain_background()


@pytest.mark.asyncio
async def test_detached_run_that_raises_is_logged_and_marks_failed(
    monkeypatch, release_store, caplog
):
    records, brief_id, task_id = release_store

    async def crashing_spawn(*args, **kwargs):
        raise RuntimeError("harness exploded")

    _approve_and_run_real(monkeypatch, records, brief_id, crashing_spawn)

    class _Job:
        def finished(self, message):
            return None

        def failed(self, message):
            return None

    monkeypatch.setattr(apis._activity, "started", lambda message: _Job())
    caplog.set_level(logging.ERROR, logger=apis.log.name)

    await asyncio.wait_for(
        apis.handle_event(_event(CHECKPOINT_TYPE, brief_id, "updated", {}), _Notifier()),
        timeout=RETURN_TIMEOUT,
    )
    await _drain_background()
    await asyncio.sleep(0)

    # Same state a failed inline run leaves: FAILED with the crash as reason.
    assert records[task_id]["snapshot"]["status"] == "failed"
    assert "dispatch raised RuntimeError" in records[task_id]["snapshot"][
        "blocked_reason"
    ]
    failures = [r for r in caplog.records if "detached dispatch" in r.getMessage()]
    assert failures, "detached failure was not logged"
    assert task_id in failures[0].getMessage()
    assert failures[0].exc_info and isinstance(failures[0].exc_info[1], RuntimeError)


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_case", [
    "empty", "unreadable", "ledger_error", "prior", "current", "bad_before", "bad_after",
    "bad_only", "other_waiter",
])
async def test_cancelled_detached_approval_is_held_with_reason(
    monkeypatch, release_store, receipt_case
):
    records, brief_id, task_id = release_store
    started = asyncio.Event()
    never = asyncio.Event()

    async def cancelled_spawn(*args, **kwargs):
        started.set()
        await never.wait()

    _approve_and_run_real(monkeypatch, records, brief_id, cancelled_spawn)
    receipt = {"task_id": task_id, "approval_checkpoint_id": brief_id,
               "status": "updated", "branch": "cicada/current", "token": "a" * 32,
               "run_id": "fly-" + "b" * 16}
    def ledger_snapshot(self):
        if receipt_case == "unreadable" and started.is_set():
            raise OSError("ledger unreadable")
        if receipt_case == "ledger_error" and started.is_set():
            raise apis.fly_runner.FlyLedgerError("ledger unreadable")
        held = ({**receipt, "approval_checkpoint_id": "ent_prior"}
                if receipt_case == "prior" else receipt)
        malformed_after_start = started.is_set()
        deliveries = ({"key": held} if receipt_case in {"prior", "current"} else
                      {"bad": None, "key": receipt}
                      if receipt_case == "bad_before" and malformed_after_start else
                      {"key": receipt, "bad": None}
                      if receipt_case == "bad_after" and malformed_after_start else
                      {"bad": None}
                      if receipt_case == "bad_only" and malformed_after_start else {})
        waiters = ({"fly-" + "c" * 16: {"task_id": task_id,
                    "approval_checkpoint_id": "ent_prior"}}
                   if receipt_case == "other_waiter" else {})
        return {"deliveries": deliveries, "in_flight": {}, "queue_waiters": waiters}

    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger",
                        lambda: type("Ledger", (), {"snapshot": ledger_snapshot})())
    filed = []
    monkeypatch.setattr(
        apis, "_file_fresh_checkpoint", lambda **kwargs: filed.append(kwargs) or "ent_new"
    )

    def hold(task_id_arg, expected, writes, suffix, *, evidence):
        assert expected == "executing"
        assert task_id_arg == task_id
        records[task_id]["snapshot"].update(dict(writes))
        return True

    monkeypatch.setattr(apis, "_conditional_recovery_write", hold)
    notifier = _Notifier()
    await apis.handle_event(_event(CHECKPOINT_TYPE, brief_id, "updated", {}), notifier)
    await asyncio.wait_for(started.wait(), timeout=RETURN_TIMEOUT)
    tasks = list(apis._background_dispatch_tasks)
    assert len(tasks) == 1
    tasks[0].cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if receipt_case == "current":
        assert records[task_id]["snapshot"]["status"] == "executing"
        assert len(filed) == 0
        assert any("run found" in message for message in notifier.sent)
        return
    assert records[task_id]["snapshot"]["status"] == "blocked"
    assert "cancelled" in records[task_id]["snapshot"]["blocked_reason"]
    unreadable_cases = {"unreadable", "ledger_error", "bad_before", "bad_after", "bad_only"}
    assert len(filed) == (0 if receipt_case in unreadable_cases else 1)
    if receipt_case in unreadable_cases:
        assert "unreadable" in records[task_id]["snapshot"]["blocked_reason"]


# ── Security question from the #1652 review: redelivery after cache eviction ──
#
# This settles the open security-review question on #1652. `_seen_created`
# evicts its oldest ids, and dispatch_task had no check for a detached run
# already in progress, so a `task.created` redelivered after eviction could
# start a second run alongside the first. The tests below drive the REAL
# dispatch_task: hold the first run open, fill the cache until its id is
# evicted, redeliver the event, and count harness spawns. Before the fix this
# observed two spawns; dispatch_task now keeps the ids of detached runs still
# in progress, logs and refuses a second run for one of them, and drops the id
# when the run ends (success, failure or cancellation) so a later legitimate
# retry is not blocked.


def _created_path_runs_real(monkeypatch, records, task_id, spawn):
    snap = records[task_id]["snapshot"]
    # A task the gate auto-executes on creation (low blast, high confidence).
    snap.update(status="pending", confidence=0.99, blocked_reason=None)
    monkeypatch.setattr(apis, "hydrate_snapshot", _no_hydrate)
    monkeypatch.setattr(apis, "DRY_RUN", False)
    monkeypatch.setattr(apis, "RUN_CONVERSATIONS", False)
    monkeypatch.setattr(apis, "RUN_EMAIL", False)
    monkeypatch.setattr(apis, "_created_seen", {})
    monkeypatch.setattr(apis, "_announced", {})
    monkeypatch.setattr(apis, "_detached_runs_in_progress", set())
    monkeypatch.setattr(apis, "_CREATED_SEEN_MAX", 4)
    monkeypatch.setattr(apis, "_spawn_harness_skill", spawn)
    return snap


async def _evict_from_created_cache(monkeypatch, task_id, notifier):
    real_dispatch = apis.dispatch_task

    async def no_dispatch(*args, **kwargs):
        return None

    monkeypatch.setattr(apis, "dispatch_task", no_dispatch)
    for i in range(apis._CREATED_SEEN_MAX):
        await apis.handle_event(
            _event("task", f"ent_filler_{i}", "created", {"title": "F"}), notifier
        )
    monkeypatch.setattr(apis, "dispatch_task", real_dispatch)
    assert task_id not in apis._created_seen, "cache did not evict the first id"


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_created_redelivered_after_eviction_starts_one_run(
    monkeypatch, release_store, caplog
):
    records, _brief_id, task_id = release_store
    _Success = _cicada_delivers_a_pr(monkeypatch, records)
    finish = asyncio.Event()
    spawns: list[str] = []

    async def held_spawn(*args, **kwargs):
        spawns.append(task_id)
        await finish.wait()
        return _Success()

    snap = _created_path_runs_real(monkeypatch, records, task_id, held_spawn)
    notifier = _Notifier()
    caplog.set_level(logging.INFO, logger=apis.log.name)
    try:
        await asyncio.wait_for(
            apis.handle_event(_event("task", task_id, "created", dict(snap)), notifier),
            timeout=RETURN_TIMEOUT,
        )
        await _settle()
        assert spawns == [task_id]
        assert snap["status"] == "executing"

        await _evict_from_created_cache(monkeypatch, task_id, notifier)
        # Neotoma redelivers the event; its snapshot now reads EXECUTING.
        await asyncio.wait_for(
            apis.handle_event(_event("task", task_id, "created", dict(snap)), notifier),
            timeout=RETURN_TIMEOUT,
        )
        await _settle()

        assert spawns == [task_id], "redelivery started a second run"
        assert any(
            "not starting a second run" in r.getMessage() for r in caplog.records
        )
    finally:
        finish.set()
        await _drain_background()
    assert task_id not in apis._detached_runs_in_progress


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["failure", "cancellation"])
async def test_in_progress_id_cleared_when_run_ends_so_retry_runs(
    monkeypatch, release_store, ending
):
    records, _brief_id, task_id = release_store
    _Success = _cicada_delivers_a_pr(monkeypatch, records)
    started = asyncio.Event()
    finish = asyncio.Event()
    spawns: list[str] = []

    async def spawn(*args, **kwargs):
        spawns.append(task_id)
        if len(spawns) == 1:
            started.set()
            await finish.wait()
            if ending == "failure":
                raise RuntimeError("harness exploded")
        return _Success()

    snap = _created_path_runs_real(monkeypatch, records, task_id, spawn)
    notifier = _Notifier()

    class _Job:
        def finished(self, message):
            return None

        def failed(self, message):
            return None

    monkeypatch.setattr(apis._activity, "started", lambda message: _Job())
    try:
        await asyncio.wait_for(
            apis.handle_event(_event("task", task_id, "created", dict(snap)), notifier),
            timeout=RETURN_TIMEOUT,
        )
        await asyncio.wait_for(started.wait(), timeout=RETURN_TIMEOUT)
        assert task_id in apis._detached_runs_in_progress

        (run,) = [
            t for t in apis._background_dispatch_tasks if task_id in t.get_name()
        ]
        if ending == "cancellation":
            run.cancel()
        else:
            finish.set()
        await asyncio.gather(run, return_exceptions=True)
        await _settle()
        assert task_id not in apis._detached_runs_in_progress

        # A later legitimate retry of the same task is not blocked.
        snap.update(status="pending", blocked_reason=None)
        await _evict_from_created_cache(monkeypatch, task_id, notifier)
        await asyncio.wait_for(
            apis.handle_event(_event("task", task_id, "created", dict(snap)), notifier),
            timeout=RETURN_TIMEOUT,
        )
        await _settle()
        assert spawns == [task_id, task_id]
    finally:
        finish.set()
        await _drain_background()
