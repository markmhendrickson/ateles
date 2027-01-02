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


def test_unreadable_ledger_before_spawn_leaves_no_executing_task_or_run(held, monkeypatch):
    _, path, writes, spawns, store = held
    path.write_text("{not json")
    notifier = _Notifier()

    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier,
                                   gate_override=True, release_key="ent_cp_1"))

    assert spawns == []
    assert store["status"] == "blocked"
    assert "could not be read" in store["blocked_reason"]
    assert "unknown until the ledger reads" in store["blocked_reason"]
    assert all(value != "executing" for _, field, value, _ in writes if field == "status")
    assert notifier.sent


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


# ── 3. Partial outcomes of the two writes (PR review, arch round 1) ──────────
#
# RED before the fix: with no version back from the status write the reason
# was never written; a failed or conflicting reason write was ignored. Each
# left the task BLOCKED with no reason, behind a checkpoint that cannot replay.


def _wrap_writes(monkeypatch, outcome):
    """Route each write through ``outcome(field, n, real)``, where ``n`` counts
    writes of that field and ``real`` performs the versioned store write."""
    real = apis.set_task_field_if_version
    counts: dict = {}

    def _write(entity_id, field, value, **kwargs):
        counts[field] = counts.get(field, 0) + 1
        return outcome(field, counts[field], lambda: real(entity_id, field, value, **kwargs))

    monkeypatch.setattr(apis, "set_task_field_if_version", _write)


def _dispatch(notifier):
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))


def test_a_status_write_with_no_version_still_writes_the_reason(held, monkeypatch):
    ledger, _, _, _, store = held
    _other_tasks_live_run(ledger)

    def outcome(field, n, real):
        done = real()
        return _FieldWrite(True, version=None) if field == "status" else done

    _wrap_writes(monkeypatch, outcome)
    notifier = _Notifier()
    _dispatch(notifier)
    assert store["status"] == "blocked"
    assert "approved release not started" in store["blocked_reason"]
    assert "Reconcile" not in notifier.sent[-1][0][0]


def test_no_version_and_a_task_that_moved_on_is_not_overwritten(held, monkeypatch):
    ledger, _, writes, _, store = held
    _other_tasks_live_run(ledger)

    def outcome(field, n, real):
        real()
        if field == "status":  # someone finishes the task right after our write
            store.update(status="done", version=store["version"] + 1)
            return _FieldWrite(True, version=None)
        raise AssertionError("the reason was written over a newer state")

    _wrap_writes(monkeypatch, outcome)
    notifier = _Notifier()
    _dispatch(notifier)
    assert store["status"] == "done" and store["blocked_reason"] == ""
    message = notifier.sent[-1][0][0]
    assert "reads status 'done'" in message and "blocked_reason 'unset'" in message


def test_a_failed_reason_write_is_retried(held, monkeypatch):
    ledger, _, _, _, store = held
    _other_tasks_live_run(ledger)

    def outcome(field, n, real):
        if field == "blocked_reason" and n == 1:
            return _FieldWrite(False)  # transport failure: nothing written
        return real()

    _wrap_writes(monkeypatch, outcome)
    notifier = _Notifier()
    _dispatch(notifier)
    assert store["status"] == "blocked"
    assert "approved release not started" in store["blocked_reason"]
    assert "Reconcile" not in notifier.sent[-1][0][0]


def test_a_reason_write_that_keeps_failing_reports_the_persisted_state(held, monkeypatch):
    ledger, _, _, _, store = held
    _other_tasks_live_run(ledger)
    attempts = []

    def outcome(field, n, real):
        if field == "blocked_reason":
            attempts.append(n)
            return _FieldWrite(False)
        return real()

    _wrap_writes(monkeypatch, outcome)
    notifier = _Notifier()
    _dispatch(notifier)
    assert attempts == list(range(1, apis._HOLD_WRITE_ATTEMPTS + 1))
    assert store["status"] == "blocked" and store["blocked_reason"] == ""
    message = notifier.sent[-1][0][0]
    assert "reads status 'blocked'" in message and "blocked_reason 'unset'" in message
    assert "Reconcile" in message


def test_a_conflicting_reason_write_is_rewritten_against_the_fresh_version(held, monkeypatch):
    ledger, _, _, _, store = held
    _other_tasks_live_run(ledger)

    def outcome(field, n, real):
        if field == "blocked_reason" and n == 1:
            store["version"] += 1  # an unrelated edit; still blocked, reason unchanged
        return real()

    _wrap_writes(monkeypatch, outcome)
    notifier = _Notifier()
    _dispatch(notifier)
    assert store["status"] == "blocked"
    assert "approved release not started" in store["blocked_reason"]
    assert "Reconcile" not in notifier.sent[-1][0][0]


def test_a_conflict_from_a_newer_reason_is_not_overwritten(held, monkeypatch):
    ledger, _, _, _, store = held
    _other_tasks_live_run(ledger)

    def outcome(field, n, real):
        if field == "blocked_reason":
            if n > 1:
                raise AssertionError("the reason was written over a newer one")
            store.update(blocked_reason="operator: holding", version=store["version"] + 1)
        return real()

    _wrap_writes(monkeypatch, outcome)
    notifier = _Notifier()
    _dispatch(notifier)
    assert store["blocked_reason"] == "operator: holding"
    assert "blocked_reason 'operator: holding'" in notifier.sent[-1][0][0]


# ── 4. Ledger reads on the refused-release path fail closed (review, round 4) ─
#
# Every read between the consumed checkpoint and the hold returns unknown
# instead of raising. What these looked like RED, before the fix:
#   test_a_receipt_with_a_malformed_field_still_holds_the_release[run_id-value0]
#       TypeError: unhashable type: 'list' (escaped dispatch_task; writes == [])
#   test_a_receipt_with_a_malformed_field_is_unknown_to_the_hold[task_id-5]
#       AssertionError: the reason claimed no Fly delivery was reserved
#   test_a_raising_ledger_read_still_holds_the_release
#       RuntimeError escaped dispatch_task; writes == []

import json  # noqa: E402


def _set_receipt_field(path, field, value):
    doc = json.loads(path.read_text())
    receipt = doc["deliveries"][f"{REPO}#12"]
    receipt[field] = value
    path.write_text(json.dumps(doc))


def _assert_held_as_unknown(writes, spawns, store, notifier):
    assert spawns == []
    assert _status_writes(writes) == [(TASK, apis.TaskStatus.BLOCKED.value)]
    reason = store["blocked_reason"]
    assert store["status"] == "blocked" and "approved release not started" in reason
    assert "unknown until the ledger reads" in reason
    assert "no Fly delivery was reserved" not in reason
    assert notifier.sent and reason in notifier.sent[-1][0][0]


@pytest.mark.parametrize("field,value", [("run_id", ["r1"]), ("run_id", {"r": 1})])
def test_a_receipt_with_a_malformed_field_still_holds_the_release(held, field, value):
    """A settled receipt whose ``run_id`` is not a string and cannot be looked
    up: the ledger accepts it, and the release is still held, with nothing
    launched."""
    ledger, path, writes, spawns, store = held
    _other_tasks_live_run(ledger)
    _set_receipt_field(path, "status", "delivered")
    _set_receipt_field(path, field, value)
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    _assert_held_as_unknown(writes, spawns, store, notifier)


@pytest.mark.parametrize("field,value", [
    ("task_id", 5), ("task_id", True), ("task_id", ["ent_other"]), ("task_id", {"id": "x"}),
    ("run_id", 5), ("run_id", ["r1"]),
])
def test_a_receipt_with_a_malformed_field_is_unknown_to_the_hold(held, field, value):
    """A live receipt with a non-string field is unknown to the hold helper: the
    reason does not claim that nothing was reserved for this task."""
    ledger, path, writes, spawns, store = held
    _other_tasks_live_run(ledger)
    _set_receipt_field(path, field, value)
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    _assert_held_as_unknown(writes, spawns, store, notifier)


def test_a_raising_ledger_read_still_holds_the_release(held, monkeypatch):
    """A ledger read that raises anything (not only the ledger's own error) is
    unknown on every read of this path."""
    _, _, writes, spawns, store = held

    class _Broken:
        def snapshot(self):
            raise RuntimeError("ledger read failed")

    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: _Broken())
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    _assert_held_as_unknown(writes, spawns, store, notifier)
    assert "could not be read" in store["blocked_reason"]


@pytest.mark.parametrize("snapshot", [None, [], {"deliveries": [], "in_flight": {}},
                                      {"deliveries": {}, "in_flight": []}])
def test_a_malformed_ledger_document_is_unknown_to_the_hold(monkeypatch, snapshot):
    class _Odd:
        def snapshot(self):
            return snapshot

    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: _Odd())
    assert apis._fly_live_receipt_names_task(TASK) is None


def test_a_raising_receipt_read_in_the_hold_still_writes_it(held, monkeypatch):
    ledger, _, writes, spawns, store = held
    _other_tasks_live_run(ledger)

    def _raise(entity_id):
        raise KeyError("in_flight")

    monkeypatch.setattr(apis, "_read_live_receipt_names_task", _raise)
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    _assert_held_as_unknown(writes, spawns, store, notifier)


def test_a_raising_key_derivation_still_holds_the_release(held, monkeypatch):
    _, _, writes, spawns, store = held

    def _raise(snapshot, entity_id):
        raise ValueError("bad placement")

    monkeypatch.setattr(apis, "_fly_receipt_key", _raise)
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    assert spawns == []
    assert _status_writes(writes) == [(TASK, apis.TaskStatus.BLOCKED.value)]
    assert "could not be read" in store["blocked_reason"]


def test_a_raising_owner_lookup_still_holds_the_release(held, monkeypatch):
    ledger, _, writes, spawns, store = held
    _other_tasks_live_run(ledger)

    def _raise(snapshot, entity_id):
        raise TypeError("claim registry")

    monkeypatch.setattr(apis, "_fly_run_held_by_other_task", _raise)
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Notifier(), gate_override=True))
    assert spawns == []
    assert _status_writes(writes) == [(TASK, apis.TaskStatus.BLOCKED.value)]
    assert "whose run it is is uncertain" in store["blocked_reason"]


def test_a_raising_hold_write_is_noticed_not_raised(held, monkeypatch):
    ledger, _, writes, spawns, _ = held
    _other_tasks_live_run(ledger)

    def _raise(*args, **kwargs):
        raise AttributeError("status")

    monkeypatch.setattr(apis, "_write_refused_release_hold", _raise)
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    assert spawns == [] and writes == []
    sent = notifier.sent[-1][0][0]
    assert "approved release not started" in sent and "Writing the BLOCKED hold failed" in sent


def test_a_raising_notice_after_a_failed_hold_does_not_escape(held, monkeypatch):
    ledger, _, _, spawns, _ = held
    _other_tasks_live_run(ledger)

    class _Dead(_Notifier):
        def send(self, *args, **kwargs):
            raise OSError("notifier down")

    monkeypatch.setattr(apis, "_write_refused_release_hold",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Dead(), gate_override=True))
    assert spawns == []


@pytest.mark.parametrize("status", [5, ["awaiting_approval"], {"s": 1}])
def test_an_unreadable_task_status_on_release_is_noticed_not_raised(held, status):
    ledger, _, writes, spawns, _ = held
    _other_tasks_live_run(ledger)
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(status=status), "approved", notifier,
                                   gate_override=True))
    assert spawns == [] and writes == []
    sent = notifier.sent[-1][0][0]
    assert "ownership unknown" in sent and "status is unreadable" in sent
