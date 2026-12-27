"""Late lifecycle writes and missing checkpoint recovery, using fakes only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import apis  # noqa: E402
import reissue_held_checkpoints as cli  # noqa: E402
from lib.daemon_runtime.gating import BlastRadius, ExecutionPolicy, GateAction, GateDecision
from lib.daemon_runtime.neotoma_transient import RETRY_PAUSES_SECONDS
from lib.daemon_runtime import gating


def task(status="awaiting_approval", reason="gate reason", observation="obs-hold", observed_at="2026-01-01T00:00:00Z"):
    return {
        "entity_id": "ent_task",
        "entity_type": "task",
        "provenance": {"blocked_reason": observation},
        "last_observation_at": observed_at,
        "snapshot": {"status": status, "blocked_reason": reason, "title": "Generic task", "confidence": 0.7},
    }


@pytest.fixture
def recovery(monkeypatch):
    state = {"task": task(), "checkpoints": [], "writes": 0, "reads": 0}
    policy = ExecutionPolicy(entity_id="policy", loaded=True)
    decision = GateDecision(
        action=GateAction.CHECKPOINT, blast_radius=BlastRadius.HIGH,
        confidence=0.7, threshold=0.85, policy_id="policy", reason="gate reason",
    )

    def fetch(_id):
        state["reads"] += 1
        return state["task"]

    def write(**kwargs):
        state["writes"] += 1
        assert kwargs["idempotency_context"] == "hold-obs-hold"
        state["checkpoints"] = [{
            "entity_id": "ent_brief",
            "snapshot": {"status": "awaiting_operator", "task_entity_id": "ent_task"},
        }]
        return "ent_brief"

    monkeypatch.setattr(apis, "fetch_task_record", fetch)
    monkeypatch.setattr(apis, "checkpoints_for_task", lambda _id, strict: state["checkpoints"])
    monkeypatch.setattr(apis, "_task_gate_context", lambda _snapshot: ("cicada", "open_or_merge_pr", policy, decision))
    monkeypatch.setattr(apis, "fetch_entity_user_id", lambda _id: "tenant")
    monkeypatch.setattr(apis, "write_checkpoint_brief", write)
    monkeypatch.setattr(apis, "fetch_checkpoint_record", lambda _id: state["checkpoints"][0])
    monkeypatch.setattr(apis, "_checkpoint_authority_state", lambda _id, _record: "current")
    return state, decision, policy


def test_missing_gate_checkpoint_is_raised_once_and_read_back(recovery):
    state, _, _ = recovery
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "raised"
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "held_with_checkpoint"
    assert state["writes"] == 1
    assert state["reads"] >= 3


@pytest.mark.parametrize("status", ["awaiting_operator", "rejected"])
def test_existing_brief_for_hold_is_skipped_even_with_different_summary(recovery, status):
    state, _, _ = recovery
    state["task"]["snapshot"]["title"] = "Renamed task after the live hold"
    state["checkpoints"] = [{
        "entity_id": "ent_live_brief", "created_at": "2026-01-01T00:01:00Z",
        "snapshot": {
            "status": status, "task_entity_id": "ent_task",
            "title": "PLAN checkpoint: Original task [ent_task] #holdidentity",
            "plan_summary": "Live gate: scorer's explanation and trigger",
        },
    }]

    outcome = apis._reconcile_missing_checkpoint("ent_task", apply=True)

    assert outcome == ("held_with_checkpoint" if status == "awaiting_operator" else "skipped_by_reason")
    assert state["writes"] == 0
    assert len(state["checkpoints"]) == 1


def test_renamed_task_with_stale_brief_is_not_duplicated(recovery, monkeypatch):
    state, _, _ = recovery
    state["task"]["snapshot"]["title"] = "Renamed after the live hold"
    state["checkpoints"] = [{
        "entity_id": "ent_live_brief", "created_at": "2026-01-01T00:01:00Z",
        "snapshot": {
            "status": "awaiting_operator", "task_entity_id": "ent_task",
            "title": "PLAN checkpoint: Original title [ent_task] #holdidentity",
        },
    }]
    monkeypatch.setattr(apis, "_checkpoint_authority_state", lambda *_args: "stale")

    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "unreconstructable"
    assert state["writes"] == 0
    assert len(state["checkpoints"]) == 1


def test_fresh_hold_is_skipped_and_old_hold_is_raised(recovery):
    state, _, _ = recovery
    now = datetime(2026, 11, 18, tzinfo=timezone.utc)
    state["task"] = task(observed_at=(now - timedelta(seconds=30)).isoformat())
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True, now=now) == "skipped_fresh"
    assert state["writes"] == 0
    state["task"] = task(observed_at=(now - timedelta(seconds=apis.HELD_CHECKPOINT_SWEEP_MIN_AGE_SECONDS + 1)).isoformat())
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True, now=now) == "raised"
    assert state["writes"] == 1


def test_sweep_age_floor_exceeds_proof_window():
    assert apis.HELD_CHECKPOINT_SWEEP_MIN_AGE_SECONDS >= 120
    assert apis.HELD_CHECKPOINT_WRITE_RETRY_BUDGET_SECONDS == (
        apis.CHECKPOINT_WRITE_ATTEMPT_TIMEOUT_SECONDS * (len(RETRY_PAUSES_SECONDS) + 1)
        + sum(RETRY_PAUSES_SECONDS)
    )
    assert (apis.HELD_CHECKPOINT_SWEEP_MIN_AGE_SECONDS - apis.GATE_HOLD_PROOF_SECONDS
            >= apis.HELD_CHECKPOINT_WRITE_RETRY_BUDGET_SECONDS
            + apis.HELD_CHECKPOINT_SWEEP_SAFETY_MARGIN_SECONDS)


def test_in_flight_hold_is_counted_without_a_write(recovery, monkeypatch):
    state, _, _ = recovery
    monkeypatch.setattr(apis, "query_entities", lambda *a, **kw: {
        "entities": [{"entity_id": "ent_task"}], "total": 1,
    })
    with apis._gate_hold_proving("ent_task"):
        counts, _ = apis.sweep_missing_gate_checkpoints(apply=True)
    assert counts["skipped_in_flight"] == 1
    assert state["writes"] == 0


def test_fresh_hold_is_counted_without_a_write(recovery, monkeypatch):
    state, _, _ = recovery
    state["task"] = task(observed_at=datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(apis, "query_entities", lambda *a, **kw: {
        "entities": [{"entity_id": "ent_task"}], "total": 1,
    })
    counts, _ = apis.sweep_missing_gate_checkpoints(apply=True)
    assert counts["skipped_fresh"] == 1
    assert state["writes"] == 0


@pytest.mark.parametrize("status", ["cancelled", "declined", "done", "routed", "executing", "blocked", "failed"])
def test_stale_hold_reason_on_nonheld_task_never_creates_authority(recovery, status):
    state, _, _ = recovery
    state["task"] = task(status)
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "skipped_by_reason"
    assert state["writes"] == 0


def test_status_change_before_write_is_skipped(recovery, monkeypatch):
    state, _, _ = recovery
    reads = iter([task(), task("cancelled")])
    monkeypatch.setattr(apis, "fetch_task_record", lambda _id: next(reads))
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "skipped_by_reason"
    assert state["writes"] == 0


def test_non_gate_hold_is_reported_without_write(recovery):
    state, _, _ = recovery
    state["task"] = task(reason="session hold")
    state["task"]["snapshot"].pop("confidence")
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "skipped_by_reason"
    assert state["writes"] == 0


def test_unreconstructable_hold_is_reported_without_write(recovery):
    state, _, _ = recovery
    state["task"] = task(observation="")
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "unreconstructable"
    assert state["writes"] == 0


def test_unstored_producer_score_is_not_guessed(recovery):
    state, _, _ = recovery
    state["task"]["snapshot"].pop("confidence")
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "unreconstructable"
    assert state["writes"] == 0


def test_unreadable_checkpoint_collection_denies(recovery, monkeypatch):
    state, _, _ = recovery
    monkeypatch.setattr(apis, "checkpoints_for_task", lambda _id, strict: None)
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "unreconstructable"
    assert state["writes"] == 0


@pytest.mark.parametrize("status", [
    "rejected", "approved_no_release", "approved",
    "approved_requires_fresh_approval",
])
def test_answered_checkpoint_is_not_reopened(recovery, status):
    state, _, _ = recovery
    state["checkpoints"] = [{
        "entity_id": "ent_approved",
        "created_at": "2026-01-01T00:01:00Z",
        "snapshot": {"status": status, "task_entity_id": "ent_task",
                     "resolved_dispatched": status == "approved"},
    }]
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "skipped_by_reason"
    assert state["writes"] == 0


def test_superseded_checkpoint_allows_recovery(recovery):
    state, _, _ = recovery
    state["checkpoints"] = [{
        "entity_id": "ent_retired", "created_at": "2026-01-01T00:01:00Z",
        "snapshot": {"status": "superseded", "task_entity_id": "ent_task"},
    }]
    assert apis._reconcile_missing_checkpoint("ent_task", apply=False) == "candidate"


def test_answer_landing_during_sweep_blocks_write(recovery, monkeypatch):
    state, _, _ = recovery
    reads = 0

    def checkpoints(_id, *, strict):
        nonlocal reads
        reads += 1
        if reads == 1:
            return []
        return [{"entity_id": "ent_answer", "created_at": "2026-01-01T00:01:00Z",
                 "snapshot": {"status": "rejected", "task_entity_id": "ent_task"}}]

    monkeypatch.setattr(apis, "checkpoints_for_task", checkpoints)
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "skipped_by_reason"
    assert state["writes"] == 0


def test_answer_between_hold_and_later_task_update_is_not_reopened(recovery, monkeypatch):
    state, _, _ = recovery
    state["task"] = task(observed_at="2026-01-01T00:02:00Z")
    state["checkpoints"] = [{
        "entity_id": "ent_answer", "created_at": "2026-01-01T00:01:00Z",
        "snapshot": {"status": "rejected", "task_entity_id": "ent_task"},
    }]
    monkeypatch.setattr(apis, "read_authenticated_checkpoint_authorization", lambda *_a: None)
    monkeypatch.setattr(apis, "fetch_entity_observations_strict", lambda _id: [
        {"id": "obs-hold", "observed_at": "2026-01-01T00:00:00Z"},
    ])
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "skipped_by_reason"
    assert state["writes"] == 0


def test_answer_to_previous_hold_does_not_block_current_hold(recovery, monkeypatch):
    state, _, _ = recovery
    state["task"] = task(observed_at="2026-01-01T00:02:00Z")
    state["checkpoints"] = [{
        "entity_id": "ent_old_answer", "created_at": "2025-12-31T23:59:00Z",
        "snapshot": {"status": "rejected", "task_entity_id": "ent_task"},
    }]
    monkeypatch.setattr(apis, "read_authenticated_checkpoint_authorization", lambda *_a: None)
    monkeypatch.setattr(apis, "fetch_entity_observations_strict", lambda _id: [
        {"id": "obs-hold", "observed_at": "2026-01-01T00:00:00Z"},
    ])
    assert apis._reconcile_missing_checkpoint("ent_task", apply=False) == "candidate"
    assert state["writes"] == 0


def test_successful_write_without_readback_is_not_reported_raised(recovery, monkeypatch):
    state, _, _ = recovery
    monkeypatch.setattr(apis, "fetch_checkpoint_record", lambda _id: None)
    assert apis._reconcile_missing_checkpoint("ent_task", apply=True) == "unreconstructable"
    assert state["writes"] == 1


def test_sweep_page_size_and_time_budget(recovery, monkeypatch):
    state, _, _ = recovery
    requested = []
    monkeypatch.setattr(apis, "query_entities", lambda *a, **kw: (
        requested.append(kw) or {"entities": [{"entity_id": "ent_task"}] * 3, "total": 8}
    ))
    tick = iter([0, 0, 46])
    candidates = []
    counts, next_offset = apis.sweep_missing_gate_checkpoints(
        apply=False, offset=2, clock=lambda: next(tick), candidates=candidates,
    )
    assert requested[0]["limit"] == apis.HELD_CHECKPOINT_SWEEP_PAGE_SIZE
    assert requested[0]["offset"] == 2
    assert requested[0]["updated_since"]
    assert counts["scanned"] == 1
    assert counts["candidates"] == 1
    assert candidates == [{"task_id": "ent_task", "action": "would_raise_checkpoint"}]
    assert next_offset == 3  # resume at the unprocessed row on the next pass
    assert state["writes"] == 0


def test_partial_query_page_is_unknown_not_empty(recovery, monkeypatch):
    state, _, _ = recovery
    monkeypatch.setattr(apis, "query_entities", lambda *a, **kw: {
        "entities": [{"entity_id": "ent_task"}], "total": 5, "has_more": False,
    })
    counts, next_offset = apis.sweep_missing_gate_checkpoints(apply=True)
    assert counts["unreconstructable"] == 1
    assert counts["scanned"] == 0
    assert next_offset == 0
    assert state["writes"] == 0


def test_unreconstructable_hold_warns_once_then_debug(recovery, monkeypatch, caplog):
    state, _, _ = recovery
    state["task"] = task(observation="")
    monkeypatch.setattr(apis, "query_entities", lambda *a, **kw: {
        "entities": [{"entity_id": "ent_task"}], "total": 1,
    })
    apis._held_checkpoint_unreconstructable_warned.clear()
    with caplog.at_level("DEBUG"):
        apis.sweep_missing_gate_checkpoints(apply=True)
        apis.sweep_missing_gate_checkpoints(apply=True)
    messages = [record.message for record in caplog.records
                if record.levelname == "WARNING" and "cannot reconstruct task" in record.message]
    assert len(messages) == 1
    assert state["writes"] == 0


def test_one_shot_dry_run_reports_counts_without_titles(monkeypatch, capsys):
    called = []

    def sweep(**kwargs):
        called.append(kwargs["apply"])
        kwargs["candidates"].append({"task_id": "ent_task", "action": "would_raise_checkpoint"})
        return {"scanned": 1, "candidates": 1, "unreconstructable": 0}, 1

    monkeypatch.setattr(cli, "sweep_missing_gate_checkpoints", sweep)
    monkeypatch.setattr(sys, "argv", ["reissue_held_checkpoints.py", "--gate-hold-only"])
    assert cli.main() == 0
    assert called == [False]
    output = capsys.readouterr().out
    assert '"candidates": 1' in output
    assert '"action": "would_raise_checkpoint"' in output
    assert "Generic task" not in output


def test_gate_hold_cli_dry_run_exits_one_on_unreconstructable(monkeypatch, capsys):
    monkeypatch.setattr(cli, "sweep_missing_gate_checkpoints", lambda **_kw: (
        {"unreconstructable": 1, "scanned": 1}, 0
    ))
    monkeypatch.setattr(sys, "argv", ["reissue_held_checkpoints.py", "--gate-hold-only"])
    assert cli.main() == 1
    assert '"unreconstructable": 1' in capsys.readouterr().out


def test_gate_hold_cli_summary_counts_unreconstructable_skip_reasons(
    recovery, monkeypatch, capsys
):
    state, _, _ = recovery
    state["task"] = task(observation="")
    monkeypatch.setattr(apis, "query_entities", lambda *a, **kw: {
        "entities": [{"entity_id": "ent_task"}], "total": 1,
    })
    monkeypatch.setattr(sys, "argv", ["reissue_held_checkpoints.py", "--gate-hold-only"])

    assert cli.main() == 1

    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary["skip_reasons"]["hold_observation_missing"] == 1
    assert summary["counts"]["unreconstructable"] == 1
    assert state["writes"] == 0


def test_gate_hold_recovery_has_one_cli_entry_point():
    assert not Path(apis.__file__).with_name("held_checkpoint_sweep.py").exists()


def test_terminal_sweep_closes_only_finished_task_holds(monkeypatch):
    rows = [
        {"entity_id": "ent_done_hold", "snapshot": {"status": "awaiting_operator", "task_entity_id": "ent_done"}},
        {"entity_id": "ent_live_hold", "snapshot": {"status": "awaiting_operator", "task_entity_id": "ent_live"}},
        {"entity_id": "ent_unknown_hold", "snapshot": {"status": "awaiting_operator", "task_entity_id": "ent_unknown"}},
    ]
    statuses = {"ent_done": "done", "ent_live": "in_progress"}
    retired = []
    monkeypatch.setattr(apis, "query_entities", lambda *_a, **_kw: {"entities": rows, "total": len(rows)})
    monkeypatch.setattr(apis, "fetch_task_record", lambda task_id: (
        {"entity_id": task_id, "entity_type": "task", "snapshot": {"status": statuses[task_id]}}
        if task_id in statuses else None
    ))
    monkeypatch.setattr(apis, "fetch_checkpoint_record", lambda checkpoint_id: next(
        row for row in rows if row["entity_id"] == checkpoint_id
    ))
    monkeypatch.setattr(apis, "supersede_checkpoint", lambda checkpoint_id, **kwargs: (
        retired.append((checkpoint_id, kwargs)) or True
    ))

    dry_counts, dry_rows = apis.sweep_terminal_task_checkpoints(apply=False)
    assert dry_counts["would_close"] == 1
    assert retired == []
    assert dry_rows == [{"checkpoint_id": "ent_done_hold", "task_id": "ent_done", "task_status": "done"}]

    counts, _ = apis.sweep_terminal_task_checkpoints(apply=True)
    assert counts["closed"] == 1
    assert counts["unknown"] == 1
    assert retired[0][0] == "ent_done_hold"
    assert "done" in retired[0][1]["reason"]


def test_past_due_report_never_closes_a_hold(monkeypatch):
    monkeypatch.setattr(apis, "query_entities", lambda *_a, **_kw: {
        "entities": [{"entity_id": "ent_hold", "snapshot": {
            "status": "awaiting_operator", "task_entity_id": "ent_task"}}],
        "total": 1,
    })
    monkeypatch.setattr(apis, "fetch_task_record", lambda _id: {
        "entity_id": "ent_task", "entity_type": "task",
        "snapshot": {"status": "awaiting_approval", "title": "Review task", "due_date": "2026-01-01"},
    })
    monkeypatch.setattr(apis, "supersede_checkpoint", lambda *_a, **_kw: pytest.fail("report wrote a checkpoint"))

    counts, rows = apis.report_past_due_checkpoints(now=datetime(2026, 1, 2, tzinfo=timezone.utc))

    assert counts == {"scanned": 1, "past_due": 1, "unknown": 0}
    assert rows[0]["task_title"] == "Review task"


def test_terminal_retirement_records_reason_before_status(monkeypatch):
    record = {
        "entity_id": "ent_hold",
        "entity_type": "checkpoint_brief",  # vocab-ok: existing persisted checkpoint wire type
        "entity_version": "v1",
        "snapshot": {"status": "awaiting_operator", "reason": "gate hold"},
    }
    monkeypatch.setattr(gating, "fetch_checkpoint_record", lambda _id: record)
    monkeypatch.setattr(gating, "NEOTOMA_BEARER_TOKEN", True)

    class Response:
        def raise_for_status(self):
            return None

    def correct(_url, *, json, **_kwargs):
        assert json["expected_version"] == "v1"
        assert json["field"] == "reason"
        record["snapshot"]["reason"] = json["value"]
        record["entity_version"] = "v2"
        return Response()

    def transition(_id, **kwargs):
        assert kwargs["expected_version"] == "v2"
        assert "done" in record["snapshot"]["reason"]
        record["snapshot"]["status"] = kwargs["status"]
        return True

    monkeypatch.setattr(gating.httpx, "post", correct)
    monkeypatch.setattr(gating, "_transition_checkpoint_status", transition)

    assert gating.supersede_checkpoint(
        "ent_hold", handler="apis", reason="task is terminal with status done", record_reason=True
    )
    assert record["snapshot"]["status"] == "superseded"


def test_terminal_retirement_refuses_unmaterialized_reason(monkeypatch):
    record = {
        "entity_id": "ent_hold",
        "entity_type": "checkpoint_brief",  # vocab-ok: existing persisted checkpoint wire type
        "entity_version": "v1",
        "snapshot": {"status": "awaiting_operator", "reason": "gate hold"},
    }
    monkeypatch.setattr(gating, "fetch_checkpoint_record", lambda _id: record)
    monkeypatch.setattr(gating, "NEOTOMA_BEARER_TOKEN", True)

    class Response:
        def raise_for_status(self):
            return None

    monkeypatch.setattr(gating.httpx, "post", lambda *_a, **_kw: Response())
    monkeypatch.setattr(
        gating, "_transition_checkpoint_status",
        lambda *_a, **_kw: pytest.fail("status changed without a recorded reason"),
    )

    assert not gating.supersede_checkpoint(
        "ent_hold", handler="apis", reason="task is terminal with status done", record_reason=True
    )


def test_terminal_sweep_rejects_partial_page(monkeypatch):
    monkeypatch.setattr(apis, "query_entities", lambda *_a, **_kw: {
        "entities": [{"entity_id": "ent_hold", "snapshot": {
            "status": "awaiting_operator", "task_entity_id": "ent_task"}}],
        "total": 2,
    })
    monkeypatch.setattr(apis, "fetch_task_record", lambda _id: pytest.fail("partial page was used"))

    counts, candidates = apis.sweep_terminal_task_checkpoints(apply=True)

    assert counts["unknown"] == 1
    assert candidates == []
