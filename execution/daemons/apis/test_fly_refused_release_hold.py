"""An approved release refused by the Fly in-flight check does not strand its task.

Seen on 16 December 2026: after the dispatcher refused an approved release
because a Fly run was in flight on the task's delivery key, the task stayed
``awaiting_approval`` behind an approved, consumed checkpoint, with nothing on
it saying why and nothing that would ever release it again.

What this looked like RED, before the fix:

    test_refused_approved_release_is_blocked_with_why_and_retry
        AssertionError: no BLOCKED write (writes == [])

Run: pytest execution/daemons/apis/test_fly_refused_release_hold.py -q
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import apis  # noqa: E402
import fly_runner  # noqa: E402
from lib.daemon_runtime.task_lifecycle import FieldWrite as _FieldWrite  # noqa: E402

REPO = "markmhendrickson/ateles"


# ── 1. A refused approved release leaves a retryable, explained state ───────

TASK = "ent_task_held"


class _Notifier:
    def __init__(self):
        self.sent = []

    def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))

    def clear_dedupe(self, key):
        pass


@pytest.fixture
def held(tmp_path, monkeypatch):
    """A versioned task store: every field write is conditional on its version,
    as Neotoma's ``/correct`` with ``expected_version`` is."""
    path = tmp_path / "ledger.json"
    monkeypatch.setenv("APIS_FLY_LEDGER_FILE", str(path))
    writes: list = []
    spawns: list = []
    store: dict = {"status": "awaiting_approval", "blocked_reason": "", "version": 1}

    def _write_if_version(entity_id, field, value, *, expected_version, handler, key_suffix=""):
        if expected_version != f"v{store['version']}":
            return _FieldWrite(False, conflict=True)
        writes.append((entity_id, field, value, key_suffix))
        store[field] = value
        store["version"] += 1
        return _FieldWrite(True, version=f"v{store['version']}")

    def _unconditional(*args, **kwargs):
        raise AssertionError("an unconditional status write: it can overwrite a task that moved on")

    async def _spawn(*args, **kwargs):
        spawns.append((args, kwargs))

    monkeypatch.setattr(apis, "set_task_field_if_version", _write_if_version)
    monkeypatch.setattr(apis, "set_task_status", _unconditional)
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version",
                        lambda eid: (dict(store), f"v{store['version']}"))
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda eid: dict(store))
    monkeypatch.setattr(apis, "_spawn_harness_skill", _spawn)
    monkeypatch.setattr(apis, "run_skill", _spawn)
    return fly_runner.FlyLedger(path), path, writes, spawns, store


def _task(**extra) -> dict:
    return {"title": "t", "status": "awaiting_approval", "repo": REPO, "issue_number": 12, **extra}


def _other_tasks_live_run(ledger) -> None:
    assert ledger.reserve_delivery(f"{REPO}#12", {
        "status": "launching", "branch": "b", "run_id": "", "token": "x",
        "task_id": "ent_other"})


def _status_writes(writes):
    return [(e, v) for e, f, v, _ in writes if f == "status"]


def test_refused_approved_release_is_blocked_with_why_and_retry(held):
    ledger, _, writes, spawns, store = held
    _other_tasks_live_run(ledger)
    before = ledger.delivery_receipts()
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    assert spawns == []
    assert [(e, f) for e, f, _, _ in writes] == [(TASK, "status"), (TASK, "blocked_reason")]
    assert writes[0][2] == apis.TaskStatus.BLOCKED.value
    reason = writes[1][2]
    assert "approved release not started" in reason and "Fly run is in flight" in reason
    assert "reissue_held_checkpoints.py --task " + TASK in reason
    assert "no Fly delivery was reserved" in reason
    assert writes[0][3] == "approved-fly-refused"
    assert store["status"] == "blocked" and store["blocked_reason"] == reason
    # No second delivery: the ledger is exactly as it was.
    assert ledger.delivery_receipts() == before
    assert notifier.sent and "could not be read back" not in notifier.sent[0][0][0]


def test_a_failed_read_back_is_reported(held, monkeypatch):
    ledger, _, writes, _, _ = held
    _other_tasks_live_run(ledger)
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda eid: {"status": "awaiting_approval"})
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    assert writes and "could not be read back" in notifier.sent[0][0][0]


def test_unreadable_ledger_on_approved_release_is_blocked(held):
    _, path, writes, spawns, _ = held
    path.write_text("{not json")
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Notifier(), gate_override=True))
    assert spawns == []
    assert _status_writes(writes) == [(TASK, apis.TaskStatus.BLOCKED.value)]
    reason = writes[1][2]
    assert "could not be read" in reason and "unknown until the ledger reads" in reason
    assert "no Fly delivery was reserved" not in reason


def test_each_release_writes_its_own_refusal(held):
    ledger, _, writes, _, store = held
    _other_tasks_live_run(ledger)
    for checkpoint in ("ent_cp_1", "ent_cp_2"):
        store["status"] = "awaiting_approval"  # re-held between the two releases
        asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Notifier(),
                                       gate_override=True, release_key=checkpoint))
    assert [w[3] for w in writes if w[1] == "status"] == [
        "approved-ent_cp_1-fly-refused", "approved-ent_cp_2-fly-refused"]


def test_the_tasks_own_live_run_is_left_untouched(held):
    ledger, _, writes, spawns, _ = held
    assert ledger.reserve_delivery(f"{REPO}#12", {
        "status": "launching", "branch": "b", "run_id": "", "token": "x", "task_id": TASK})
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Notifier(), gate_override=True))
    assert writes == [] and spawns == []


def test_a_task_not_held_is_left_untouched(held):
    ledger, _, writes, spawns, store = held
    _other_tasks_live_run(ledger)
    store["status"] = "executing"
    asyncio.run(apis.dispatch_task(TASK, _task(status="executing"), "approved", _Notifier(),
                                   gate_override=True))
    assert writes == [] and spawns == []


def test_a_refusal_without_an_approval_writes_nothing(held):
    ledger, _, writes, spawns, _ = held
    _other_tasks_live_run(ledger)
    asyncio.run(apis.dispatch_task(TASK, _task(status="pending"), "reconcile", _Notifier()))
    assert writes == [] and spawns == []


# ── 2. Interleavings around the refused release (PR review, round 1) ─────────

@pytest.mark.parametrize("moved_to", ["done", "executing"])
def test_a_task_that_moves_on_after_the_snapshot_is_not_overwritten(held, monkeypatch, moved_to):
    """The dispatcher's snapshot reads awaiting_approval, but the task finished
    (or started) before the hold is written. RED before the fix: the helper
    checked only the snapshot it was handed and wrote BLOCKED unconditionally
    over ``done``/``executing``."""
    ledger, _, writes, spawns, store = held
    _other_tasks_live_run(ledger)
    store.update(status=moved_to, version=store["version"] + 1)
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    assert writes == [] and spawns == []
    assert store["status"] == moved_to


def test_a_task_that_moves_on_between_the_read_and_the_write_is_not_overwritten(held, monkeypatch):
    """The re-read still says awaiting_approval, then the task finishes before
    the write lands: the version-conditioned write is refused and nothing is
    written over ``done``."""
    ledger, _, writes, _, store = held
    _other_tasks_live_run(ledger)

    def _read_then_finish(eid):
        seen = (dict(store), f"v{store['version']}")
        if store["status"] == "awaiting_approval":
            store.update(status="done", version=store["version"] + 1)
        return seen

    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", _read_then_finish)
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Notifier(), gate_override=True))
    assert writes == []
    assert store["status"] == "done"


def test_an_unrelated_edit_under_the_write_is_retried(held, monkeypatch):
    """A conflict from an edit that left the task held is re-read and written."""
    ledger, _, writes, _, store = held
    _other_tasks_live_run(ledger)
    calls = []

    def _read_then_touch(eid):
        seen = (dict(store), f"v{store['version']}")
        calls.append(1)
        if len(calls) == 1:
            store["version"] += 1  # e.g. a note added; still awaiting_approval
        return seen

    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", _read_then_touch)
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Notifier(), gate_override=True))
    assert store["status"] == "blocked"
    assert writes[0][3] == "approved-fly-refused-retry1"


def test_an_unreadable_task_is_reported_not_written(held, monkeypatch):
    ledger, _, writes, _, _ = held
    _other_tasks_live_run(ledger)
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", lambda eid: (None, None))
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    assert writes == []
    assert "did not land" in notifier.sent[0][0][0]


def test_a_run_that_settles_after_the_refusal_still_leaves_a_retryable_hold(held, monkeypatch):
    """The in-flight run settles between the refusal check and the hold. RED
    before the fix: the helper recomputed the reason, found none, wrote nothing,
    and the task stayed awaiting_approval behind its consumed checkpoint."""
    ledger, path, writes, spawns, store = held
    _other_tasks_live_run(ledger)
    before = ledger.delivery_receipts()
    real = apis._fly_run_state
    calls = []

    def _settles_after_first_check(snapshot, entity_id):
        calls.append(1)
        if len(calls) > 1:
            return False, None  # the other task's run has settled
        return real(snapshot, entity_id)

    monkeypatch.setattr(apis, "_fly_run_state", _settles_after_first_check)
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Notifier(), gate_override=True))
    assert spawns == []
    assert store["status"] == "blocked"
    assert "Fly run is in flight" in store["blocked_reason"]
    assert ledger.delivery_receipts() == before
