"""Effect tests for the coordinator's daily, read-only stall scan."""

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest


MODULE = Path(__file__).with_name("daily_stall_scan.py")
NOW = datetime(2026, 12, 26, 8, 0, tzinfo=timezone.utc)


@pytest.fixture
def scan():
    spec = importlib.util.spec_from_file_location("daily_stall_scan", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def row(ident, **fields):
    return {"entity_id": ident, "snapshot": fields}


def test_owned_task_stall_and_fresh_observation(scan):
    old = "2026-12-23T08:00:00Z"
    fresh = "2026-12-26T07:00:00Z"
    tasks = [
        {**row("ent_stalled", title="Stalled", priority="urgent", current_owner="cicada", status="in_progress"), "last_observation_at": old},
        {**row("ent_fresh", title="Fresh", priority="high", current_owner="pavo", status="in_progress"), "last_observation_at": fresh},
    ]
    findings = scan.scan_owned_tasks(tasks, NOW)
    assert len(findings) == 1
    assert "ent_stalled" in findings[0] and "cicada" in findings[0]


def test_held_step_inherits_goal_approval(scan):
    tasks = [row("ent_step", title="Step", owner="cicada", status="awaiting_approval", goal_entity_id="ent_goal")]
    goals = {"ent_goal": row("ent_goal", status="approved")}
    findings = scan.scan_approved_holds(tasks, goals)
    assert len(findings) == 1
    assert "ent_step" in findings[0] and "cicada" in findings[0]


def test_open_pr_without_review_or_push(scan):
    prs = [{"number": 1916, "title": "Waiting", "user": {"login": "author"},
            "created_at": "2026-12-15T00:00:00Z", "updated_at": "2026-12-15T00:00:00Z"}]
    findings = scan.scan_prs("owner/repo", prs, lambda number: [],
                            lambda number: "2026-12-15T00:00:00Z", NOW)
    assert len(findings) == 1
    assert "1916" in findings[0] and "author" in findings[0]
    old_review = lambda number: [{"submitted_at": "2026-12-15T12:00:00Z"}]
    assert len(scan.scan_prs("owner/repo", prs, old_review,
                            lambda number: "2026-12-15T00:00:00Z", NOW)) == 1


def test_empty_fly_build_without_run_record(scan):
    receipts = {"owner/repo#42": {"status": "no_changes", "commit": "", "run_id": "", "owner": "cicada"}}
    findings = scan.scan_fly_receipts(receipts)
    assert len(findings) == 1
    assert "owner/repo#42" in findings[0] and "cicada" in findings[0]


def test_query_fails_closed_at_row_bound(scan):
    reader = object.__new__(scan.NeotomaRead)
    calls = []

    def read(path, body):
        calls.append(body)
        return {"entities": [row(f"ent_{body['offset'] + i}") for i in range(scan.PAGE)]}

    reader.read = read
    with pytest.raises(RuntimeError, match="reached 500 rows"):
        reader.query("task", {"priority": {"op": "eq", "value": "high"}})
    assert len(calls) == 10
    assert all(call["snapshot_filters"]["priority"]["value"] == "high" for call in calls)


def test_zero_report_is_not_trusted_without_known_stall(scan, monkeypatch, tmp_path):
    class Reader:
        def query(self, kind, filters):
            return []

    ledger = tmp_path / "ledger.json"
    ledger.write_text('{"deliveries": {}}')
    monkeypatch.setenv("ATELES_STALL_REPOS", "owner/repo")
    monkeypatch.setattr(scan, "NeotomaRead", Reader)
    monkeypatch.setattr(scan, "gh_pages", lambda path: [])
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    with pytest.raises(RuntimeError, match="zero findings unverified"):
        scan.run(NOW)
