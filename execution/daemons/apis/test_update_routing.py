"""An updated task can acquire a route without replaying an existing claim."""

from __future__ import annotations

import asyncio

import apis
import pytest
from lib.daemon_runtime.sse_client import NeotomaEvent
from unroutable_ledger import UnroutableLedger


@pytest.fixture(autouse=True)
def isolated_ledger(monkeypatch, tmp_path):
    monkeypatch.setattr(apis, "_unroutable", UnroutableLedger(path=tmp_path / "ledger.json"))


class _Notifier:
    def __init__(self):
        self.sent = []

    def send(self, message, **kwargs):
        self.sent.append((message, kwargs))
        return True

    def clear_dedupe(self, key):
        pass


def _event(action, snapshot, changed=None):
    event = NeotomaEvent(
        entity_type="task", entity_id="ent_update_route", action=action,
        snapshot=dict(snapshot),
        raw={} if changed is None else {"changed_fields": changed},
    )
    event.hydrated = True
    return event


def test_route_added_after_creation_dispatches_once(monkeypatch):
    calls = []

    async def dispatch(_entity_id, _snapshot, **kwargs):
        calls.append(kwargs["trigger"])

    async def hydrate(_event):
        pass

    monkeypatch.setattr(apis, "hydrate_snapshot", hydrate)
    monkeypatch.setattr(apis, "dispatch_task", dispatch)
    monkeypatch.setattr(apis, "_task_has_prior_delivery", lambda *_: False)
    monkeypatch.setattr(apis, "checkpoints_for_task", lambda *_a, **_k: [])
    monkeypatch.setattr(apis, "_task_routing_views", {})
    monkeypatch.setattr(apis, "_updated_dispatch_claims", set())
    monkeypatch.setattr(apis, "_unclaimed_candidates", {})
    monkeypatch.setattr(apis, "_seen_created", lambda _entity_id: False)
    notifier = _Notifier()
    initial = {"title": "Fix issue", "status": "pending"}
    corrected = {**initial, "assigned_to": "cicada", "action_type": "open_or_merge_pr",
                 "repository": "markmhendrickson/ateles"}
    asyncio.run(apis.handle_event(_event("created", initial), notifier))
    asyncio.run(apis.handle_event(_event("updated", corrected,
                                      ["assigned_to", "action_type", "repository"]), notifier))
    asyncio.run(apis.handle_event(_event("updated", corrected,
                                      ["assigned_to", "action_type", "repository"]), notifier))
    assert calls == ["created", "updated"]


def test_fallback_change_detection_and_nonclaimable_states(monkeypatch):
    calls = []

    async def dispatch(_entity_id, _snapshot, **kwargs):
        calls.append(kwargs["trigger"])

    async def hydrate(_event):
        pass

    monkeypatch.setattr(apis, "hydrate_snapshot", hydrate)
    monkeypatch.setattr(apis, "dispatch_task", dispatch)
    monkeypatch.setattr(apis, "_task_has_prior_delivery", lambda *_: False)
    monkeypatch.setattr(apis, "checkpoints_for_task", lambda *_a, **_k: [])
    monkeypatch.setattr(apis, "_task_routing_views", {})
    monkeypatch.setattr(apis, "_updated_dispatch_claims", set())
    monkeypatch.setattr(apis, "_unclaimed_candidates", {})
    base = {"title": "Fix issue", "status": "pending"}
    routed = {**base, "assigned_to": "cicada", "action_type": "open_or_merge_pr"}
    notifier = _Notifier()
    asyncio.run(apis.handle_event(_event("updated", base), notifier))
    asyncio.run(apis.handle_event(_event("updated", routed), notifier))
    assert calls == ["updated"]
    for snapshot in (
        {**routed, "status": "executing"},
        {**routed, "status": "awaiting_approval"},
        {**routed, "assigned_to": "Codex session billing"},
    ):
        monkeypatch.setattr(apis, "_updated_dispatch_claims", set())
        asyncio.run(apis.handle_event(_event("updated", snapshot, ["assigned_to"]), notifier))
    assert calls == ["updated"]


def test_unclaimed_notice_is_bounded_and_uses_stable_dedupe(monkeypatch):
    snapshot = {"title": "Fix issue", "status": "pending", "assigned_to": "cicada",
                "action_type": "open_or_merge_pr", "repository": "markmhendrickson/ateles"}
    monkeypatch.setattr(apis, "_unclaimed_candidates", {
        "ent_update_route": (100.0, snapshot, "not claimed")
    })
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda _entity_id: snapshot)
    monkeypatch.setattr(apis, "_task_has_prior_delivery", lambda *_: False)
    monkeypatch.setattr(apis, "checkpoints_for_task", lambda *_a, **_k: [])
    notifier = _Notifier()
    assert apis._unclaimed_notice_seconds({}) == 900
    assert apis._unclaimed_notice_seconds({"APIS_UNCLAIMED_NOTICE_MINUTES": "1"}) == 300
    assert apis._unclaimed_notice_seconds({"APIS_UNCLAIMED_NOTICE_MINUTES": "200"}) == 7200
    apis._notice_unclaimed(notifier, now=999.0)
    assert not notifier.sent
    apis._notice_unclaimed(notifier, now=1000.0)
    apis._notice_unclaimed(notifier, now=2000.0)
    assert len(notifier.sent) == 1
    assert notifier.sent[0][1]["dedupe_key"] == "apis:unclaimed:ent_update_route"


def test_prior_receipt_and_live_checkpoint_refuse_update_dispatch(monkeypatch):
    calls = []

    async def dispatch(_entity_id, _snapshot, **kwargs):
        calls.append(kwargs["trigger"])

    async def hydrate(_event):
        pass

    monkeypatch.setattr(apis, "hydrate_snapshot", hydrate)
    monkeypatch.setattr(apis, "dispatch_task", dispatch)
    monkeypatch.setattr(apis, "_task_routing_views", {})
    monkeypatch.setattr(apis, "_updated_dispatch_claims", set())
    monkeypatch.setattr(apis, "_unclaimed_candidates", {})
    snapshot = {"title": "Fix issue", "status": "pending", "assigned_to": "cicada",
                "action_type": "open_or_merge_pr"}
    monkeypatch.setattr(apis, "_task_has_prior_delivery", lambda *_: True)
    asyncio.run(apis.handle_event(_event("updated", snapshot, ["assigned_to"]), _Notifier()))
    assert calls == []

    monkeypatch.setattr(apis, "_task_has_prior_delivery", lambda *_: False)
    monkeypatch.setattr(apis, "checkpoints_for_task", lambda *_a, **_k: [{
        "entity_id": "ent_hold", "snapshot": {
            "task_entity_id": "ent_update_route", "status": apis.CHECKPOINT_AWAITING_OPERATOR,
        },
    }])
    asyncio.run(apis.handle_event(_event("updated", snapshot, ["assigned_to"]), _Notifier()))
    assert calls == []


def test_unclaimed_candidate_survives_ledger_restart(tmp_path):
    path = tmp_path / "ledger.json"
    first = UnroutableLedger(path=path)
    assert first.track_unclaimed("ent_update_route", 100.0) == 100.0
    second = UnroutableLedger(path=path)
    assert second.track_unclaimed("ent_update_route", 200.0) == 100.0
    second.clear_unclaimed("ent_update_route")
    assert UnroutableLedger(path=path).unclaimed_candidates() == {}
