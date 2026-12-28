"""Late lifecycle writes and missing checkpoint recovery, using fakes only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import apis  # noqa: E402
import reissue_held_checkpoints as cli  # noqa: E402
from lib.daemon_runtime.gating import BlastRadius, ExecutionPolicy, GateAction, GateDecision
from lib.daemon_runtime.neotoma_transient import RETRY_PAUSES_SECONDS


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


def test_terminal_sweep_lists_only_finished_task_holds_and_writes_nothing(monkeypatch):
    rows = [
        {"entity_id": "ent_done_hold", "snapshot": {"status": "awaiting_operator", "task_entity_id": "ent_done"}},
        {"entity_id": "ent_live_hold", "snapshot": {"status": "awaiting_operator", "task_entity_id": "ent_live"}},
        {"entity_id": "ent_unknown_hold", "snapshot": {"status": "awaiting_operator", "task_entity_id": "ent_unknown"}},
    ]
    statuses = {"ent_done": "done", "ent_live": "executing", "ent_unknown": "awaiting_approval"}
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

    counts, found = apis.sweep_terminal_task_checkpoints()
    assert counts == {"scanned": 3, "would_close": 1, "unknown": 0}
    assert found == [{"checkpoint_id": "ent_done_hold", "task_id": "ent_done", "task_status": "done"}]
    assert retired == []  # the report never writes


@pytest.mark.parametrize("finished", ["superseded", "declined"])
def test_terminal_sweep_reports_superseded_and_declined_with_their_own_status(monkeypatch, finished):
    rows = [
        {"entity_id": "ent_fin_hold", "snapshot": {"status": "awaiting_operator", "task_entity_id": "ent_fin"}},
        {"entity_id": "ent_live_hold", "snapshot": {"status": "awaiting_operator", "task_entity_id": "ent_live"}},
    ]
    statuses = {"ent_fin": finished, "ent_live": "executing"}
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

    counts, found = apis.sweep_terminal_task_checkpoints()
    assert counts == {"scanned": 2, "would_close": 1, "unknown": 0}
    assert found == [{"checkpoint_id": "ent_fin_hold", "task_id": "ent_fin", "task_status": finished}]
    assert retired == []  # the report never writes


@pytest.mark.parametrize("unreadable", ["row", "task", "status"])
def test_terminal_sweep_unreadable_middle_row_lists_nothing(monkeypatch, unreadable):
    rows = [
        {"entity_id": f"hold_{index}", "snapshot": {"status": "awaiting_operator", "task_entity_id": f"task_{index}"}}
        for index in range(3)
    ]
    if unreadable == "row":
        rows[1] = None
    retired = []
    monkeypatch.setattr(apis, "query_entities", lambda *_a, **_kw: {"entities": rows, "total": 3})
    monkeypatch.setattr(apis, "fetch_task_record", lambda task_id: (
        None if unreadable == "task" and task_id == "task_1" else
        {"snapshot": {"status": "unrecognized" if unreadable == "status" and task_id == "task_1" else "done"}}
    ))
    monkeypatch.setattr(apis, "supersede_checkpoint", lambda checkpoint_id, **_kw: retired.append(checkpoint_id) or True)

    counts, candidates = apis.sweep_terminal_task_checkpoints()

    assert counts["unknown"] == 1
    assert counts["scanned"] == 3
    assert candidates == []
    assert retired == []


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
    assert rows == [{"checkpoint_id": "ent_hold", "task_id": "ent_task",
                     "due_date": "2026-01-01", "task_status": "awaiting_approval"}]
    assert "task_title" not in rows[0] and "Review task" not in json.dumps(rows)


def test_terminal_sweep_rejects_partial_page(monkeypatch):
    monkeypatch.setattr(apis, "query_entities", lambda *_a, **_kw: {
        "entities": [{"entity_id": "ent_hold", "snapshot": {
            "status": "awaiting_operator", "task_entity_id": "ent_task"}}],
        "total": 2,
    })
    monkeypatch.setattr(apis, "fetch_task_record", lambda _id: pytest.fail("partial page was used"))

    counts, candidates = apis.sweep_terminal_task_checkpoints()

    assert counts["unknown"] == 1
    assert candidates == []


@pytest.mark.parametrize("has_more", [1, 0, "true", "false", None])
@pytest.mark.parametrize("report", ["terminal", "past_due"])
def test_held_checkpoint_reports_reject_non_boolean_has_more(monkeypatch, has_more, report):
    row_count = apis.HELD_CHECKPOINT_SWEEP_PAGE_SIZE if has_more == 1 else 1
    rows = [_brief(index) for index in range(row_count)]
    total = row_count + 1 if has_more == 1 else row_count
    monkeypatch.setattr(apis, "query_entities", lambda *_a, **_kw: {
        "entities": rows, "total": total, "has_more": has_more,
    })
    monkeypatch.setattr(apis, "fetch_task_record", lambda _id: {"snapshot": {
        "status": "done" if report == "terminal" else "awaiting_approval",
        "due_date": "2026-01-01",
    }})

    if report == "terminal":
        counts, listed = apis.sweep_terminal_task_checkpoints()
        assert counts["would_close"] == 0
    else:
        counts, listed = apis.report_past_due_checkpoints(
            now=datetime(2026, 1, 2, tzinfo=timezone.utc)
        )
        assert counts["past_due"] == 0
    assert counts["unknown"] == 1
    assert listed == []


def _brief(index, status="awaiting_operator"):
    return {"entity_id": f"hold_{index}", "snapshot": {
        "status": status, "task_entity_id": f"task_{index}"}}


@pytest.mark.parametrize("fault", ["task_unreadable", "task_status_missing", "task_status_not_text",
                                   "task_status_unrecognized", "brief_status_missing",
                                   "brief_status_other", "due_date_malformed", "due_date_not_text",
                                   "row_not_a_mapping"])
def test_past_due_report_lists_nothing_when_any_row_is_unknown(monkeypatch, fault):
    rows = [_brief(0), _brief(1)]
    if fault == "brief_status_missing":
        rows[1]["snapshot"].pop("status")
    elif fault == "brief_status_other":
        rows[1]["snapshot"]["status"] = "resolved"
    elif fault == "row_not_a_mapping":
        rows[1] = None
    monkeypatch.setattr(apis, "query_entities", lambda *_a, **_kw: {"entities": rows, "total": len(rows)})

    def fetch(task_id):
        if fault == "task_unreadable" and task_id == "task_1":
            raise RuntimeError("task read failed")
        snapshot = {"status": "awaiting_approval", "due_date": "2026-01-01"}
        if task_id == "task_1":
            if fault == "task_status_missing":
                snapshot.pop("status")
            elif fault == "task_status_not_text":
                snapshot["status"] = 7
            elif fault == "task_status_unrecognized":
                snapshot["status"] = "unrecognized"
            elif fault == "due_date_malformed":
                snapshot["due_date"] = "next week"
            elif fault == "due_date_not_text":
                snapshot["due_date"] = 20260101
        return {"snapshot": snapshot}

    monkeypatch.setattr(apis, "fetch_task_record", fetch)
    counts, listed = apis.report_past_due_checkpoints(now=datetime(2026, 1, 2, tzinfo=timezone.utc))
    assert counts["unknown"] == 1 and counts["past_due"] == 0
    assert listed == []


@pytest.mark.parametrize("mode", ["--terminal-holds", "--past-due-holds"])
def test_hold_cli_prints_nothing_from_earlier_pages_when_a_later_page_is_unknown(monkeypatch, capsys, mode):
    page_size = cli.HELD_CHECKPOINT_SWEEP_PAGE_SIZE
    first = [{"checkpoint_id": "hold_early", "task_status": "done"}]

    def page(*, offset):
        if offset == 0:
            return {"scanned": page_size, "unknown": 0, "would_close": 1, "past_due": 1}, first
        return {"scanned": 1, "unknown": 1, "would_close": 0, "past_due": 0}, []

    monkeypatch.setattr(cli, "sweep_terminal_task_checkpoints", page)
    monkeypatch.setattr(cli, "report_past_due_checkpoints", page)
    monkeypatch.setattr(sys, "argv", ["reissue_held_checkpoints.py", mode])
    assert cli.main() == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(lines) == 1 and "counts" in lines[0] and lines[0]["counts"]["unknown"] == 1


def test_past_due_cli_exits_unknown_and_lists_nothing_for_an_unrecognised_task_status(
    monkeypatch, capsys
):
    rows = [_brief(0), _brief(1)]
    monkeypatch.setattr(apis, "query_entities", lambda *_a, **_kw: {"entities": rows, "total": 2})
    monkeypatch.setattr(apis, "fetch_task_record", lambda task_id: {"snapshot": {
        "status": "unrecognized" if task_id == "task_1" else "awaiting_approval",
        "due_date": "2020-01-01"}})
    monkeypatch.setattr(sys, "argv", ["reissue_held_checkpoints.py", "--past-due-holds"])
    assert cli.main() == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(lines) == 1 and lines[0]["counts"]["unknown"] == 1 and "task_id" not in lines[0]


def test_past_due_cli_lists_every_page_when_all_are_known(monkeypatch, capsys):
    page_size = cli.HELD_CHECKPOINT_SWEEP_PAGE_SIZE

    def page(*, offset):
        row = {"checkpoint_id": f"hold_{offset}", "task_id": "t", "due_date": "2026-01-01",
               "task_status": "awaiting_approval"}
        if offset == 0:
            return {"scanned": page_size, "unknown": 0, "past_due": 1}, [row]
        return {"scanned": 1, "unknown": 0, "past_due": 1}, [row]

    monkeypatch.setattr(cli, "report_past_due_checkpoints", page)
    monkeypatch.setattr(sys, "argv", ["reissue_held_checkpoints.py", "--past-due-holds"])
    assert cli.main() == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line.get("checkpoint_id") for line in lines[:-1]] == ["hold_0", f"hold_{page_size}"]


@pytest.mark.parametrize("mode", ["--terminal-holds", "--past-due-holds"])
def test_hold_cli_listing_exception_is_unknown(monkeypatch, capsys, mode):
    def unreadable(*_a, **_kw):
        raise RuntimeError("listing read failed")

    monkeypatch.setattr(apis, "query_entities", unreadable)
    monkeypatch.setattr(sys, "argv", ["reissue_held_checkpoints.py", mode])
    assert cli.main() == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["counts"]["unknown"] == 1


def test_terminal_cli_lists_holds_and_rejects_apply(monkeypatch, capsys):
    monkeypatch.setattr(cli, "sweep_terminal_task_checkpoints", lambda *, offset: (
        {"scanned": 1, "would_close": 1, "unknown": 0},
        [{"checkpoint_id": "hold_0", "task_status": "done"}],
    ) if offset == 0 else pytest.fail("unexpected sweep call"))
    monkeypatch.setattr(apis, "supersede_checkpoint", lambda *_a, **_kw: pytest.fail("report wrote a hold"))
    monkeypatch.setattr(sys, "argv", ["reissue_held_checkpoints.py", "--terminal-holds"])
    assert cli.main() == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows[0]["checkpoint_id"] == "hold_0"
    assert rows[-1] == {"applied": False, "counts": {"scanned": 1, "would_close": 1, "unknown": 0}}

    for mode in ("--terminal-holds", "--past-due-holds"):
        monkeypatch.setattr(sys, "argv", ["reissue_held_checkpoints.py", mode, "--apply"])
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        assert exit_info.value.code == 2


def test_daemon_sweep_never_retires_terminal_holds(monkeypatch):
    calls = []
    monkeypatch.setattr(apis.cloud_only, "skip_catch_up", lambda *_a: False)
    monkeypatch.setattr(apis, "sweep_missing_gate_checkpoints", lambda *, apply, offset: (
        calls.append(offset) or {"scanned": 0}, 0
    ))
    monkeypatch.setattr(apis, "sweep_terminal_task_checkpoints", lambda **_kw: pytest.fail("daemon ran the terminal sweep"))
    monkeypatch.setattr(apis, "supersede_checkpoint", lambda *_a, **_kw: pytest.fail("daemon retired a hold"))

    class StopSweep(Exception):
        pass

    async def to_thread(func, **kwargs):
        return func(**kwargs)

    async def stop(_seconds):
        raise StopSweep

    monkeypatch.setattr(apis.asyncio, "to_thread", to_thread)
    monkeypatch.setattr(apis.asyncio, "sleep", stop)
    with pytest.raises(StopSweep):
        asyncio.run(apis.held_checkpoint_sweep())
    assert calls == [0]
