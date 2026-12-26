"""Old pending tasks enter the operator hold queue without starting a worker."""

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))

import task_reconciler  # noqa: E402
import apis  # noqa: E402


def test_old_pending_task_is_held_once_and_cutoff_is_report_only(monkeypatch):
    now = datetime(2026, 12, 26, tzinfo=timezone.utc)
    rows = [
        ("ent_eligible", {"status": "pending", "created_at": (now - timedelta(days=2)).isoformat(),
                          "updated_at": (now - timedelta(days=2)).isoformat()}),
        ("ent_cutoff", {"status": "pending", "created_at": (now - timedelta(days=40)).isoformat(),
                        "updated_at": (now - timedelta(days=40)).isoformat()}),
    ]
    monkeypatch.setattr(task_reconciler, "_query_tasks", lambda limit, cursor=None: (rows, None))
    held = set()

    async def hold(task_id, snapshot):
        if task_id in held:
            return "already_held"
        held.add(task_id)
        return "raised"

    sweep = task_reconciler.PendingCatchUp(grace_seconds=86400, cutoff_seconds=30 * 86400,
                                           max_per_sweep=5, pages_per_sweep=1)
    first = asyncio.run(sweep.sweep(hold, now=now.timestamp()))
    second = asyncio.run(sweep.sweep(hold, now=now.timestamp()))
    assert first["raised"] == 1
    assert first["raised_ids"] == ["ent_eligible"]
    assert first["past_cutoff_ids"] == ["ent_cutoff"]
    assert second["raised"] == 0
    assert held == {"ent_eligible"}


def test_cloud_only_does_not_disable_record_only_catch_up(monkeypatch):
    monkeypatch.setenv("APIS_CLOUD_ONLY", "1")
    now = datetime(2026, 12, 26, tzinfo=timezone.utc)
    rows = [("ent_old", {"status": "pending", "created_at": (now - timedelta(days=2)).isoformat(),
                         "updated_at": (now - timedelta(days=2)).isoformat()})]
    monkeypatch.setattr(task_reconciler, "_query_tasks", lambda limit, cursor=None: (rows, None))
    calls = []

    async def hold(task_id, snapshot):
        calls.append(task_id)
        return "raised"

    sweep = task_reconciler.PendingCatchUp(grace_seconds=86400, cutoff_seconds=30 * 86400)
    assert asyncio.run(sweep.sweep(hold, now=now.timestamp()))["raised"] == 1
    assert calls == ["ent_old"]


def test_attempt_cap_resumes_inside_page(monkeypatch):
    now = datetime(2026, 12, 26, tzinfo=timezone.utc)
    stamp = (now - timedelta(days=2)).isoformat()
    rows = [(f"ent_{index}", {"status": "pending", "created_at": stamp,
                              "updated_at": stamp}) for index in range(3)]
    monkeypatch.setattr(task_reconciler, "_query_tasks", lambda limit, cursor=None: (rows, None))
    attempts = []

    async def hold(task_id, snapshot):
        attempts.append(task_id)
        return "hold_error" if task_id == "ent_0" else "raised"

    sweep = task_reconciler.PendingCatchUp(max_per_sweep=1)
    reports = [asyncio.run(sweep.sweep(hold, now=now.timestamp())) for _ in range(3)]
    assert [report["attempted"] for report in reports] == [1, 1, 1]
    assert attempts == ["ent_0", "ent_1", "ent_2"]


def test_hold_path_creates_one_checkpoint_and_no_run(monkeypatch):
    monkeypatch.setenv("APIS_CLOUD_ONLY", "1")
    state = {"status": "pending", "assigned_to": "cicada", "tags": ["code"], "title": "Work"}
    revision = [0]
    checkpoints = []
    monkeypatch.setattr(apis, "fetch_task_record", lambda task_id: {
        "snapshot": state.copy(), "provenance": {"blocked_reason": "obs_hold"},
        "entity_version": f"v{revision[0]}",
    })
    monkeypatch.setattr(apis, "_record_snapshot", lambda record: record["snapshot"] if record else None)
    monkeypatch.setattr(apis, "_canonical_assignee", lambda value: value)
    monkeypatch.setattr(apis, "_noowner_tags", lambda snapshot: snapshot["tags"])
    monkeypatch.setattr(apis, "_routing_tags", lambda snapshot: snapshot["tags"])
    monkeypatch.setattr(apis, "_resolve_skill", lambda *a, **kw: "cicada")
    monkeypatch.setattr(apis.build_delivery, "tracking_run_id", lambda snapshot: None)
    monkeypatch.setattr(apis, "_fly_run_refusal_reason", lambda *a: "")
    monkeypatch.setattr(apis, "checkpoints_for_task", lambda *a, **kw: checkpoints.copy())
    monkeypatch.setattr(apis, "query_all_entities", lambda *a, **kw: [])
    monkeypatch.setattr(apis, "_task_gate_context", lambda snapshot: (
        "cicada", "local_edit", object(),
        apis.GateDecision(apis.GateAction.AUTO_EXECUTE, apis.BlastRadius.LOW,
                          0.99, 0.85, "policy", "normally automatic"),
    ))

    async def unchanged(*args, **kwargs):
        return True

    async def proven(*args):
        return apis.fetch_task_record("ent_old")

    def set_field(task_id, field, value, **kwargs):
        assert kwargs["expected_version"] == f"v{revision[0]}"
        state[field] = value
        revision[0] += 1
        return SimpleNamespace(ok=True, version=f"v{revision[0]}")

    def write_brief(**kwargs):
        checkpoints.append({"task_entity_id": kwargs["task_entity_id"]})
        return "ent_brief"

    monkeypatch.setattr(apis, "_task_status_still", unchanged)
    monkeypatch.setattr(apis, "set_task_field_if_version", set_field)
    monkeypatch.setattr(apis, "_prove_gate_hold", proven)
    monkeypatch.setattr(apis, "fetch_entity_user_id", lambda *a: "usr_test")
    monkeypatch.setattr(apis, "_gate_hold_write_details", lambda *a: ("Work", "Summary", None))
    monkeypatch.setattr(apis, "write_checkpoint_brief", write_brief)
    monkeypatch.setattr(apis, "fetch_checkpoint_record", lambda *a: {"snapshot": checkpoints[0]})
    monkeypatch.setattr(apis, "_checkpoint_authority_state", lambda *a: "current")
    monkeypatch.setattr(apis, "dispatch_task", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("dispatch called")))
    listed = state.copy()
    assert asyncio.run(apis.hold_old_pending_task("ent_old", listed)) == "raised"
    assert asyncio.run(apis.hold_old_pending_task("ent_old", listed)) == "not_pending_or_unreadable"
    assert state["status"] == "awaiting_approval"
    assert len(checkpoints) == 1


def test_existing_run_refuses_hold(monkeypatch):
    state = {"status": "pending", "assigned_to": "cicada", "tags": ["code"]}
    monkeypatch.setattr(apis, "fetch_task_record", lambda task_id: {"snapshot": state})
    monkeypatch.setattr(apis, "_record_snapshot", lambda record: record["snapshot"])
    monkeypatch.setattr(apis, "_canonical_assignee", lambda value: value)
    monkeypatch.setattr(apis, "_noowner_tags", lambda snapshot: snapshot["tags"])
    monkeypatch.setattr(apis, "_routing_tags", lambda snapshot: snapshot["tags"])
    monkeypatch.setattr(apis, "_resolve_skill", lambda *a, **kw: "cicada")
    monkeypatch.setattr(apis.build_delivery, "tracking_run_id", lambda snapshot: None)
    monkeypatch.setattr(apis, "_fly_run_refusal_reason", lambda *a: "")
    monkeypatch.setattr(apis, "checkpoints_for_task", lambda *a, **kw: [])
    monkeypatch.setattr(apis, "query_all_entities", lambda *a, **kw: [
        {"snapshot": {"native_session_id": "ent_old:created-0"}}
    ])
    assert asyncio.run(apis.hold_old_pending_task("ent_old", state)) == "run_present"
