"""
test_correction_is_not_creation.py — a correction to an existing task must not
re-run the create/dispatch path, and a gate decision must not overwrite a status
that moved after the snapshot it was drawn from.

13 Nov 2026: a session corrected ~90 old tasks. Neotoma emits
``observation.created`` (action "created") then ``entity.updated`` for each, and
Apis keyed on ``action == "created"`` alone, so every task this process had not
seen since its restart ran the full create path: 10 closures reverted, 8 statuses
flipped to blocked / awaiting_approval, 8 spurious PLAN checkpoints.

Two independent guards, each tested so it goes red without its guard:
  1. only entity.created counts as a creation (sse_client + handle_event);
  2. the gate re-reads the task before its status/checkpoint write and refuses
     on terminal, on a changed status, and on an unreadable task.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import apis  # noqa: E402
from lib.daemon_runtime.sse_client import NeotomaEvent  # noqa: E402
from lib.daemon_runtime.task_lifecycle import FieldWrite  # noqa: E402
from unroutable_ledger import UnroutableLedger  # noqa: E402


class _Notifier:
    def __init__(self):
        self.sent: list[str] = []

    def send(self, message, priority=None, handler=None, **kwargs):
        self.sent.append(message)

    def clear_dedupe(self, key):
        pass


_REAL_REREAD = apis._task_status_still  # conftest makes it inert for other tests


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(apis, "_task_status_still", _REAL_REREAD)
    monkeypatch.setattr(apis, "_unroutable", UnroutableLedger(path=tmp_path / "l.json"))
    monkeypatch.setattr(apis, "_created_seen", {})
    monkeypatch.setattr(apis, "_announced", {})


# ── guard 1: observation.created is not a creation ───────────────────────────


def _handle(raw: dict, monkeypatch):
    dispatched: list = []

    async def _hydrate(ev):
        ev.snapshot = {"title": "old task", "status": "pending", "tags": ["ops"]}
        ev.hydrated = True
        return ev

    async def _dispatch(entity_id, snapshot, trigger, notifier, **kw):
        dispatched.append(entity_id)

    monkeypatch.setattr(apis, "hydrate_snapshot", _hydrate)
    monkeypatch.setattr(apis, "dispatch_task", _dispatch)
    n = _Notifier()
    asyncio.run(apis.handle_event(NeotomaEvent.from_raw(raw), n))
    return dispatched, n


def test_correction_event_pair_does_not_dispatch(monkeypatch):
    for event_type, action in (("observation.created", "created"), ("entity.updated", "updated")):
        dispatched, n = _handle(
            {"event_type": event_type, "action": action,
             "entity_type": "task", "entity_id": "ent_old"}, monkeypatch)
        assert dispatched == [], f"{event_type} ran the create path"
        assert n.sent == []


def test_a_new_task_still_dispatches(monkeypatch):
    dispatched, _ = _handle(
        {"event_type": "entity.created", "action": "created",
         "entity_type": "task", "entity_id": "ent_new"}, monkeypatch)
    assert dispatched == ["ent_new"]


# ── guard 2: re-read before the gate writes ──────────────────────────────────


def _run_dispatch(monkeypatch, snapshot, fresh, *, status_calls):
    """Dispatch `snapshot` while a re-read returns `fresh` (None = unreadable)."""
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda _id: fresh)
    monkeypatch.setattr(
        apis, "set_task_status", lambda *a, **k: status_calls.append(a) or True)
    # The no-owner block re-reads with a version and writes conditionally;
    # its status write is recorded with the other status writes.
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version",
                        lambda _id: (fresh, "v1" if fresh is not None else None))

    def _conditional(eid, field, value, *, expected_version, handler, key_suffix=""):
        if field == "status":
            status_calls.append((eid, apis.TaskStatus(value)))
        return FieldWrite(True, version="v2")

    monkeypatch.setattr(apis, "set_task_field_if_version", _conditional)
    n = _Notifier()
    asyncio.run(apis.dispatch_task(
        "ent_t", snapshot, trigger="created", notifier=n, snapshot_hydrated=True))
    return n


UNROUTABLE = {"title": "Something with no domain words", "tags": [], "status": "pending"}
ROUTABLE = {"title": "Fix the flaky CI pipeline", "tags": ["ops"], "status": "pending"}


def test_unchanged_task_still_gets_its_gate_write(monkeypatch):
    """Sanity: the guard is not a blanket refusal."""
    calls: list = []
    _run_dispatch(monkeypatch, UNROUTABLE, dict(UNROUTABLE), status_calls=calls)
    assert [c[1].value for c in calls] == ["blocked"]


@pytest.mark.parametrize("snap", [UNROUTABLE, ROUTABLE])
def test_terminal_on_reread_is_not_overwritten(monkeypatch, snap):
    calls: list = []
    n = _run_dispatch(monkeypatch, snap, {**snap, "status": "completed"}, status_calls=calls)
    assert calls == [], "a status write landed on a task that closed meanwhile"
    assert not any("PLAN checkpoint" in m for m in n.sent)


@pytest.mark.parametrize("snap", [UNROUTABLE, ROUTABLE])
def test_changed_status_on_reread_is_not_overwritten(monkeypatch, snap):
    calls: list = []
    _run_dispatch(monkeypatch, snap, {**snap, "status": "awaiting_input"}, status_calls=calls)
    assert calls == []


@pytest.mark.parametrize("snap", [UNROUTABLE, ROUTABLE])
def test_unreadable_task_fails_closed(monkeypatch, snap):
    """No write on an unread state. A refused no-owner block reports its outcome
    unknown, since nothing else re-examines the task; a routable task stays quiet."""
    calls: list = []
    n = _run_dispatch(monkeypatch, snap, None, status_calls=calls)
    assert calls == []
    if snap is UNROUTABLE:
        assert len(n.sent) == 1 and "ownership unknown" in n.sent[0], n.sent
        assert "no-owner block not written (the re-read failed)" in n.sent[0]
    else:
        assert n.sent == []


UNROUTABLE_TAGGED = {
    "title": "Water the plants on the terrace", "tags": ["misc", "someday"],
    "status": "pending",
}


def test_tagged_unroutable_task_unchanged_on_reread_still_blocks(monkeypatch):
    """Sanity for the cases below: identical tags on re-read let the write land."""
    calls: list = []
    _run_dispatch(monkeypatch, UNROUTABLE_TAGGED, dict(UNROUTABLE_TAGGED), status_calls=calls)
    assert [c[1].value for c in calls] == ["blocked"]


@pytest.mark.parametrize("fresh,unknown", [
    # The decision rested on these tags; a re-read without the key cannot
    # show them unchanged.
    ({k: v for k, v in UNROUTABLE_TAGGED.items() if k != "tags"}, False),
    # A malformed list element is unreadable, so the refusal reports unknown.
    ({**UNROUTABLE_TAGGED, "tags": ["misc", None]}, True),
    ({**UNROUTABLE_TAGGED, "tags": [{"misc": True}]}, True),
    # A present non-list re-read is unknown, even when routing would see no tags.
    ({**UNROUTABLE_TAGGED, "tags": "not json"}, True),
    ({**UNROUTABLE_TAGGED, "tags": {"misc": True}}, True),
    # Changed tags.
    ({**UNROUTABLE_TAGGED, "tags": ["misc"]}, False),
])
def test_missing_unreadable_or_changed_tags_on_reread_refuse_the_write(
    monkeypatch, fresh, unknown,
):
    calls: list = []
    n = _run_dispatch(monkeypatch, UNROUTABLE_TAGGED, fresh, status_calls=calls)
    assert calls == [], "a no-owner block landed on unconfirmed tags"
    if unknown:
        assert len(n.sent) == 1 and "re-read's tags are unreadable" in n.sent[0], n.sent
    else:
        assert n.sent == []


@pytest.mark.parametrize("field,value", [
    ("assigned_to", "pavo"), ("owner", "someone"),
])
def test_missing_assignee_or_owner_on_reread_refuses_the_write(monkeypatch, field, value):
    """Owner fields get the same missing-key check as tags."""
    snap = {**UNROUTABLE, field: value}
    fresh = {k: v for k, v in snap.items() if k != field}
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda _id: fresh)
    assert asyncio.run(apis._task_status_still(
        "ent_t", "pending", "no-owner block", expected_ownership=snap)) is False


@pytest.mark.parametrize("field,value", [
    ("assigned_to", "operator"), ("owner", "Codex billing session"),
])
def test_owner_added_on_reread_refuses_the_write(monkeypatch, field, value):
    calls: list = []
    n = _run_dispatch(monkeypatch, UNROUTABLE, {**UNROUTABLE, field: value},
                      status_calls=calls)
    assert calls == [] and n.sent == []


def test_reason_added_on_reread_refuses_the_write(monkeypatch):
    calls: list = []
    n = _run_dispatch(monkeypatch, UNROUTABLE,
                      {**UNROUTABLE, "blocked_reason": "added during dispatch"},
                      status_calls=calls)
    assert calls == [] and n.sent == []


def test_unreadable_decision_tags_refuse_the_write(monkeypatch):
    snap = {**UNROUTABLE, "tags": [None]}
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda _id: dict(snap))
    assert asyncio.run(apis._task_status_still(
        "ent_t", "pending", "no-owner block", expected_ownership=snap)) is False


@pytest.mark.parametrize("tags", [
    "not json", "7", '"a"', {"x": 1}, 7, True, ["a", 1], '{"x": 1}',
])
@pytest.mark.parametrize("omit_on_reread", [False, True])
def test_unreadable_decision_tags_alert_without_no_owner_write(
    monkeypatch, tags, omit_on_reread,
):
    snap = {**UNROUTABLE, "tags": tags}
    fresh = {**UNROUTABLE, "tags": tags}
    if omit_on_reread:
        fresh.pop("tags")
    calls: list = []
    n = _run_dispatch(monkeypatch, snap, fresh, status_calls=calls)
    assert calls == []
    assert len(n.sent) == 1 and "ownership unknown" in n.sent[0]
    assert "the task's tags are unreadable" in n.sent[0]
    assert apis._unroutable._seen == {} and apis._unroutable._pending == {}


@pytest.mark.parametrize("tags", [None, "", [], '["a"]', ["a"], [""], ["   "]])
def test_readable_decision_tags_keep_no_owner_write(monkeypatch, tags):
    snap = {**UNROUTABLE, "tags": tags}
    calls: list = []
    n = _run_dispatch(monkeypatch, snap, dict(snap), status_calls=calls)
    assert [c[1].value for c in calls] == ["blocked"]
    assert not any("ownership unknown" in message for message in n.sent)


def test_unreadable_expected_tags_cannot_be_omitted_on_reread():
    expected = {**UNROUTABLE, "tags": "not json"}
    fresh = {k: v for k, v in expected.items() if k != "tags"}
    assert apis._has_value(expected, "tags")
    assert apis._ownership_reread_problem(fresh, expected) == "re-read is missing tags"


def test_absent_in_both_reads_is_the_no_owner_state_and_still_blocks(monkeypatch):
    """No ownership field in either read is the recorded no-owner state.

    Refusing here would leave every ownerless task unblocked and unreported.
    """
    bare = {"title": "Something with no domain words", "status": "pending"}
    calls: list = []
    _run_dispatch(monkeypatch, bare, dict(bare), status_calls=calls)
    assert [c[1].value for c in calls] == ["blocked"]


@pytest.mark.parametrize("status", [{"value": "pending"}, ["pending"], 3])
def test_unreadable_status_on_reread_refuses_the_no_owner_write(monkeypatch, status):
    calls: list = []
    _run_dispatch(monkeypatch, UNROUTABLE, {**UNROUTABLE, "status": status},
                  status_calls=calls)
    assert calls == []


def test_gate_hold_rereads_after_routing(monkeypatch):
    """The AWAITING_APPROVAL hold + checkpoint is a later write; a task that
    closes between ROUTED and the gate must not be held or briefed."""
    calls: list = []

    def _fetch(_id):
        # Before the ROUTED write: as filed. After it: closed by someone else.
        return dict(ROUTABLE) if not calls else dict(ROUTABLE, status="done")

    monkeypatch.setattr(apis, "fetch_task_snapshot", _fetch)
    monkeypatch.setattr(apis, "set_task_status", lambda *a, **k: calls.append(a) or True)
    briefs: list = []
    monkeypatch.setattr(apis, "write_checkpoint_brief", lambda **k: briefs.append(k) or "b")
    monkeypatch.setattr(apis, "READINESS_GATE", False)
    n = _Notifier()
    asyncio.run(apis.dispatch_task(
        "ent_t", ROUTABLE, trigger="created", notifier=n, snapshot_hydrated=True))
    written = [c[1].value for c in calls]
    assert "awaiting_approval" not in written
    assert briefs == []
