"""neotoma-agent leaves a backlog task's due date and tags alone on task.created."""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve().parent
_ROOT = _HERE.parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from lib.daemon_runtime.sse_client import NeotomaEvent  # noqa: E402

_spec = importlib.util.spec_from_file_location("neotoma_agent_backlog_under_test",
                                               _HERE / "neotoma_agent.py")
mod = importlib.util.module_from_spec(_spec)
sys.modules["neotoma_agent_backlog_under_test"] = mod
_spec.loader.exec_module(mod)


_UNREADABLE = object()


def _run(monkeypatch, *, embedded=None, live=_UNREADABLE):
    """Deliver one task.created and return the snapshots hygiene was given.

    `embedded`: the snapshot the stream carried (None = metadata only).
    `live`: what a fresh read of the record returns (_UNREADABLE = it fails).
    The fake hydrator mirrors the real one: an embedded snapshot is kept
    without a read; an empty one is fetched.
    """
    calls: list = []
    reads: list = []

    async def _hygiene(entity_id, snapshot):
        calls.append(dict(snapshot))

    async def _hydrate(ev):
        if ev.snapshot:
            ev.hydrated = True
            return ev
        reads.append(ev.entity_id)
        if live is _UNREADABLE:
            ev.hydrated = False
        else:
            ev.snapshot, ev.hydrated = dict(live), True
        return ev

    monkeypatch.setattr(mod, "apply_due_date_hygiene", _hygiene)
    monkeypatch.setattr(mod, "hydrate_snapshot", _hydrate)
    monkeypatch.setattr(mod, "DUE_DATE_HYGIENE_ENABLED", True)
    raw = {"entity_type": "task", "entity_id": "ent_hyg_1", "action": "created"}
    if embedded is not None:
        raw["snapshot"] = embedded
    ev = NeotomaEvent.from_raw(raw)
    asyncio.run(mod.handle_event(ev, None, None))
    return calls, reads


_PENDING = {"title": "Synthetic", "status": "pending", "assigned_to": "cicada"}
_BACKLOG = {"title": "Synthetic", "status": "backlog"}


def test_backlog_task_gets_no_due_date_hygiene(monkeypatch):
    calls, _ = _run(monkeypatch, live=_BACKLOG)
    assert calls == []


def test_pending_task_still_gets_due_date_hygiene(monkeypatch):
    calls, reads = _run(monkeypatch, live=_PENDING)
    assert calls == [_PENDING]
    assert reads == ["ent_hyg_1"]  # the hydrator's own read, not a second one


def test_ownerless_payment_note_keeps_date_and_tags_absent(monkeypatch):
    calls, _ = _run(monkeypatch, live={"title": "Payment note", "status": "pending"})
    assert calls == []


def test_embedded_pending_snapshot_defers_to_live_backlog(monkeypatch):
    """A redelivered task.created carrying the pre-reset snapshot writes nothing."""
    calls, reads = _run(monkeypatch, embedded=_PENDING, live=_BACKLOG)
    assert reads == ["ent_hyg_1"], "the embedded snapshot was trusted without a live read"
    assert calls == []


def test_embedded_snapshot_hygiene_uses_the_live_record(monkeypatch):
    live = {**_PENDING, "due_date": "2026-12-01"}
    calls, _ = _run(monkeypatch, embedded=_PENDING, live=live)
    assert calls == [live]


def test_embedded_snapshot_with_failed_live_read_writes_nothing(monkeypatch):
    calls, reads = _run(monkeypatch, embedded=_PENDING)
    assert reads == ["ent_hyg_1"] and calls == []


def test_unreadable_task_writes_nothing(monkeypatch):
    calls, _ = _run(monkeypatch)
    assert calls == []
