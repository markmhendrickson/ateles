"""Effect tests for the coordinator's daily, read-only stall scan."""

import importlib.util
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

MODULE = Path(__file__).with_name("daily_stall_scan.py")
NOW = datetime(2026, 12, 26, 8, 0, tzinfo=timezone.utc)
RECENT = "2026-12-26T07:00:00Z"
OLD = "2026-12-15T00:00:00Z"


@pytest.fixture
def scan():
    spec = importlib.util.spec_from_file_location("daily_stall_scan", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def row(ident, **fields):
    return {"entity_id": ident, "snapshot": fields}


def test_owned_tasks_are_windowed_and_unowned_are_counted(scan):
    tasks = [
        {**row("ent_recent", priority="high", status="in_progress", owner="pavo"), "last_observation_at": RECENT},
        {**row("ent_window", priority="urgent", status="open", owner="cicada"), "last_observation_at": "2026-12-23T08:00:00Z"},
        {**row("ent_oldest", priority="high", status="open", owner="cicada"), "last_observation_at": "2026-12-01T08:00:00Z"},
        {**row("ent_older", priority="high", status="open", owner="cicada"), "last_observation_at": OLD},
        {**row("ent_unowned", priority="high", status="open"), "last_observation_at": OLD},
    ]
    findings = scan.scan_owned_tasks(tasks, NOW)
    assert len(findings) == 3
    assert any("ent_window" in line and "owner=cicada" in line for line in findings)
    assert any("owner=cicada" in line and "count=2" in line and "ent_oldest" in line for line in findings)
    assert any("owner=unknown" in line and "count=1" in line for line in findings)
    assert all("ent_recent" not in line for line in findings)


def test_held_approval_uses_only_recorded_task_or_goal_id(scan):
    tasks = [row("ent_direct", status="held", owner="cicada"),
             row("ent_goal_task", status="awaiting_approval", goal_id="ent_goal"),
             row("ent_blocked", status="blocked", goal_id="ent_goal")]
    findings = scan.scan_approved_holds(tasks, {"ent_direct", "ent_goal"})
    assert len(findings) == 2
    assert any("ent_direct" in line for line in findings)
    assert any("ent_goal_task" in line for line in findings)
    assert all("ent_blocked" not in line for line in findings)


def test_prs_use_list_updated_at_and_skip_drafts(scan):
    prs = [
        {"number": 1, "user": {"login": "author"}, "updated_at": "2026-12-23T08:00:00Z", "draft": False},
        {"number": 2, "user": {"login": "author"}, "updated_at": OLD, "draft": False},
        {"number": 3, "user": {"login": "author"}, "updated_at": "2026-12-01T00:00:00Z", "draft": False},
        {"number": 4, "user": {"login": "author"}, "updated_at": OLD, "draft": True},
        {"number": 5, "user": {"login": "author"}, "updated_at": RECENT, "draft": False},
    ]
    findings = scan.scan_prs("owner/repo", prs, NOW)
    assert len(findings) == 2
    assert any("#1" in line and "owner=author" in line for line in findings)
    assert any("owner=author" in line and "count=2" in line and "#3" in line for line in findings)
    assert all("#4" not in line for line in findings)


def test_receipts_report_outcomes_with_run_ids_and_validate_all_entries(scan):
    receipts = {
        "owner/repo#task:ent_task": {"status": "no_changes", "run_id": "fly-1", "task_id": "ent_task",
                                     "recorded_at": NOW.timestamp() - 3600},
        "older": {"status": "launching", "run_id": "fly-2", "recorded_at": NOW.timestamp() - 7 * 3600},
        "fresh": {"status": "launching", "recorded_at": NOW.timestamp() - 3600},
        "done": {"status": "opened", "recorded_at": NOW.timestamp() - 3600},
    }
    findings = scan.scan_fly_receipts(receipts, {"ent_task": row("ent_task", owner="cicada")}, NOW)
    assert len(findings) == 2
    assert any("ent_task" in line and "owner=cicada" in line for line in findings)
    assert any("older" in line and "owner=ateles dev" in line for line in findings)
    with pytest.raises(RuntimeError, match="status"):
        scan.scan_fly_receipts({"bad": {"status": "unlisted", "recorded_at": NOW.timestamp()}}, {}, NOW)
    with pytest.raises(RuntimeError, match="time"):
        scan.scan_fly_receipts({"bad": {"status": "opened", "recorded_at": "bad"}}, {}, NOW)


def test_old_receipts_have_one_summary_line(scan):
    receipts = {str(i): {"status": status, "recorded_at": NOW.timestamp() - 9 * 86400}
                for i, status in enumerate(("not_delivered", "push_failed", "pr_failed", "clone_failed", "unknown"))}
    findings = scan.scan_fly_receipts(receipts, {}, NOW)
    assert len(findings) == 1
    assert "count=5" in findings[0]


def fake_server(scan, rows):
    calls = []

    def read(path, body):
        assert path == "/entities/query"
        calls.append(body)
        assert body["limit"] == 200
        assert body["offset"] <= 2000
        def matches(item, key, rule):
            value = item["snapshot"].get(key)
            if rule["op"] == "eq":
                return value == rule["value"]
            if rule["op"] == "in":
                return value in rule["value"]
            if rule["op"] == "lt":
                return value is not None and value < rule["value"]
            if rule["op"] == "gte":
                return value is not None and value >= rule["value"]
            raise AssertionError(f"unsupported filter {rule['op']}")

        selected = [item for item in rows[body["entity_type"]]
                    if all(matches(item, key, rule) for key, rule in body["snapshot_filters"].items())]
        return {"entities": selected[body["offset"]:body["offset"] + body["limit"]], "total": len(selected)}

    scan.NeotomaRead.__init__ = lambda self: None
    scan.NeotomaRead.read = lambda self, path, body=None: read(path, body)
    return calls


def test_large_scan_paginates_without_per_task_reads(scan, monkeypatch, tmp_path):
    tasks = [{**row(f"ent_open_{i}", priority="high" if i < 1150 else "urgent",
                   status="in_progress", owner="cicada"), "last_observation_at": RECENT}
             for i in range(2300)]
    tasks += [row(f"ent_held_{i}", status="held" if i < 950 else "awaiting_approval", owner="cicada",
                  **({"goal_id": "ent_goal"} if i == 1 else {}))
              for i in range(1900)]
    briefs = [row(f"ent_brief_{i}", status="approved", task_entity_id="ent_held_0" if i == 0 else f"ent_absent_{i}",
                  **({"goal_entity_id": "ent_goal"} if i == 1 else {}))
              for i in range(1529)]
    calls = fake_server(scan, {"task": tasks, "checkpoint_brief": briefs})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"deliveries": {}}))
    monkeypatch.setenv("ATELES_STALL_REPOS", "owner/repo")
    monkeypatch.setattr(scan, "gh_pages", lambda path: [])
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    findings = scan.run(NOW)
    assert any("ent_held_0" in line for line in findings)
    assert any("ent_held_1" in line for line in findings)
    assert len(calls) == 45


def test_receipt_written_during_scan_uses_ledger_read_time(scan, monkeypatch, tmp_path):
    calls = fake_server(scan, {"task": [], "checkpoint_brief": []})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"deliveries": {"new": {
        "status": "not_delivered", "recorded_at": NOW.timestamp() + 60}}}))
    monkeypatch.setenv("ATELES_STALL_REPOS", "owner/repo")
    monkeypatch.setattr(scan, "gh_pages", lambda path: [])
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)

    class LaterDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=tz) + scan.timedelta(seconds=120)

    monkeypatch.setattr(scan, "datetime", LaterDateTime)
    findings = scan.run(NOW)
    assert any("FLY new" in line for line in findings)
    assert calls
    assert scan.scan_fly_receipts({"near": {"status": "not_delivered",
        "recorded_at": NOW.timestamp() + 300}}, {}, NOW) == ["FLY near owner=ateles dev status=not_delivered"]
    with pytest.raises(RuntimeError, match="time"):
        scan.scan_fly_receipts({"far": {"status": "opened",
            "recorded_at": NOW.timestamp() + 301}}, {}, NOW)


def test_large_held_and_approval_history_are_bounded(scan, monkeypatch, tmp_path):
    held = [row(f"ent_held_{i}", status="held", title=("A" if i < 1150 else "H") + str(i))
            for i in range(2296)]
    held += [row(f"ent_untitled_{i}", status="held") for i in range(4)]
    briefs = [row(f"ent_brief_{i}", status="approved", task_entity_id=(f"ent_held_{i}" if i < 5
                  else f"ent_absent_{i}")) for i in range(5000)]
    calls = fake_server(scan, {"task": held, "checkpoint_brief": briefs})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text('{"deliveries": {}}')
    monkeypatch.setenv("ATELES_STALL_REPOS", "owner/repo")
    monkeypatch.setattr(scan, "gh_pages", lambda path: [])
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    findings = scan.run(NOW)
    assert len([line for line in findings if "approval already covers" in line]) == 5
    assert "HOLD 4 tasks without a title not checked" in findings
    approval_calls = [call for call in calls if call["entity_type"] == "checkpoint_brief"]  # vocab-ok: live record type
    assert all("task_entity_id" in call["snapshot_filters"] or "goal_entity_id" in call["snapshot_filters"]
               for call in approval_calls)
    assert len(approval_calls) <= 24


def test_query_retries_a_moving_total_once(scan):
    reader = object.__new__(scan.NeotomaRead)
    calls = []

    def read(path, body):
        calls.append(body["offset"])
        total = 201 if len(calls) <= 2 else 200
        rows = [row(f"ent_{i}") for i in range(200)] if body["offset"] == 0 else []
        return {"entities": rows, "total": total}

    reader.read = read
    assert len(reader.query("task", {"status": {"op": "eq", "value": "held"}})) == 200
    assert calls == [0, 200, 0]


def test_query_fails_after_three_inconsistent_reads(scan):
    reader = object.__new__(scan.NeotomaRead)
    offsets = []

    def read(path, body):
        offsets.append(body["offset"])
        return {"entities": [row("ent_only")] if body["offset"] == 0 else [], "total": 201}

    reader.read = read
    with pytest.raises(RuntimeError, match="after 3 tries"):
        reader.query("task", {"status": {"op": "eq", "value": "held"}})
    assert offsets == [0, 200] * 3


def test_held_title_partition_still_fails_if_over_limit(scan):
    calls = fake_server(scan, {"task": [row(f"ent_{i}", status="held", title="A")
                                        for i in range(2001)], "checkpoint_brief": []})  # vocab-ok: live record type
    with pytest.raises(RuntimeError, match="total exceeds 2000"):
        scan.NeotomaRead().held_tasks("held")
    assert calls[-1]["snapshot_filters"]["title"] == {"op": "lt", "value": "G"}


def test_query_rejects_missing_total_short_page_and_duplicate_rows(scan):
    reader = object.__new__(scan.NeotomaRead)
    filters = {"priority": {"op": "eq", "value": "high"}}
    reader.read = lambda path, body: {"entities": [], "total": 0}
    assert reader.query("task", filters) == []
    reader.read = lambda path, body: {"entities": []}
    with pytest.raises(RuntimeError, match="total.*task"):
        reader.query("task", filters)
    reader.read = lambda path, body: {"entities": [], "total": 2001}
    with pytest.raises(RuntimeError, match="2000"):
        reader.query("task", filters)
    reader.read = lambda path, body: {"entities": [row("ent_one")] if body["offset"] == 0 else [], "total": 201}
    with pytest.raises(RuntimeError, match="unique.*201"):
        reader.query("task", filters)
    reader.read = lambda path, body: {"entities": [row("ent_same")] * 2, "total": 2}
    with pytest.raises(RuntimeError, match="unique.*2"):
        reader.query("task", filters)


def test_zero_report_is_not_trusted_without_known_stall(scan, monkeypatch, tmp_path):
    calls = fake_server(scan, {"task": [], "checkpoint_brief": []})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text('{"deliveries": {}}')
    monkeypatch.setenv("ATELES_STALL_REPOS", "owner/repo")
    monkeypatch.setattr(scan, "gh_pages", lambda path: [])
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    with pytest.raises(RuntimeError, match="zero findings unverified"):
        scan.run(NOW)
    assert calls


def test_zero_sections_show_checked_rows_when_another_section_has_finding(scan, monkeypatch, tmp_path):
    calls = fake_server(scan, {"task": [row("ent_held", status="held", owner="cicada")],
                               "checkpoint_brief": [row("ent_brief", status="approved", task_entity_id="ent_held")]})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text('{"deliveries": {}}')
    monkeypatch.setenv("ATELES_STALL_REPOS", "owner/repo")
    monkeypatch.setattr(scan, "gh_pages", lambda path: [])
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    findings = scan.run(NOW)
    assert "TASK 0, checked 0 rows" in findings
    assert "PR owner/repo 0, checked 0 rows" in findings
    assert "FLY 0, checked 0 rows" in findings
    assert len(calls) == 17


def test_time_limit_aborts_without_partial_report(scan):
    with pytest.raises(RuntimeError, match="exceeded 5 minutes; report incomplete"):
        with scan.scan_limit(0.01):
            time.sleep(0.05)


def test_http_read_sends_user_agent(scan, monkeypatch):
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://prod.example.org")
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "synthetic-token")
    reader = scan.NeotomaRead()
    seen = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self):
            return b"{}"

    def urlopen(request, timeout):
        seen.append(request.get_header("User-agent"))
        return Response()

    monkeypatch.setattr(scan.urllib.request, "urlopen", urlopen)
    reader.read("/entities/query", {})
    assert seen == ["ateles-client/1.0"]
