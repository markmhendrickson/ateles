"""
test_noowner_escalation.py — the no-owner escalation path, through dispatch_task.

Driven through the REAL entrypoint rather than the ledger's helpers. The guard
being tested here is precisely the kind that a unit test of the helper would
pass while the wired-up path still escalated: `snapshot_hydrated` has to be
threaded from the SSE handler all the way into the `skill is None` branch, and
only an end-to-end call proves that.

The measured defect (2026-09-01, apis.log): 123 escalations from 35 distinct
tasks; 218 `task.created` events for those 35; and
ent_c192afd8760fd9f3fbd3c08c — which has a title, a description and five tags —
escalated three times, its real tags logged at 16:22:05 and `tags=[]` at
16:25:25 straight after a 502 on the hydration GET.
"""

from __future__ import annotations

import asyncio
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import apis  # noqa: E402
from lib.daemon_runtime.task_lifecycle import FieldWrite  # noqa: E402
from lib.notify import Notifier  # noqa: E402
from unroutable_ledger import UnroutableLedger  # noqa: E402

_REAL_STATUS_REREAD = apis._task_status_still
_REAL_FETCH = apis.fetch_task_snapshot


def _versioned_reread(eid):
    """The no-owner block's re-read with a version: the test's re-read, if set."""
    fetch = apis.fetch_task_snapshot
    return (fetch(eid) if fetch is not _REAL_FETCH else {"status": "pending"}), "v1"


def _versioned_write(eid, field, value, *, expected_version, handler, key_suffix=""):
    """Route the conditional status write through the test's `set_task_status`."""
    if field == "status":
        ok = apis.set_task_status(eid, apis.TaskStatus(value), handler=handler)
        return FieldWrite(bool(ok), version="v2" if ok else None)
    return FieldWrite(True, version="v3")


class _Notifier:
    """Captures sends so the test can count PAGES, not log lines."""

    def __init__(self):
        self.sent: list[str] = []
        self.details: list[tuple] = []
        self.dedupe_keys: set[str] = set()

    def send(self, message, priority=None, handler=None, **kwargs):
        key = kwargs.get("dedupe_key")
        if key in self.dedupe_keys and key is not None:
            return False
        if key is not None:
            self.dedupe_keys.add(key)
        self.sent.append(message)
        self.details.append((priority, key))
        return True

    def clear_dedupe(self, key):
        pass


@pytest.fixture(autouse=True)
def _isolated_ledger(monkeypatch, tmp_path):
    """Every test gets its own on-disk ledger — never the operator's real one."""
    monkeypatch.setattr(apis, "_unroutable", UnroutableLedger(path=tmp_path / "l.json"))
    monkeypatch.setattr(apis, "_created_seen", {})


@pytest.fixture(autouse=True)
def _no_neotoma_writes(monkeypatch):
    """dispatch_task writes task status; keep that off the network."""
    monkeypatch.setattr(apis, "set_task_status", lambda *a, **k: True)
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", _versioned_reread)
    monkeypatch.setattr(apis, "set_task_field_if_version", _versioned_write)


def _dispatch(entity_id, snapshot, notifier, hydrated=True):
    asyncio.run(
        apis.dispatch_task(
            entity_id, snapshot, trigger="created",
            notifier=notifier, snapshot_hydrated=hydrated,
        )
    )


# ── the hydration guard ──────────────────────────────────────────────────────


def test_unhydrated_snapshot_does_not_escalate():
    """A failed read must never be reported as 'this task has no owner'."""
    n = _Notifier()
    _dispatch("ent_c192afd8760fd9f3fbd3c08c", {}, n, hydrated=False)
    assert n.sent == [], f"escalated on an unread snapshot: {n.sent}"


def test_unhydrated_snapshot_does_not_mark_the_task_blocked(monkeypatch):
    """Blocking on a failed read would strand a routable task for the operator."""
    calls: list = []
    monkeypatch.setattr(apis, "set_task_status", lambda *a, **k: calls.append(a))
    _dispatch("ent_x", {}, _Notifier(), hydrated=False)
    assert calls == []


def test_genuinely_unroutable_task_still_escalates():
    """The guard must not become a blanket silence — read OK, no owner, page."""
    n = _Notifier()
    _dispatch("ent_x", {"title": "Something with no domain words", "tags": []}, n)
    assert len(n.sent) == 1
    assert "unroutable" in n.sent[0]
    assert "ent_x" in n.sent[0]
    assert n.details[0][0] == apis.Priority.BLOCKER


def test_done_task_without_owner_after_restart_raises_nothing(monkeypatch, tmp_path):
    n = _Notifier()
    monkeypatch.setattr(apis, "_resolve_skill",
                        lambda *a, **k: pytest.fail("finished task reached routing"))
    writes = []
    monkeypatch.setattr(apis, "set_task_status", lambda *a, **k: writes.append((a, k)))
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: writes.append((a, k)))
    task = {"title": "Finished work", "status": "done", "tags": []}
    _dispatch("ent_finished", task, n)
    assert n.sent == [] and writes == []
    assert apis._unroutable._seen == {} and apis._unroutable._pending == {}
    monkeypatch.setattr(apis, "_unroutable", UnroutableLedger(path=tmp_path / "l.json"))
    monkeypatch.setattr(apis, "_created_seen", {})
    _dispatch("ent_finished", task, n)
    assert n.sent == [] and writes == []
    assert apis._unroutable._seen == {} and apis._unroutable._pending == {}
    assert apis._unroutable.drain(force=True) is None


def test_a_routable_task_is_never_escalated(monkeypatch):
    """Sanity: routing itself works. Regression guard on the tables."""
    monkeypatch.setattr(apis, "_activity", _FakeActivity())
    n = _Notifier()
    # Routes to cicada via the ops/engineering patterns.
    snapshot = {"title": "Fix the flaky CI pipeline", "tags": ["ops"]}
    with pytest.raises(_Stop):
        _dispatch("ent_ok", snapshot, n)
    assert not any("unroutable" in m for m in n.sent)


class _Stop(Exception):
    """Halts dispatch once routing has demonstrably succeeded."""


class _FakeActivity:
    def started(self, *a, **k):
        raise _Stop()


# ── dedup through the real dispatcher ────────────────────────────────────────


def test_same_task_escalates_once_across_redelivered_events():
    n = _Notifier()
    snapshot = {"title": "No owner here", "tags": []}
    for _ in range(6):  # the measured ~6.2x redelivery
        _dispatch("ent_dup", snapshot, n)
    assert len(n.sent) == 1, f"expected one page, got {len(n.sent)}: {n.sent}"


def test_measured_burst_collapses_from_123_pages_to_a_handful():
    """35 distinct tasks x ~6 redeliveries — the actual observed shape.

    The live defect produced 123 pages for this. Aggregation means the whole
    burst arrives as one opening report plus whatever the flush loop emits, and
    every task must still be NAMED — reduced volume, not reduced information.
    """
    n = _Notifier()
    for task in range(35):
        for _ in range(6):
            _dispatch(f"ent_{task}", {"title": f"task {task}", "tags": []}, n)
    # Whatever is still buffered is delivered by the periodic flush.
    tail = apis._unroutable.drain(force=True)
    if tail:
        n.sent.append(tail)

    assert len(n.sent) < 35, f"expected aggregation, got {len(n.sent)} pages"
    combined = "\n".join(n.sent)
    reported = set(re.findall(r"ent_\d+", combined))
    missing = {f"ent_{i}" for i in range(35)} - reported
    assert not missing, f"unroutable tasks went unreported: {sorted(missing)}"


def test_a_new_unroutable_task_is_still_reported():
    """Dedup must not swallow a genuinely NEW task — the #583/#636 failure."""
    n = _Notifier()
    for _ in range(5):
        _dispatch("ent_old", {"title": "old", "tags": []}, n)
    _dispatch("ent_brand_new", {"title": "brand new", "tags": []}, n)
    tail = apis._unroutable.drain(force=True)
    if tail:
        n.sent.append(tail)
    combined = "\n".join(n.sent)
    assert "ent_brand_new" in combined, "a new unroutable task went unreported"


def test_escalation_dedup_survives_a_restart(tmp_path, monkeypatch):
    """A restart must not re-page the operator about the standing backlog."""
    path = tmp_path / "ledger.json"
    snapshot = {"title": "No owner", "tags": []}

    monkeypatch.setattr(apis, "_unroutable", UnroutableLedger(path=path))
    n1 = _Notifier()
    _dispatch("ent_a", snapshot, n1)
    assert len(n1.sent) == 1

    # Restart: fresh ledger object, fresh created-seen set, same file.
    monkeypatch.setattr(apis, "_unroutable", UnroutableLedger(path=path))
    monkeypatch.setattr(apis, "_created_seen", {})
    n2 = _Notifier()
    _dispatch("ent_a", snapshot, n2)
    assert n2.sent == [], "re-paged the whole backlog after a restart"


# ── unreadable tasks must not silently vanish ────────────────────────────────
#
# The hydration guard defers instead of escalating. The reconciler sweep that
# would otherwise re-examine such a task is DEFAULT-OFF and is off in production
# today, so deferring without tracking would put the task on the floor.


def test_one_transient_read_failure_stays_quiet():
    n = _Notifier()
    _dispatch("ent_x", {}, n, hydrated=False)
    assert n.sent == []


def test_persistently_unreadable_task_is_eventually_reported():
    n = _Notifier()
    for _ in range(8):
        _dispatch("ent_stuck", {}, n, hydrated=False)
    combined = "\n".join(n.sent) + (apis._unroutable.drain_unreadable() or "")
    assert "ent_stuck" in combined, "a permanently unreadable task was never reported"
    assert "could NOT be read" in combined


def test_unreadable_report_is_not_an_unowned_escalation():
    """It must not claim the task has no owner — that is not known."""
    n = _Notifier()
    for _ in range(8):
        _dispatch("ent_stuck", {}, n, hydrated=False)
    combined = "\n".join(n.sent) + (apis._unroutable.drain_unreadable() or "")
    assert "unroutable — no owner" not in combined


def test_recovery_clears_the_unreadable_streak():
    """A task that becomes readable must not inherit its old failure streak."""
    n = _Notifier()
    for _ in range(4):
        _dispatch("ent_flaky", {}, n, hydrated=False)
    _dispatch("ent_flaky", {"title": "now readable", "tags": []}, n, hydrated=True)
    apis._created_seen.clear()
    for _ in range(3):
        _dispatch("ent_flaky", {}, n, hydrated=False)
    assert apis._unroutable.drain_unreadable() is None


def test_a_failed_first_event_does_not_claim_the_entity():
    """The idempotency key must only be claimed by an event we actually handled.

    Found by replaying the real trace: 14 of 37 tasks had their FIRST
    `task.created` fail hydration. Claiming the entity on that failure made every
    later, readable redelivery a no-op and dropped all 14 tasks silently.
    """
    n = _Notifier()
    # First delivery fails to hydrate…
    _dispatch("ent_late", {}, n, hydrated=False)
    assert n.sent == []
    # …the redelivery reads fine and MUST still be processed.
    _dispatch("ent_late", {"title": "readable now", "tags": []}, n, hydrated=True)
    combined = "\n".join(n.sent) + (apis._unroutable.drain(force=True) or "")
    assert "ent_late" in combined, "task dropped after a failed first event"


def test_handle_event_idempotency_only_claims_hydrated_events(monkeypatch):
    """Through handle_event itself — where the `_seen_created` guard actually lives."""
    from lib.daemon_runtime.sse_client import NeotomaEvent

    seen: list = []

    async def _fake_dispatch(entity_id, snapshot, trigger, notifier, **kw):
        seen.append((entity_id, kw.get("snapshot_hydrated")))

    monkeypatch.setattr(apis, "dispatch_task", _fake_dispatch)
    # hydrate_snapshot would hit the network; the events below carry their own state.
    async def _noop_hydrate(ev):
        return ev

    monkeypatch.setattr(apis, "hydrate_snapshot", _noop_hydrate)
    n = _Notifier()

    failed = NeotomaEvent(entity_type="task", entity_id="ent_z", action="created")
    failed.hydrated = False
    asyncio.run(apis.handle_event(failed, n))

    ok = NeotomaEvent(
        entity_type="task", entity_id="ent_z", action="created",
        snapshot={"title": "readable", "tags": []},
    )
    ok.hydrated = True
    asyncio.run(apis.handle_event(ok, n))

    assert ("ent_z", True) in seen, "the readable redelivery was skipped"

    # A second READABLE delivery is a true duplicate and must be collapsed.
    asyncio.run(apis.handle_event(ok, n))
    assert sum(1 for e, h in seen if e == "ent_z" and h) == 1


def test_unhydrated_redeliveries_do_not_repeat_the_created_notice(monkeypatch):
    """Loxia review: a task whose early deliveries all 502 emitted one
    'Task created: (untitled)' INFO page per redelivery, because the announce
    was gated on the dispatch claim, which an unhydrated event must not take."""
    from lib.daemon_runtime.sse_client import NeotomaEvent

    async def _noop_hydrate(ev):
        return ev

    async def _noop_dispatch(*a, **k):
        return None

    monkeypatch.setattr(apis, "hydrate_snapshot", _noop_hydrate)
    monkeypatch.setattr(apis, "dispatch_task", _noop_dispatch)
    monkeypatch.setattr(apis, "_announced", {})
    n = _Notifier()

    for _ in range(5):
        ev = NeotomaEvent(entity_type="task", entity_id="ent_502", action="created")
        ev.hydrated = False
        asyncio.run(apis.handle_event(ev, n))

    created = [m for m in n.sent if m.startswith("Task created")]
    assert len(created) == 1, f"announced {len(created)} times: {created}"


def test_unreadable_announce_is_upgraded_by_the_readable_copy(monkeypatch):
    """~38% of tasks (14 of 37 on the measured trace) had their first created
    event fail hydration. Announcing that copy and suppressing every later one
    would pin the operator to a permanent 'Task created: (untitled)'."""
    from lib.daemon_runtime.sse_client import NeotomaEvent

    async def _noop_hydrate(ev):
        return ev

    async def _noop_dispatch(*a, **k):
        return None

    monkeypatch.setattr(apis, "hydrate_snapshot", _noop_hydrate)
    monkeypatch.setattr(apis, "dispatch_task", _noop_dispatch)
    monkeypatch.setattr(apis, "_announced", {})
    n = _Notifier()

    for _ in range(4):  # unreadable deliveries
        ev = NeotomaEvent(entity_type="task", entity_id="ent_u", action="created")
        ev.hydrated = False
        asyncio.run(apis.handle_event(ev, n))

    ok = NeotomaEvent(
        entity_type="task", entity_id="ent_u", action="created",
        snapshot={"title": "The Real Title", "tags": []},
    )
    ok.hydrated = True
    asyncio.run(apis.handle_event(ok, n))

    created = [m for m in n.sent if m.startswith("Task created")]
    assert len(created) == 2, f"expected provisional + upgrade, got {created}"
    assert "The Real Title" in created[-1]


def test_a_readable_announce_is_final(monkeypatch):
    """No third notice: once the real title is announced, later copies are quiet."""
    from lib.daemon_runtime.sse_client import NeotomaEvent

    async def _noop_hydrate(ev):
        return ev

    async def _noop_dispatch(*a, **k):
        return None

    monkeypatch.setattr(apis, "hydrate_snapshot", _noop_hydrate)
    monkeypatch.setattr(apis, "dispatch_task", _noop_dispatch)
    monkeypatch.setattr(apis, "_announced", {})
    monkeypatch.setattr(apis, "_created_seen", {})
    n = _Notifier()

    for _ in range(4):
        ev = NeotomaEvent(
            entity_type="task", entity_id="ent_r", action="created",
            snapshot={"title": "Title", "tags": []},
        )
        ev.hydrated = True
        asyncio.run(apis.handle_event(ev, n))
        apis._created_seen.clear()   # isolate the announce from the dispatch claim

    created = [m for m in n.sent if m.startswith("Task created")]
    assert len(created) == 1, f"announced {len(created)} times: {created}"


# ── unmapped tags must not suppress inference (ateles#702, defect b) ──────────
#
# `dispatch_task` used to call _infer_tags_from_text ONLY when the snapshot's
# tags were empty, so tags that were PRESENT but unmapped suppressed inference
# entirely and sent a well-formed task straight to BLOCKED. Driven through the
# real entrypoint: the bug lives in dispatch_task's control flow, not in the
# routing table, so a unit test of resolve_skill would pass while this failed.


def test_unmapped_tags_do_not_block_a_routable_task(monkeypatch):
    """The plan's own step-1 task: five bookkeeping tags, none of them a route.

    action_type=fix, confidence=0.9, a real title — and it blocked, because
    ['apis','swarm','gates','observability','ateles-682'] is not empty. Having
    tags was strictly worse than having none.
    """
    monkeypatch.setattr(apis, "_activity", _FakeActivity())
    n = _Notifier()
    snapshot = {
        "title": "Make swarm dispatch gates observable",
        "tags": ["apis", "swarm", "gates", "observability", "ateles-682"],
        "action_type": "fix",
        "confidence": 0.9,
    }
    with pytest.raises(_Stop):
        _dispatch("ent_step1", snapshot, n)
    assert not any("unroutable" in m for m in n.sent), n.sent


def test_a_routable_stored_tag_still_wins_over_inference(monkeypatch):
    """Inference AUGMENTS; it must not displace an explicit routable tag.

    A task tagged `health` whose text is full of payment words must still reach
    gorilla — otherwise the fix would trade one misroute for another.
    """
    routed: list[str] = []

    class _Capture:
        def started(self, msg, *a, **k):
            routed.append(msg)
            raise _Stop()

    monkeypatch.setattr(apis, "_activity", _Capture())
    snapshot = {"title": "Pay the invoice for the gym", "tags": ["health"]}
    with pytest.raises(_Stop):
        _dispatch("ent_mix", snapshot, _Notifier())
    assert "gorilla" in routed[0], routed


def test_genuinely_unroutable_tags_still_escalate():
    """The fix must not become a blanket rescue — no route is still a page."""
    n = _Notifier()
    _dispatch(
        "ent_nope",
        {"title": "Water the plants on the terrace", "tags": ["misc", "someday"]},
        n,
    )
    assert len(n.sent) == 1
    assert "unroutable" in n.sent[0]


# ── human-owned tasks stay as filed, never spawn ────────────────────────────


def test_operator_assigned_task_is_not_spawned(monkeypatch):
    """The blast-radius case, through the dispatcher.

    An `operator`-assigned task whose text keyword-matches an agent used to be
    marked ROUTED and spawned. Its human-owned state must be preserved — and must not
    travel the unroutable BLOCKER path either, because it is not a defect.
    """
    statuses: list = []
    monkeypatch.setattr(
        apis, "set_task_status",
        lambda eid, status, **k: statuses.append((status, k.get("reason"))) or True,
    )
    spawned: list = []
    monkeypatch.setattr(
        apis, "_activity",
        type("A", (), {"started": lambda self, *a, **k: spawned.append(a)})(),
    )
    n = _Notifier()
    _dispatch(
        "ent_human",
        {"title": "operator-only: merge the PR and fix the auth path",
         "tags": ["engineering"], "assigned_to": "operator"},
        n,
    )
    assert spawned == [], f"an agent was spawned onto human-owned work: {spawned}"
    assert statuses == []
    assert not any("unroutable" in m for m in n.sent), n.sent


def test_unknown_assignee_escalates_instead_of_being_reassigned(monkeypatch):
    """A named owner nobody can spawn blocks visibly rather than being replaced."""
    spawned: list = []
    monkeypatch.setattr(
        apis, "_activity",
        type("A", (), {"started": lambda self, *a, **k: spawned.append(a)})(),
    )
    n = _Notifier()
    # `pavo` is a real roster agent that owns no domain. Before the fix the
    # finance tag sent this to monedula, the payment executor.
    _dispatch(
        "ent_pavo",
        {"title": "Reconcile the payment spreadsheet", "tags": ["finance"],
         "assigned_to": "pavo"},
        n,
    )
    assert spawned == [], f"reassigned to another agent: {spawned}"
    assert len(n.sent) == 1 and "unroutable" in n.sent[0], n.sent


# ── the no-owner block is two writes conditioned on the re-read's version ────


def _conditional_writes(monkeypatch, status_write, reason_write=None, readback=None):
    """Record each conditional write; answer status and reason as given.

    The first read is the pre-write re-read. Any later read is the read-back
    after a write that did not confirm, answered by ``readback``: a snapshot,
    or an exception instance to raise (the read failed).
    """
    writes = []
    reads = []

    def _write(eid, field, value, *, expected_version, handler, key_suffix=""):
        writes.append((field, value, expected_version))
        return status_write if field == "status" else reason_write

    def _read(eid):
        reads.append(eid)
        if len(reads) == 1:
            return {"status": "pending", "tags": []}, "v1"
        if isinstance(readback, Exception):
            raise readback
        if readback is None:
            return None, None
        return dict(readback), "v9"

    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", _read)
    monkeypatch.setattr(apis, "set_task_field_if_version", _write)
    return writes


def _alert(n, eid, expected="ownership unknown"):
    """The one alert for the task, and no other page about it."""
    about = [m for m in n.sent if eid in m]
    assert len(about) == 1 and expected in about[0], n.sent
    return about[0]


def _ledger_untouched():
    assert apis._unroutable._seen == {} and apis._unroutable._pending == {}


_REASON = "no route/owner (tags=[], assigned_to=None)"


_BAD_STORED_TAGS = ["not json", "7", '{"x": 1}', 7, True, ["a", 1]]
_GOOD_STORED_TAGS = [{}, {"tags": None}, {"tags": ""},
                     {"tags": []}, {"tags": '["a"]'}]


@pytest.mark.parametrize("tags", _BAD_STORED_TAGS)
def test_assigned_task_with_unreadable_tags_never_reaches_routing(monkeypatch, tags):
    writes = []
    monkeypatch.setattr(apis, "set_task_status", lambda *a, **k: writes.append((a, k)))
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: writes.append((a, k)))
    monkeypatch.setattr(apis, "_resolve_skill",
                        lambda *a, **k: pytest.fail("unreadable tags reached routing"))
    notifier = _Notifier()
    _dispatch("ent_bad_assigned_tags", {
        "title": "Neutral task", "status": "pending", "assigned_to": "cicada",
        "tags": tags,
    }, notifier)
    assert writes == []
    assert "the task's tags are unreadable" in _alert(notifier, "ent_bad_assigned_tags")
    _ledger_untouched()


@pytest.mark.parametrize("tag_fields", _GOOD_STORED_TAGS)
def test_assigned_task_with_readable_tags_reaches_routing(monkeypatch, tag_fields):
    class ReachedRouting(Exception):
        pass

    def routed(*args, **kwargs):
        raise ReachedRouting()

    monkeypatch.setattr(apis, "_resolve_skill", routed)
    with pytest.raises(ReachedRouting):
        _dispatch("ent_readable_assigned_tags", {
            "title": "Neutral task", "status": "pending", "assigned_to": "cicada",
            **tag_fields,
        }, _Notifier())


def test_failed_noowner_write_alerts_unknown_without_ledger(monkeypatch):
    """A failed status write: one 'ownership unknown' alert, no ledger entry, no reason write."""
    writes = _conditional_writes(
        monkeypatch, FieldWrite(False), readback={"status": "blocked", "blocked_reason": ""},
    )
    n = _Notifier()
    _dispatch("ent_failed_status", {"title": "Unknown work", "tags": []}, n)
    assert writes == [("status", "blocked", "v1")], "no reason write after an unconfirmed status"
    alert = _alert(n, "ent_failed_status")
    assert "status write failed" in alert
    assert "status is blocked; no blocked_reason recorded" in alert
    _ledger_untouched()


def test_conflicted_noowner_write_alerts_unknown_without_ledger(monkeypatch):
    """A version conflict on the status write: no reason write, unknown alert, no ledger."""
    writes = _conditional_writes(
        monkeypatch, FieldWrite(False, conflict=True),
        readback={"status": "in_progress", "blocked_reason": None},
    )
    n = _Notifier()
    _dispatch("ent_raced", {"title": "Unknown work", "tags": []}, n)
    assert writes == [("status", "blocked", "v1")]
    alert = _alert(n, "ent_raced")
    assert "status write conflicted" in alert
    assert "status is 'in_progress', not blocked" in alert
    _ledger_untouched()


def test_conflicted_reason_write_alerts_unknown_without_ledger(monkeypatch):
    """Reason write conflicted: describe the read-back, alert unknown, no ledger."""
    writes = _conditional_writes(
        monkeypatch, FieldWrite(True, version="v2"), FieldWrite(False, conflict=True),
        readback={"status": "pending", "blocked_reason": "waiting on vendor"},
    )
    n = _Notifier()
    _dispatch("ent_other_writer", {"title": "Unknown work", "tags": []}, n)
    assert [(f, v) for f, v, _ in writes] == [("status", "blocked"), ("blocked_reason", _REASON)]
    assert writes[1][2] == "v2", "the reason is conditioned on the status write's version"
    alert = _alert(n, "ent_other_writer")
    assert "reason write conflicted" in alert
    assert "blocked_reason was set by another writer ('waiting on vendor')" in alert
    _ledger_untouched()


@pytest.mark.parametrize("readback", [RuntimeError("502"), None],
                         ids=["read-raises", "read-empty"])
def test_unreadable_readback_alerts_unknown_without_ledger(monkeypatch, readback):
    """Write failed and the read-back failed or is missing: unknown, no state named, no ledger."""
    _conditional_writes(monkeypatch, FieldWrite(True, version="v2"), FieldWrite(False),
                        readback=readback)
    n = _Notifier()
    _dispatch("ent_unknown", {"title": "Unknown work", "tags": []}, n)
    alert = _alert(n, "ent_unknown")
    assert "reason write failed" in alert and "could not be read back" in alert
    assert "status is" not in alert
    _ledger_untouched()


@pytest.mark.parametrize("readback", [
    {"status": 7, "tags": []},
    {"status": ["blocked"], "tags": []},
    {"status": "blocked", "tags": [None]},
    {"status": "pending", "tags": [{}]},
    {"status": 0, "tags": []},
    {"status": False, "tags": []},
    {"status": [], "tags": []},
    {"status": {}, "tags": []},
    {"status": "blocked", "blocked_reason": 0, "tags": []},
    {"status": "blocked", "blocked_reason": False, "tags": []},
    {"status": "blocked", "blocked_reason": [], "tags": []},
], ids=["status-int", "status-list", "tags-null-element", "tags-dict-element",
        "status-zero", "status-false", "status-empty-list", "status-empty-dict",
        "reason-zero", "reason-false", "reason-empty-list"])
def test_malformed_readback_alerts_unknown_without_ledger(monkeypatch, readback):
    """A dict read-back with a non-string status or unreadable tags is unknown, never raised."""
    _conditional_writes(monkeypatch, FieldWrite(False), readback=readback)
    n = _Notifier()
    _dispatch("ent_malformed", {"title": "Unknown work", "tags": []}, n)
    alert = _alert(n, "ent_malformed")
    assert "could not be read back reliably" in alert
    assert "status is" not in alert
    _ledger_untouched()


@pytest.mark.parametrize("tags", [
    "not json", "7", '"a"', {"x": 1}, 7, True, ["a", 1], '{"x": 1}',
])
def test_unreadable_tags_in_readback_hide_unconfirmed_state(monkeypatch, tags):
    _conditional_writes(
        monkeypatch, FieldWrite(False),
        readback={"status": "pending", "blocked_reason": "", "tags": tags},
    )
    n = _Notifier()
    _dispatch("ent_nonlist_readback", {"title": "Unknown work", "tags": []}, n)
    alert = _alert(n, "ent_nonlist_readback")
    assert "could not be read back reliably" in alert
    assert "status is" not in alert
    _ledger_untouched()


def _unreadable_reread(monkeypatch, reread):
    """The pre-write versioned re-read answers ``reread``; record any write."""
    writes = []

    def _read(eid):
        if isinstance(reread, Exception):
            raise reread
        return reread

    def _write(eid, field, value, *, expected_version, handler, key_suffix=""):
        writes.append((field, value))
        return FieldWrite(True, version="v2")

    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", _read)
    monkeypatch.setattr(apis, "set_task_field_if_version", _write)
    return writes


@pytest.mark.parametrize("reread,why", [
    (RuntimeError("502"), "the re-read failed"),
    ((None, None), "the re-read failed"),
    (({"status": "pending", "tags": []}, None), "the re-read carried no version"),
    (({"status": "pending", "tags": []}, ""), "the re-read carried no version"),
    (({"status": 0, "tags": []}, "v1"), "the re-read's status is unreadable"),
    (({"status": False, "tags": []}, "v1"), "the re-read's status is unreadable"),
    (({"status": ["pending"], "tags": []}, "v1"), "the re-read's status is unreadable"),
    (({"status": "pending", "tags": [42]}, "v1"), "the re-read's tags are unreadable"),
    (({"status": "pending", "tags": [{}]}, "v1"), "the re-read's tags are unreadable"),
], ids=["raises", "empty", "no-version", "empty-version", "status-zero",
        "status-false", "status-list", "tags-int-element", "tags-dict-element"])
def test_unreadable_prewrite_reread_alerts_unknown_without_writes(monkeypatch, reread, why):
    """A refused no-owner block on an unreadable re-read is reported unknown, never silent."""
    writes = _unreadable_reread(monkeypatch, reread)
    n = _Notifier()
    _dispatch("ent_unread_pre", {"title": "Unknown work", "tags": []}, n)
    assert writes == [], "nothing is written on a re-read that could not be read"
    alert = _alert(n, "ent_unread_pre")
    assert "no-owner block not written" in alert and why in alert
    assert _REASON in alert
    _ledger_untouched()


@pytest.mark.parametrize("tags", [
    "not json", "7", '"a"', {"x": 1}, 7, True, ["a", 1], '{"x": 1}',
])
def test_unreadable_tags_only_on_reread_alert_without_writes(monkeypatch, tags):
    writes = _unreadable_reread(
        monkeypatch, ({"status": "pending", "tags": tags}, "v1"),
    )
    n = _Notifier()
    _dispatch("ent_bad_reread_tags", {"title": "Unknown work", "tags": []}, n)
    assert writes == []
    assert "the re-read's tags are unreadable" in _alert(n, "ent_bad_reread_tags")
    _ledger_untouched()


_BAD_TAG_ELEMENTS = [
    pytest.param(value, id=name)
    for name, value in (("dict", {"owner": "cicada"}), ("list", ["cicada"]),
                        ("int", 1), ("none", None))
]


@pytest.mark.parametrize("tag", _BAD_TAG_ELEMENTS)
def test_malformed_decision_tag_alerts_without_writes_or_ledger(monkeypatch, tag):
    writes = _unreadable_reread(monkeypatch, ({"status": "pending", "tags": []}, "v1"))
    n = _Notifier()
    _dispatch("ent_bad_tag", {"title": "Unknown work", "tags": [tag]}, n)
    assert writes == []
    assert "the task's tags are unreadable" in _alert(n, "ent_bad_tag")
    _ledger_untouched()


@pytest.mark.parametrize("status", [1, ["pending"], {"value": "pending"}],
                         ids=["int", "list", "dict"])
def test_malformed_decision_status_alerts_without_writes_or_ledger(monkeypatch, status):
    writes = _unreadable_reread(monkeypatch, ({"status": "pending", "tags": []}, "v1"))
    n = _Notifier()
    _dispatch("ent_bad_status", {"title": "Unknown work", "tags": [],
                                  "status": status}, n)
    assert writes == []
    assert "the task's status is unreadable" in _alert(n, "ent_bad_status")
    _ledger_untouched()


@pytest.mark.parametrize("tag", _BAD_TAG_ELEMENTS)
def test_malformed_reread_tag_alerts_without_writes_or_ledger(monkeypatch, tag):
    writes = _unreadable_reread(
        monkeypatch, ({"status": "pending", "tags": [tag]}, "v1"),
    )
    n = _Notifier()
    _dispatch("ent_bad_reread_tag", {"title": "Unknown work", "tags": []}, n)
    assert writes == []
    assert "the re-read's tags are unreadable" in _alert(n, "ent_bad_reread_tag")
    _ledger_untouched()


@pytest.mark.parametrize("tag", _BAD_TAG_ELEMENTS)
def test_malformed_readback_tag_reports_unknown_without_ledger(monkeypatch, tag):
    writes = _conditional_writes(
        monkeypatch, FieldWrite(False),
        readback={"status": "pending", "tags": [tag]},
    )
    n = _Notifier()
    _dispatch("ent_bad_readback_tag", {"title": "Unknown work", "tags": []}, n)
    assert [field for field, _value, _version in writes] == ["status"]
    assert "could not be read back reliably" in _alert(n, "ent_bad_readback_tag")
    _ledger_untouched()


# A reason, owner or assignee is present only as a string with visible text and
# absent only as None or "". Every other value is unreadable at each read site.
_MALFORMED_TEXT = [0, False, [], {}, "   ", ["cicada"], {"name": "cicada"}]
_MALFORMED_IDS = ["zero", "false", "empty-list", "empty-dict", "whitespace",
                  "list", "dict"]
_MALFORMED_CASES = [
    pytest.param(field, value, id=f"{field}-{vid}")
    for field in ("blocked_reason", "owner", "assigned_to")
    for value, vid in zip(_MALFORMED_TEXT, _MALFORMED_IDS)
]


@pytest.mark.parametrize("field,value", _MALFORMED_CASES)
def test_malformed_field_in_decision_snapshot_alerts_unknown_without_writes(
    monkeypatch, field, value,
):
    """Decision snapshot: a wrong-type field is not a hold or an absence; it is alerted."""
    writes = _unreadable_reread(monkeypatch, ({"status": "pending", "tags": []}, "v1"))
    n = _Notifier()
    _dispatch("ent_bad_snapshot", {"title": "Unknown work", "tags": [], field: value}, n)
    assert writes == [], "nothing is written on a snapshot that could not be read"
    alert = _alert(n, "ent_bad_snapshot")
    assert "no-owner block not written" in alert
    assert f"the task's {field} is unreadable" in alert
    _ledger_untouched()


@pytest.mark.parametrize("field,value", _MALFORMED_CASES)
def test_malformed_field_in_prewrite_reread_alerts_unknown_without_writes(
    monkeypatch, field, value,
):
    """Pre-write re-read: a wrong-type field is unreadable, alerted, nothing written."""
    writes = _unreadable_reread(
        monkeypatch, ({"status": "pending", "tags": [], field: value}, "v1"),
    )
    n = _Notifier()
    _dispatch("ent_bad_reread", {"title": "Unknown work", "tags": []}, n)
    assert writes == []
    alert = _alert(n, "ent_bad_reread")
    assert "no-owner block not written" in alert
    assert f"the re-read's {field} is unreadable" in alert
    _ledger_untouched()


@pytest.mark.parametrize("field,value", _MALFORMED_CASES)
def test_malformed_field_in_readback_alerts_unknown_without_ledger(monkeypatch, field, value):
    """Read-back: a wrong-type field shows nothing reliable; no status or reason is named."""
    _conditional_writes(monkeypatch, FieldWrite(False),
                        readback={"status": "blocked", "tags": [], field: value})
    n = _Notifier()
    _dispatch("ent_bad_readback", {"title": "Unknown work", "tags": []}, n)
    alert = _alert(n, "ent_bad_readback")
    assert "could not be read back reliably" in alert
    assert "status is" not in alert and "no blocked_reason recorded" not in alert
    _ledger_untouched()


def test_empty_string_fields_are_absent_and_the_block_is_written(monkeypatch):
    """An empty reason and owner are absence: the no-owner block still lands."""
    writes = _conditional_writes(
        monkeypatch, FieldWrite(True, version="v2"), FieldWrite(True, version="v3"),
    )
    n = _Notifier()
    _dispatch("ent_empty_fields", {"title": "Unknown work", "tags": [],
                                   "blocked_reason": "", "owner": ""}, n)
    assert [f for f, _v, _ in writes] == ["status", "blocked_reason"]
    assert not [m for m in n.sent if "ownership unknown" in m], n.sent


def test_readably_changed_prewrite_reread_is_left_as_filed_quietly(monkeypatch):
    """A readable re-read showing the task moved on is a known outcome: no alert, no write."""
    monkeypatch.setattr(apis, "_task_status_still", _REAL_STATUS_REREAD)
    writes = _unreadable_reread(monkeypatch, ({"status": "executing", "tags": []}, "v1"))
    n = _Notifier()
    _dispatch("ent_moved_on", {"title": "Unknown work", "tags": []}, n)
    assert writes == [] and not [m for m in n.sent if "ent_moved_on" in m], n.sent
    _ledger_untouched()


def test_confirmed_still_unowned_write_stages_ledger_entry(monkeypatch):
    """Both writes confirmed against a re-read showing no owner: the ledger lists it, untagged."""
    writes = _conditional_writes(
        monkeypatch, FieldWrite(True, version="v2"), FieldWrite(True, version="v3"),
    )
    n = _Notifier()
    _dispatch("ent_confirmed", {"title": "Unknown work", "tags": []}, n)
    assert [(f, v) for f, v, _ in writes] == [("status", "blocked"), ("blocked_reason", _REASON)]
    assert "ent_confirmed" in apis._unroutable._seen
    assert not [m for m in n.sent if "ownership unknown" in m], n.sent
    report = [m for m in n.sent if "unroutable" in m and "ent_confirmed" in m]
    assert len(report) == 1 and "Unknown work" in report[0], n.sent
    assert "unconfirmed" not in report[0] and "outcome unknown" not in report[0]


# ── session-owned tasks are left as filed (no route/owner is for ownerless work) ─


@pytest.fixture
def _world(monkeypatch):
    """Capture every edge a dispatch could touch: status writes, spawns, pages."""
    seen = {"statuses": [], "started": [], "spawns": []}
    monkeypatch.setattr(
        apis, "set_task_status",
        lambda eid, status, **k: seen["statuses"].append((status, k.get("reason"))) or True,
    )

    def _conditional(eid, field, value, *, expected_version, handler, key_suffix=""):
        # The no-owner block writes status, then its reason, each conditioned on
        # a version. Record them as one (status, reason) entry, the same shape
        # an unconditional `set_task_status(..., reason=...)` records.
        if field == "status":
            seen["statuses"].append((apis.TaskStatus(value), None))
            return FieldWrite(True, version="v2")
        if field == "blocked_reason" and seen["statuses"]:
            status, _ = seen["statuses"][-1]
            seen["statuses"][-1] = (status, value)
            return FieldWrite(True, version="v3")
        raise AssertionError(f"unexpected conditional write of {field!r} on {eid}")

    # Not every module that borrows this fixture also has the autouse stubs above.
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", _versioned_reread)
    monkeypatch.setattr(apis, "set_task_field_if_version", _conditional)
    monkeypatch.setattr(
        apis, "_activity",
        type("A", (), {"started": lambda self, *a, **k: seen["started"].append(a)
                       or (_ for _ in ()).throw(_Stop())})(),
    )

    async def _spawn(*a, **k):
        seen["spawns"].append(a)
        raise _Stop()

    monkeypatch.setattr(apis, "_spawn_harness_skill", _spawn)
    return seen


def _dispatch_with(snapshot, notifier, *, trigger="created", override=False):
    asyncio.run(
        apis.dispatch_task(
            "ent_s1", snapshot, trigger=trigger, notifier=notifier,
            gate_override=override, snapshot_hydrated=True,
        )
    )


def _left_as_filed(world, notifier):
    assert world["statuses"] == [], f"status written: {world['statuses']}"
    assert world["started"] == [] and world["spawns"] == [], world
    assert notifier.sent == [], f"paged: {notifier.sent}"
    assert apis._unroutable._seen == {} and apis._unroutable._pending == {}


def test_session_assignee_is_left_as_filed(_world):
    n = _Notifier()
    _dispatch_with({"title": "Billing follow-up", "assigned_to": "Codex session billing",
                    "tags": []}, n)
    _left_as_filed(_world, n)


def test_session_owner_is_left_as_filed_and_status_untouched(_world):
    n = _Notifier()
    snapshot = {"title": "Plan the review", "owner": "Codex street coordinator chat0a1b2c3d",
                "due_date": "2026-11-10", "action_type": "analysis", "tags": [],
                "status": "pending"}
    _dispatch_with(snapshot, n)
    _left_as_filed(_world, n)
    assert snapshot["status"] == "pending" and "blocked_reason" not in snapshot


@pytest.mark.parametrize(
    "owner",
    [
        "constara (Claude local_77de7679)",
        "Logik client lead \u2014 Claude Code (from 2026-11-12, under ateles inbox "
        "local_117abff0-4498-445c-858d-2c9da04b86a1); previously Codex 01a186bf",
    ],
)
def test_local_session_id_owner_with_no_assignee_is_left_as_filed(_world, owner):
    # Reproduces prod: these owners were written BLOCKED
    # "no route/owner (tags=[], assigned_to=None)" while a session ran them.
    n = _Notifier()
    snapshot = {"title": "Draft the launch post", "owner": owner, "tags": [],
                "status": "pending"}
    _dispatch_with(snapshot, n)
    _left_as_filed(_world, n)
    assert snapshot["status"] == "pending" and "blocked_reason" not in snapshot


def test_session_owner_with_guessable_words_is_not_gated_or_routed(_world):
    n = _Notifier()
    _dispatch_with({"title": "Reconcile the payments ledger", "body": "payments wage",
                    "owner": "ateles session", "action_type": "code", "tags": []}, n)
    _left_as_filed(_world, n)


def test_session_owner_beats_a_stored_routable_tag(_world):
    n = _Notifier()
    _dispatch_with({"title": "Fix the flaky CI pipeline", "tags": ["ops"],
                    "owner": "Codex session"}, n)
    _left_as_filed(_world, n)


def test_agent_assignee_with_session_owner_still_routes_to_the_agent(_world):
    with pytest.raises(_Stop):
        _dispatch_with({"title": "Tidy notes", "assigned_to": "cicada",
                        "owner": "Codex session", "tags": []}, _Notifier())
    assert _world["started"] and "cicada" in _world["started"][0][0]


def test_person_assignee_with_session_owner_is_still_human_owned(_world):
    n = _Notifier()
    _dispatch_with({"title": "Approve it", "assigned_to": "operator",
                    "owner": "Codex session", "tags": []}, n)
    assert _world["statuses"] == []
    assert _world["spawns"] == []


@pytest.mark.parametrize(
    "snapshot",
    [
        {"assigned_to": "Jane Doe"},
        {"assigned_to": "payments"},
        {"assigned_to": "root"},
        {"assigned_to": "operator confirms identity and assigns license; "
                        "Codex provisions and verifies"},
        {"owner": "meeting: acme"},
        {},
        # One marker word is not a session: a session verdict silences this page.
        {"assigned_to": "Claude Martin"},
        {"assigned_to": "Marcus Chat"},
        {"assigned_to": "Session Bank"},
        {"assigned_to": "Chat support vendor"},
        {"assigned_to": "Marketing coordinator"},
        {"assigned_to": "operator session notes"},
        {"owner": "Claude Martin"},
        {"owner": "Session Bank"},
        # Positive controls for the `local` marker: a word, not a session id.
        {"owner": "local clinic"},
        {"owner": "Claude local office"},
    ],
)
def test_other_owners_still_block_and_page(_world, snapshot):
    n = _Notifier()
    _dispatch_with({"title": "Something with no domain words", "tags": [], **snapshot}, n)
    assert [s for s, _r in _world["statuses"]] == [apis.TaskStatus.BLOCKED]
    assert "no route/owner" in _world["statuses"][0][1]
    assert len(n.sent) == 1 and "unroutable" in n.sent[0]
    assert _world["spawns"] == []


@pytest.mark.parametrize("status", ["todo", "TODO", " ToDo "])
def test_unowned_todo_uses_new_task_no_owner_path(_world, status):
    n = _Notifier()
    _dispatch_with({"title": "Something with no domain words", "status": status,
                    "tags": []}, n)
    assert [s for s, _r in _world["statuses"]] == [apis.TaskStatus.BLOCKED]
    assert len(n.sent) == 1 and "unroutable" in n.sent[0]


@pytest.mark.parametrize(
    "assignee",
    ["claude-theodore-lead", "codex-recordings-desk", "Claude finances lead",
     "Claude martin lead"],
)
def test_area_lead_session_assignee_is_left_as_filed(_world, assignee):
    n = _Notifier()
    _dispatch_with({"title": "Follow up", "assigned_to": assignee, "tags": []}, n)
    _left_as_filed(_world, n)


@pytest.mark.parametrize("assignee", ["Claude", "Claude Martin", "Finance lead", "desk"])
def test_marker_or_role_word_alone_still_blocks(_world, assignee):
    n = _Notifier()
    _dispatch_with({"title": "Something with no domain words", "assigned_to": assignee,
                    "tags": []}, n)
    assert [s for s, _r in _world["statuses"]] == [apis.TaskStatus.BLOCKED]


# ── a snapshot read that raced the task's own write is not "no owner" ────────

# Recognised lifecycle states only: an unrecognised one ("waiting") is
# ownership-unknown, see the decision-field tests below.
@pytest.mark.parametrize("status", ["routed", "executing", "blocked",
                                    "awaiting_approval", "pending"])
def test_unroutable_task_preserves_existing_status_and_reason(_world, status):
    """Only a newly filed task with no reason gets the no-owner block."""
    n = _Notifier()
    _dispatch_with({"title": "Unknown work", "tags": [], "status": status,
                    "blocked_reason": "existing reason"}, n)
    _left_as_filed(_world, n)


@pytest.mark.parametrize("status", ["routed", "executing", "awaiting_approval"])
def test_unroutable_task_past_pending_is_not_blocked(_world, status):
    n = _Notifier()
    _dispatch_with({"title": "Unknown work", "tags": [], "status": status}, n)
    _left_as_filed(_world, n)


def test_unroutable_task_does_not_overwrite_reason_added_on_reread(_world, monkeypatch):
    monkeypatch.setattr(apis, "_task_status_still", _REAL_STATUS_REREAD)
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda eid: {
        "status": "pending", "blocked_reason": "reason added during dispatch",
    })
    n = _Notifier()
    _dispatch_with({"title": "Unknown work", "tags": [], "status": "pending"}, n)
    _left_as_filed(_world, n)


def test_unroutable_task_does_not_block_assignee_added_on_reread(_world, monkeypatch):
    monkeypatch.setattr(apis, "_task_status_still", _REAL_STATUS_REREAD)
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda eid: {
        "status": "pending", "assigned_to": "operator", "tags": [],
    })
    n = _Notifier()
    _dispatch_with({"title": "Unknown work", "tags": [], "status": "pending"}, n)
    _left_as_filed(_world, n)


@pytest.fixture
def _race(monkeypatch):
    """Switch the re-check on, with a gated sleep and a recording re-read.

    ``reads`` counts the ownership re-check's reads; ``versioned_reads`` counts
    the no-owner block's own read of the task with its version, one per block.
    """
    state = {"fresh": {"title": "T"}, "reads": [], "versioned_reads": [],
             "sleeps": 0, "gate": None}
    monkeypatch.setattr(apis, "_OWNERSHIP_RECHECK_ENABLED", True)

    async def _sleep():
        state["sleeps"] += 1
        if state["gate"] is not None:
            await state["gate"].wait()

    def _fetch(eid):
        state["reads"].append(eid)
        return state["fresh"]

    def _fetch_versioned(eid):
        state["versioned_reads"].append(eid)
        fresh = state["fresh"]
        return (fresh, "v1") if isinstance(fresh, dict) else (None, None)

    monkeypatch.setattr(apis, "_ownership_sleep", _sleep)
    monkeypatch.setattr(apis, "fetch_task_snapshot", _fetch)
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", _fetch_versioned)
    return state


async def _drain():
    while apis._background_dispatch_tasks:
        await asyncio.gather(*list(apis._background_dispatch_tasks))


async def _dispatch_async(snapshot, n, eid="ent_s1"):
    await apis.dispatch_task(eid, snapshot, trigger="created", notifier=n,
                             snapshot_hydrated=True)


def test_reread_showing_a_session_owner_leaves_the_task_as_filed(_world, _race):
    _race["fresh"] = {"title": "T", "assigned_to": "session", "owner": "claude-x-lead"}
    n = _Notifier()

    async def go():
        await _dispatch_async({"title": "T", "status": "pending"}, n)
        await _drain()

    asyncio.run(go())
    _left_as_filed(_world, n)
    assert _race["reads"] == ["ent_s1"]


def test_failed_reread_writes_nothing_and_is_recorded_unread(_world, _race):
    _race["fresh"] = None
    n = _Notifier()

    async def go():
        await _dispatch_async({"title": "T", "status": "pending"}, n)
        await _drain()

    asyncio.run(go())
    assert _world["statuses"] == [] and n.sent == []
    assert apis._ownership_race_counts["unreadable"] >= 1


def test_still_empty_reread_blocks_once_and_logs(_world, _race, caplog):
    _race["fresh"] = {"title": "Something with no domain words"}
    n = _Notifier()

    async def go():
        await _dispatch_async({"title": "Something with no domain words"}, n)
        await _drain()

    with caplog.at_level("INFO"):
        asyncio.run(go())
    assert [s for s, _r in _world["statuses"]] == [apis.TaskStatus.BLOCKED]
    assert _race["reads"] == ["ent_s1"] and _race["versioned_reads"] == ["ent_s1"]
    assert "still shows no owner" in caplog.text


def test_handler_returns_without_waiting_and_duplicate_does_not_reread(_world, _race):
    n = _Notifier()

    async def go():
        _race["gate"] = asyncio.Event()
        await _dispatch_async({"title": "Something with no domain words"}, n)
        await asyncio.sleep(0)  # let the background re-check start
        # Returned while the re-check is still asleep: nothing read or written.
        assert _race["sleeps"] == 1 and _race["reads"] == []
        assert _world["statuses"] == []
        assert apis._tasks_in_dispatch.get("ent_s1")
        await _dispatch_async({"title": "Something with no domain words"}, n)  # duplicate
        assert _race["sleeps"] == 1 and _race["reads"] == [] and _world["statuses"] == []
        _race["gate"].set()
        await _drain()
        # A later duplicate neither waits nor re-reads, and blocks at once.
        await _dispatch_async({"title": "Something with no domain words"}, n)

    asyncio.run(go())
    assert _race["sleeps"] == 1 and _race["reads"] == ["ent_s1"]
    # One versioned read per block: the re-checked dispatch and the later duplicate.
    assert _race["versioned_reads"] == ["ent_s1", "ent_s1"]
    assert [s for s, _r in _world["statuses"]] == [apis.TaskStatus.BLOCKED] * 2
    assert not apis._tasks_in_dispatch.get("ent_s1")


@pytest.mark.parametrize(
    "snapshot",
    [
        {"assigned_to": "payments"},        # assignee only
        {"owner": "meeting: acme"},         # owner only
        {"tags": ["bookkeeping-misc"]},     # stored tags only
    ],
)
def test_snapshot_with_a_signal_dispatches_at_once_with_no_wait_or_reread(_world, _race, snapshot):
    n = _Notifier()

    async def go():
        await _dispatch_async({"title": "Something with no domain words", **snapshot}, n)

    asyncio.run(go())
    assert _race["sleeps"] == 0 and _race["reads"] == []
    assert _race["versioned_reads"] == ["ent_s1"], "one read with the version, for the block"
    assert not apis._background_dispatch_tasks
    assert [s for s, _r in _world["statuses"]] == [apis.TaskStatus.BLOCKED]


def test_placeholder_assignee_is_no_signal_and_is_rechecked(_world, _race):
    n = _Notifier()

    async def go():
        await _dispatch_async({"title": "Something with no domain words",
                               "assigned_to": "unassigned"}, n)
        await _drain()

    asyncio.run(go())
    assert _race["sleeps"] == 1 and _race["reads"] == ["ent_s1"]
    assert _race["versioned_reads"] == ["ent_s1"]


def test_approved_session_task_is_not_spawned_and_sends_one_info_line(_world):
    n = _Notifier()
    _dispatch_with({"title": "Billing follow-up", "assigned_to": "Codex session billing",
                    "tags": []}, n, trigger="approved", override=True)
    assert _world["statuses"] == [] and _world["spawns"] == [] and _world["started"] == []
    assert len(n.sent) == 1 and "session-owned" in n.sent[0] and "ent_s1" in n.sent[0]
    assert "Codex" not in n.sent[0]


def test_session_branch_forgets_an_earlier_ledger_entry(_world):
    apis._unroutable.note("ent_s1", "Billing follow-up", [], "Codex session billing")
    assert "ent_s1" in apis._unroutable._seen
    _dispatch_with({"title": "Billing follow-up", "assigned_to": "Codex session billing"},
                   _Notifier())
    assert apis._unroutable._seen == {} and apis._unroutable.drain(force=True) is None


@pytest.mark.parametrize(
    "trigger,extra",
    [("created", {"task_type": "existing_pr_correction"}), ("build_released", {})],
)
def test_pr_correction_and_build_released_do_not_read_owner(_world, trigger, extra):
    """Those lifecycles own their handling: a session owner does not short-circuit."""
    with pytest.raises(_Stop):
        _dispatch_with({"title": "Fix the flaky CI pipeline", "tags": ["ops"],
                        "owner": "Codex session", **extra}, _Notifier(), trigger=trigger)
    assert _world["started"], "routing should have proceeded as before"


@pytest.mark.parametrize(
    "trigger,extra",
    [("created", {"task_type": "existing_pr_correction"}), ("build_released", {})],
)
def test_pr_correction_and_build_released_still_honor_a_session_assignee(_world, trigger, extra):
    """Only `owner` is withheld there: a named session assignee is still its session's."""
    n = _Notifier()
    _dispatch_with({"title": "Fix the flaky CI pipeline", "tags": ["ops"],
                    "assigned_to": "Codex session billing", **extra}, n, trigger=trigger)
    _left_as_filed(_world, n)


# ── every field the routing decision reads is validated at the decision point ─
# An unrecognised status, or a malformed / not-well-formed value of any field the
# decision reads, holds dispatch: no routing write, no execution, no ledger entry,
# and one alert. Only genuinely unknown ownership uses the ownership-unknown wording.


class _ReachedRouting(Exception):
    pass


def _refusal_harness(monkeypatch):
    writes = []
    monkeypatch.setattr(apis, "set_task_status", lambda *a, **k: writes.append((a, k)))
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: writes.append((a, k)))
    monkeypatch.setattr(apis, "_resolve_skill",
                        lambda *a, **k: pytest.fail("an unknown field reached routing"))
    monkeypatch.setattr(apis, "evaluate_gate",
                        lambda *a, **k: pytest.fail("an unknown field reached the gate"))
    return writes


def _assigned(**fields):
    return {"title": "Neutral task", "status": "pending", "assigned_to": "cicada",
            "tags": [], **fields}


def _assert_refused(writes, n, eid, phrase, *, expected_alert="ownership unknown"):
    assert writes == [], "a routing write landed on an unknown decision"
    assert phrase in _alert(n, eid, expected_alert)
    _ledger_untouched()


@pytest.mark.parametrize("status", ["banana", "", " ", "queued!", "pending-ish",
                                    "waiting", "wip"])
def test_unrecognised_status_holds_dispatch_and_never_routes(monkeypatch, status):
    writes = _refusal_harness(monkeypatch)
    n = _Notifier()
    _dispatch("ent_unrec_status", _assigned(status=status), n)
    _assert_refused(writes, n, "ent_unrec_status", "task status is unrecognised",
                    expected_alert="Dispatch is held for this task; reconcile its status.")
    assert repr(status[:80]) in n.sent[0]
    assert n.details[0][0] == apis.Priority.WARN


@pytest.mark.parametrize("assigned_to", ["cicada", None], ids=["assigned", "unowned"])
def test_unrecognised_status_alert_names_dispatch_hold(monkeypatch, assigned_to):
    writes = _refusal_harness(monkeypatch)
    n = _Notifier()
    task = {"title": "Neutral task", "status": "legacy_waiting", "tags": []}
    if assigned_to is not None:
        task["assigned_to"] = assigned_to

    _dispatch("ent_unrec_alert", task, n)

    assert writes == []
    assert n.sent == [
        "ent_unrec_alert: task status is unrecognised: 'legacy_waiting'. "
        "Dispatch is held for this task; reconcile its status."
    ]
    assert n.details[0][0] == apis.Priority.WARN
    _ledger_untouched()


def test_unrecognised_status_warns_once_per_task_and_day(monkeypatch):
    writes = _refusal_harness(monkeypatch)
    n = _Notifier()
    task = {"title": "Private task data", "status": "legacy_waiting", "tags": []}
    _dispatch("ent_unknown_status", task, n)
    _dispatch("ent_unknown_status", task, n)
    assert writes == []
    assert len(n.sent) == 1
    assert "legacy_waiting" in n.sent[0]
    assert "Private task data" not in n.sent[0]
    assert n.details[0][0] == apis.Priority.WARN
    assert "unrecognised-status:ent_unknown_status:" in n.details[0][1]
    _ledger_untouched()


def test_unrecognised_status_report_handles_none():
    n = _Notifier()
    apis._report_unrecognised_status("ent_null_status", None, n)
    assert len(n.sent) == 1
    assert n.details[0][0] == apis.Priority.WARN
    assert "None" in n.sent[0]
    assert "reconcile its status" in n.sent[0]


def test_unrecognised_status_dedupe_survives_notifier_restart(monkeypatch, tmp_path):
    writes = _refusal_harness(monkeypatch)
    monkeypatch.setenv("ATELES_DEDUPE_JOURNAL_PATH", str(tmp_path / "dedupe.json"))
    monkeypatch.setenv("ATELES_DIGEST_QUEUE_PATH", str(tmp_path / "digest.json"))
    monkeypatch.setenv("ATELES_NOTIFY_SINK_DIR", str(tmp_path / "sink"))
    monkeypatch.setenv("ATELES_NOTIFY_NEOTOMA_SINK", "off")

    class _Clock(datetime):
        current_day = 25

        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, cls.current_day, tzinfo=timezone.utc)

    class _Transport:
        def __init__(self):
            self.sent = []

        def __len__(self):
            return 1

        def notify(self, body=""):
            self.sent.append(body)
            return True

    monkeypatch.setattr(apis, "datetime", _Clock)
    transport = _Transport()

    def restarted_notifier():
        notifier = Notifier(rubric={"silence_start": "", "silence_end": "",
                                    "timezone": "Europe/Madrid"})
        notifier._email_primary = False
        notifier._apprise = transport
        notifier._baseline_state = lambda: "off"
        return notifier

    task = {"status": "legacy_waiting", "tags": []}
    _dispatch("ent_unknown_status", task, restarted_notifier())
    assert len(transport.sent) == 1
    assert "reconcile its status" in transport.sent[0]
    assert (tmp_path / "dedupe.json").exists()

    _dispatch("ent_unknown_status", task, restarted_notifier())
    assert len(transport.sent) == 1

    _Clock.current_day = 26
    _dispatch("ent_unknown_status", task, restarted_notifier())
    assert len(transport.sent) == 2
    _dispatch("ent_other_status", task, restarted_notifier())
    assert len(transport.sent) == 3
    assert writes == []
    _ledger_untouched()


def test_unrecognised_status_value_is_truncated(monkeypatch):
    _refusal_harness(monkeypatch)
    n = _Notifier()
    status = "x" * 80 + "hidden_suffix"
    _dispatch("ent_long_status", {"status": status, "tags": []}, n)
    assert "'" + "x" * 80 + "'" in n.sent[0]
    assert "hidden_suffix" not in n.sent[0]
    assert n.details[0][0] == apis.Priority.WARN


@pytest.mark.parametrize("status", ["PENDING ", " Pending", "open", None],
                         ids=["upper-padded", "padded", "legacy-open", "absent"])
def test_recognised_status_spellings_route_as_before(monkeypatch, status):
    def routed(*args, **kwargs):
        raise _ReachedRouting()

    monkeypatch.setattr(apis, "_resolve_skill", routed)
    with pytest.raises(_ReachedRouting):
        _dispatch("ent_rec_status", _assigned(status=status), _Notifier())


@pytest.mark.parametrize("status", ["done", "completed", " Cancelled "],
                         ids=["terminal", "legacy-synonym", "padded-synonym"])
def test_recognised_terminal_status_is_left_alone_as_before(monkeypatch, status):
    writes = _refusal_harness(monkeypatch)
    n = _Notifier()
    _dispatch("ent_terminal", _assigned(status=status), n)
    assert writes == [] and n.sent == []
    _ledger_untouched()


def test_unrecognised_status_on_prewrite_reread_holds_dispatch(monkeypatch):
    writes = _unreadable_reread(monkeypatch, ({"status": "banana", "tags": []}, "v1"))
    n = _Notifier()
    _dispatch("ent_unrec_reread", {"title": "Unknown work", "tags": []}, n)
    assert writes == []
    assert "'banana'" in _alert(
        n, "ent_unrec_reread", "Dispatch is held for this task; reconcile its status."
    )
    assert n.details[0][0] == apis.Priority.WARN
    _ledger_untouched()


# (field, malformed value, not-well-formed / unrecognised value)
_DECISION_FIELD_CASES = [
    ("task_type", 5, "   "),
    ("disposition", ["deferred"], "  "),
    ("action_type", 7, "   "),
    ("plan_id", {"id": "p"}, " "),
    ("repo", 7, "   "),
    ("dispatch_repo", ["o/r"], " "),
    ("github_repo", True, "  "),
    ("repository", {"full_name": "o/r"}, "\t"),
    ("title", 5, ["Neutral task"]),
    ("body", 5, {"text": "x"}),
    ("description", 5, ["x"]),
    ("relationship_count", "3", -1),
    ("attempt", "2", True),
    ("attempt_count", 1.5, -2),
    ("successful_recurrences", "x", False),
    ("confidence", "high", float("nan")),
    ("confidence_score", True, float("inf")),
    ("owner", 0, "   "),
    ("blocked_reason", 0, "   "),
    ("assigned_to", ["cicada"], "   "),
    ("tags", 7, ["a", 1]),
]


@pytest.mark.parametrize("field,value", [
    pytest.param(f, v, id=f"{f}-{kind}")
    for f, bad, odd in _DECISION_FIELD_CASES
    for v, kind in ((bad, "malformed"), (odd, "unrecognised"))
])
def test_unknown_decision_field_is_refused_before_routing(monkeypatch, field, value):
    writes = _refusal_harness(monkeypatch)
    n = _Notifier()
    _dispatch("ent_bad_field", _assigned(**{field: value}), n)
    _assert_refused(writes, n, "ent_bad_field", f"{field} ")


@pytest.mark.parametrize("field,value", [
    ("task_type", "some_new_type"), ("action_type", "local_edit"),
    ("repo", "markmhendrickson/ateles"), ("repository", "ateles"),
    ("plan_id", "ent_plan"), ("relationship_count", 3), ("attempt", 0),
    ("confidence", 0.9), ("confidence", "0.5"), ("confidence_score", 1.5),
    ("title", ""), ("body", "words"), ("successful_recurrences", 2),
])
def test_well_formed_decision_fields_route_as_before(monkeypatch, field, value):
    def routed(*args, **kwargs):
        raise _ReachedRouting()

    monkeypatch.setattr(apis, "_resolve_skill", routed)
    with pytest.raises(_ReachedRouting):
        _dispatch("ent_good_field", _assigned(**{field: value}), _Notifier())


# ── confidence scores that cannot become a finite float ─────────────────────


class _RaisingFloat(float):
    """A number whose conversion to float raises."""

    def __float__(self):
        raise RuntimeError("conversion refused")


class _RaisingText(str):
    """Text whose every method a validator might call raises."""

    def strip(self, *a):
        raise RuntimeError("strip refused")


_BAD_SCORES = [
    pytest.param(10**1000, id="huge-int"),
    pytest.param(-(10**1000), id="huge-negative-int"),
    pytest.param(float("inf"), id="inf"),
    pytest.param(float("-inf"), id="negative-inf"),
    pytest.param(float("nan"), id="nan"),
    pytest.param("1e1000", id="huge-decimal-string"),
    pytest.param("9" * 5000, id="long-digit-string"),
    pytest.param("nan", id="nan-string"),
    pytest.param(True, id="bool"),
    pytest.param(_RaisingFloat(0.5), id="raises-on-conversion"),
    pytest.param([0.9], id="list"),
]


def _refused_through_dispatch(monkeypatch, eid, snapshot, reread=None):
    """Run the real dispatcher; return (conditional writes, status writes, spawns, n)."""
    writes = _unreadable_reread(
        monkeypatch, reread or ({"status": "pending", "tags": []}, "v1"),
    )
    statuses: list = []
    monkeypatch.setattr(
        apis, "set_task_status",
        lambda e, status, **k: statuses.append(status) or True,
    )
    spawned: list = []
    monkeypatch.setattr(
        apis, "_activity",
        type("A", (), {"started": lambda self, *a, **k: spawned.append(a)})(),
    )
    n = _Notifier()
    _dispatch(eid, snapshot, n)
    return writes, statuses, spawned, n


@pytest.mark.parametrize("field", ["confidence", "confidence_score"])
@pytest.mark.parametrize("value", _BAD_SCORES)
def test_unconvertible_score_alerts_once_without_write_spawn_or_ledger(
    monkeypatch, field, value,
):
    """A score that is not a finite float refuses the decision; it never raises."""
    writes, statuses, spawned, n = _refused_through_dispatch(
        monkeypatch, "ent_bad_score",
        {"title": "Fix the flaky CI pipeline", "tags": ["ops"], field: value},
    )
    assert writes == [] and statuses == [] and spawned == []
    alert = _alert(n, "ent_bad_score")
    assert "no-owner block not written" in alert
    _ledger_untouched()


@pytest.mark.parametrize("value", [10**1000, float("nan"), "1e1000",
                                   _RaisingFloat(0.5)],
                         ids=["huge-int", "nan", "huge-decimal-string",
                              "raises-on-conversion"])
def test_unconvertible_score_on_prewrite_reread_alerts_without_writes(monkeypatch, value):
    """The re-read is held to the same score rule: refused, alerted, nothing written."""
    writes, statuses, spawned, n = _refused_through_dispatch(
        monkeypatch, "ent_bad_reread_score", {"title": "Unknown work", "tags": []},
        reread=({"status": "pending", "tags": [], "confidence": value}, "v1"),
    )
    assert writes == [] and statuses == [] and spawned == []
    assert "no-owner block not written" in _alert(n, "ent_bad_reread_score")
    _ledger_untouched()


def test_a_validator_that_raises_is_an_unreadable_snapshot(monkeypatch):
    """Any exception inside decision-field validation is a refusal, not a crash."""
    writes, statuses, spawned, n = _refused_through_dispatch(
        monkeypatch, "ent_hostile",
        {"title": "Fix the flaky CI pipeline", "tags": ["ops"],
         "task_type": _RaisingText("build")},
    )
    assert writes == [] and statuses == [] and spawned == []
    assert "decision fields are unreadable" in _alert(n, "ent_hostile")
    _ledger_untouched()


@pytest.mark.parametrize("value", [0.9, 1, 0, "0.5", 10**300, -3.0], ids=repr)
def test_finite_scores_still_route(monkeypatch, value):
    """A score convertible to a finite float routes exactly as before."""
    monkeypatch.setattr(apis, "_activity", _FakeActivity())
    n = _Notifier()
    with pytest.raises(_Stop):
        _dispatch("ent_good_score",
                  {"title": "Fix the flaky CI pipeline", "tags": ["ops"],
                   "confidence": value}, n)
    assert not [m for m in n.sent if "ownership unknown" in m], n.sent
