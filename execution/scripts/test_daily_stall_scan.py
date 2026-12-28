"""Effect tests for the coordinator's daily, read-only stall scan."""

import http.server
import importlib.util
import json
import threading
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
    return {"entity_id": ident, "last_observation_at": RECENT, "snapshot": fields}


def tasks_of(scan, *rows):
    return [scan.read_task(one, NOW) for one in rows]


def receipts_of(scan, receipts, now=NOW):
    return [scan.read_receipt(key, entry, now) for key, entry in receipts.items()]


def test_owned_tasks_are_windowed_and_unowned_are_counted(scan):
    tasks = [
        {**row("ent_recent", priority="high", status="in_progress", owner="pavo"), "last_observation_at": RECENT},
        {**row("ent_window", priority="urgent", status="open", owner="cicada"), "last_observation_at": "2026-12-23T08:00:00Z"},
        {**row("ent_oldest", priority="high", status="open", owner="cicada"), "last_observation_at": "2026-12-01T08:00:00Z"},
        {**row("ent_older", priority="high", status="open", owner="cicada"), "last_observation_at": OLD},
        {**row("ent_unowned", priority="high", status="open"), "last_observation_at": OLD},
    ]
    findings = scan.scan_owned_tasks(tasks_of(scan, *tasks), NOW)
    assert len(findings) == 3
    assert any("ent_window" in line and "owner=cicada" in line for line in findings)
    assert any("owner=cicada" in line and "count=2" in line and "ent_oldest" in line for line in findings)
    assert any("owner=unknown" in line and "count=1" in line for line in findings)
    assert all("ent_recent" not in line for line in findings)


def test_held_approval_uses_only_recorded_task_or_goal_id(scan):
    tasks = [row("ent_direct", status="held", owner="cicada"),
             row("ent_goal_task", status="awaiting_approval", goal_id="ent_goal"),
             row("ent_blocked", status="blocked", goal_id="ent_goal")]
    approvals = [scan.read_approval(row("ent_a", status="approved", task_entity_id="ent_direct")),
                 scan.read_approval(row("ent_b", status="approved", goal_entity_id="ent_goal"))]
    findings = scan.scan_approved_holds(tasks_of(scan, *tasks), approvals)
    assert len(findings) == 2
    assert any("ent_direct" in line for line in findings)
    assert any("ent_goal_task" in line for line in findings)
    assert all("ent_blocked" not in line for line in findings)


def test_receipts_report_outcomes_with_run_ids_and_validate_all_entries(scan):
    receipts = {
        "owner/repo#task:ent_task": {"status": "no_changes", "run_id": "fly-1", "task_id": "ent_task",
                                     "recorded_at": NOW.timestamp() - 3600},
        "older": {"status": "launching", "run_id": "fly-2", "recorded_at": NOW.timestamp() - 7 * 3600},
        "fresh": {"status": "launching", "recorded_at": NOW.timestamp() - 3600},
        "done": {"status": "opened", "recorded_at": NOW.timestamp() - 3600},
    }
    owned = {"ent_task": tasks_of(scan, row("ent_task", owner="cicada"))[0]}
    findings = scan.scan_receipts(receipts_of(scan, receipts), owned)
    assert len(findings) == 2
    assert any("ent_task" in line and "owner=cicada" in line for line in findings)
    assert any("older" in line and "owner=ateles dev" in line for line in findings)
    with pytest.raises(RuntimeError, match="status"):
        receipts_of(scan, {"bad": {"status": "unlisted", "recorded_at": NOW.timestamp()}})
    with pytest.raises(RuntimeError, match="time"):
        receipts_of(scan, {"bad": {"status": "opened", "recorded_at": "bad"}})


def test_old_receipts_have_one_summary_line(scan):
    receipts = {str(i): {"status": status, "recorded_at": NOW.timestamp() - 9 * 86400}
                for i, status in enumerate(("not_delivered", "push_failed", "pr_failed", "clone_failed", "unknown"))}
    findings = scan.scan_receipts(receipts_of(scan, receipts), {})
    assert len(findings) == 1
    assert "count=5" in findings[0]


def fake_server(scan, rows):
    calls = []

    def read(path, body):
        assert path == "/entities/query"
        calls.append(body)
        assert body["limit"] == 200
        assert body["offset"] <= scan.MAX_ROWS
        def matches(item, key, rule):
            value = (item.get("found_by") or item["snapshot"]).get(key)
            if rule["op"] == "eq":
                return value == rule["value"]
            if rule["op"] == "in":
                return value in rule["value"]
            raise AssertionError(f"unsupported filter {rule['op']}")

        assert body["sort_by"] == "entity_id"
        selected = sorted((item for item in rows[body["entity_type"]]
                           if all(matches(item, key, rule) for key, rule in body["snapshot_filters"].items())),
                          key=lambda item: item["entity_id"])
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
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    findings = scan.run(NOW)
    assert any("ent_held_0" in line for line in findings)
    assert any("ent_held_1" in line for line in findings)
    assert len(calls) == 43


def test_receipt_written_during_scan_uses_ledger_read_time(scan, monkeypatch, tmp_path):
    calls = fake_server(scan, {"task": [], "checkpoint_brief": []})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"deliveries": {"new": {
        "status": "not_delivered", "recorded_at": NOW.timestamp() + 60}}}))
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)

    class LaterDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=tz) + scan.timedelta(seconds=120)

    monkeypatch.setattr(scan, "datetime", LaterDateTime)
    findings = scan.run(NOW)
    monkeypatch.undo()
    assert any("FLY new" in line for line in findings)
    assert calls
    near = receipts_of(scan, {"near": {"status": "not_delivered", "recorded_at": NOW.timestamp() + 300}})
    assert scan.scan_receipts(near, {}) == ["FLY near owner=ateles dev status=not_delivered"]
    with pytest.raises(RuntimeError, match="time"):
        receipts_of(scan, {"far": {"status": "opened", "recorded_at": NOW.timestamp() + 301}})


def test_large_held_and_approval_history_are_bounded(scan, monkeypatch, tmp_path):
    held = [row(f"ent_held_{i}", status="held", **({"title": str(i)} if i > 4 else {}))
            for i in range(2300)]
    briefs = [row(f"ent_brief_{i}", status="approved", task_entity_id=(f"ent_held_{i}" if i < 5
                  else f"ent_absent_{i}")) for i in range(5000)]
    calls = fake_server(scan, {"task": held, "checkpoint_brief": briefs})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text('{"deliveries": {}}')
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    findings = scan.run(NOW)
    assert len([line for line in findings if "approval already covers" in line]) == 5
    held_calls = [call for call in calls if call["snapshot_filters"].get("status", {}).get("value") == "held"
                  and "priority" not in call["snapshot_filters"]]
    assert len(held_calls) == 12
    approval_calls = [call for call in calls if call["entity_type"] == "checkpoint_brief"]  # vocab-ok: live record type
    assert all("task_entity_id" in call["snapshot_filters"] or "goal_entity_id" in call["snapshot_filters"]
               for call in approval_calls)
    assert len(approval_calls) <= 24


def test_query_retries_a_row_that_changes_while_it_is_read(scan):
    changed = [row("ent_0001", status="done")]
    reader, offsets = reader_over(scan, lambda n, offset: (changed, 1) if n == 0 else ([], 0))
    assert reader.query("task", HELD) == []
    assert offsets == [0, 0]


def reader_over(scan, answers):
    """A reader whose nth read gets answers(n, offset) as (rows, total)."""
    reader = object.__new__(scan.NeotomaRead)
    offsets = []

    def read(path, body):
        rows, total = answers(len(offsets), body["offset"])
        offsets.append(body["offset"])
        return {"entities": rows[body["offset"]:body["offset"] + body["limit"]], "total": total}

    reader.read = read
    return reader, offsets


HELD = {"status": {"op": "eq", "value": "held"}}


def held_rows(*numbers):
    return [row(f"ent_{number:04}", status="held") for number in numbers]


def test_query_retries_when_the_total_moves(scan):
    before, after = held_rows(*range(201)), held_rows(*range(200))
    reader, offsets = reader_over(scan, lambda n, offset: (before, 201) if n == 0 else (after, 200))
    assert len(reader.query("task", HELD)) == 200
    assert offsets == [0, 199, 0]


def test_query_retries_a_page_shift_that_keeps_the_total(scan):
    """One row leaves the first page while another joins at the end."""
    before = held_rows(*range(201))
    after = held_rows(*range(5), *range(6, 202))
    reader, offsets = reader_over(scan, lambda n, offset: (before, 201) if n == 0 else (after, 201))
    assert reader.query("task", HELD) == after
    assert offsets == [0, 199, 0, 199]


def test_query_fails_when_rows_shift_on_every_try(scan):
    def answers(n, offset):
        return held_rows(*range(n, n + 201)), 201

    reader, offsets = reader_over(scan, answers)
    with pytest.raises(RuntimeError, match="in each of 3 tries"):
        reader.query("task", HELD)
    assert offsets == [0, 199] * 3


@pytest.mark.parametrize("bad", [
    None, "ent_1", {}, {"entity_id": "ent_1"}, {"entity_id": "ent_1", "snapshot": None},
    {"entity_id": "ent_1", "snapshot": []}, {"entity_id": "ent_1", "snapshot": {}},
    {"entity_id": "ent_1", "snapshot": {"status": "done"}}, {"snapshot": {"status": "held"}},
    {"entity_id": 7, "snapshot": {"status": "held"}}, {"entity_id": "", "snapshot": {"status": "held"}},
    {"entity_id": " ", "snapshot": {"status": "held"}}, {"entity_id": "ent_1\n", "snapshot": {"status": "held"}},
])
def test_unreadable_row_ends_the_scan(scan, bad):
    reader, _ = reader_over(scan, lambda n, offset: ([bad], 1))
    with pytest.raises(RuntimeError, match="snapshot|has no ID|did not match in each of 3 tries"):
        reader.query("task", HELD)


@pytest.mark.parametrize("kind", ["task", "checkpoint_brief"])  # vocab-ok: live record type
def test_unreadable_row_leaves_no_partial_report(scan, monkeypatch, tmp_path, capsys, kind):
    rows = {"task": [row("ent_held", status="held", owner="cicada")],
            "checkpoint_brief": [row("ent_brief", status="approved", task_entity_id="ent_held")]}  # vocab-ok: live record type
    fake_server(scan, rows)
    clean = scan.NeotomaRead.read

    def read(self, path, body=None):
        answer = clean(self, path, body)
        if body["entity_type"] == kind and answer["entities"]:
            answer["entities"] = [{"entity_id": answer["entities"][0]["entity_id"]}]
        return answer

    monkeypatch.setattr(scan.NeotomaRead, "read", read)
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"deliveries": {"bad": {"status": "no_changes", "recorded_at": time.time()}}}))
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    run = scan.run
    monkeypatch.setattr(scan, "run", lambda now, probe: run(NOW, probe))
    assert scan.main([]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "STALL SCAN UNKNOWN" in printed.err and "snapshot" in printed.err


def good_world():
    return {
        "tasks": [row("ent_held", status="held", owner="cicada", goal_id="ent_goal")],
        "briefs": [row("ent_brief", status="approved", task_entity_id="ent_held")],
        "ledger": {"deliveries": {"one": {"status": "no_changes", "task_id": "ent_held",
                                            "recorded_at": time.time()}}},
    }


def report(scan, monkeypatch, tmp_path, capsys, world):
    """Run the command itself. Returns exit code, output and error text."""
    fake_server(scan, {"task": world["tasks"], "checkpoint_brief": world["briefs"]})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps(world["ledger"]))
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    run = scan.run
    monkeypatch.setattr(scan, "run", lambda now, probe: run(NOW, probe))
    code = scan.main([])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


JUNK = [None, "", " ", "text", 7, True, [], ["a"], {}, {"a": 1}]
BLANK = [None, "", " "]
ANY_TEXT = [*BLANK, "text"]
FULL_TASK = {"current_owner": "a", "assigned_to": "b", "owner": "c", "goal_entity_id": "ent_g", "goal_id": "ent_h",
             "last_observation_at": RECENT}
TASK_FIELDS = {**dict.fromkeys(("current_owner", "assigned_to", "owner", "goal_entity_id", "goal_id"), ANY_TEXT),
               "last_observation_at": [None]}
APPROVAL_FIELDS = {"status": ["text"], "task_entity_id": ANY_TEXT, "goal_entity_id": ANY_TEXT}
RECEIPT_FIELDS = {"status": [], "task_id": ANY_TEXT, "recorded_at": [7]}
# Every variant a report treats differently, so a value is also checked where the report would skip it.
TASKS = {f"{state} {priority} {seen[:10]}": {**row("ent_t", **FULL_TASK, status=state, priority=priority),
                                            "last_observation_at": seen, "created_at": seen}
         for state in ("held", "open") for priority in ("high", "low") for seen in (RECENT, OLD)
         if (state, priority) != ("open", "low")}
APPROVALS = {status: row("ent_a", status=status, task_entity_id="ent_t", goal_entity_id="ent_g")
             for status in ("approved", "superseded", "awaiting_operator")}
RECEIPTS = {f"{status} {age}": {"status": status, "task_id": "ent_t", "age": age}
            for status in ("opened", "launching", "no_changes") for age in (60, 9 * 86400)}


def damaged(record, outer, field, junk):
    """A copy with one bad value. The fake server still finds it by its good values if the record itself is bad."""
    copy = json.loads(json.dumps(record))
    (copy if outer else copy["snapshot"])[field] = junk
    return {**copy, "found_by": record["snapshot"]} if outer else copy


def same(one, other):
    return type(one) is type(other) and one == other


def check(scan, monkeypatch, tmp_path, capsys, world, accepted, what):
    with monkeypatch.context() as patched:
        code, out, err = report(scan, patched, tmp_path, capsys, world)
    if accepted:
        assert code == 0 and out and not err, (what, err)
        assert "owner= " not in out
    else:
        assert (code, out) == (1, ""), (what, out)
        assert err.startswith("STALL SCAN UNKNOWN: ") and err.count("\n") == 1, (what, err)


@pytest.mark.parametrize("variant", TASKS)
def test_every_value_of_every_task_is_checked(scan, monkeypatch, tmp_path, capsys, variant):
    places = [(False, field, good) for field, good in TASK_FIELDS.items()]
    places += [(True, "last_observation_at", [None]), (True, "created_at", [None]), (True, "entity_id", []),
               (True, "snapshot", [])]
    for outer, field, good in places:
        for junk in JUNK:
            world = {**good_world(), "tasks": [damaged(TASKS[variant], outer, field, junk)]}
            check(scan, monkeypatch, tmp_path, capsys, world, any(same(junk, one) for one in good), (field, junk))


@pytest.mark.parametrize("variant", APPROVALS)
def test_every_value_of_every_approval_is_checked(scan, monkeypatch, tmp_path, capsys, variant):
    places = [(False, field, good) for field, good in APPROVAL_FIELDS.items()] + [(True, "entity_id", []), (True, "snapshot", [])]
    for outer, field, good in places:
        for junk in JUNK:
            world = {**good_world(), "tasks": [TASKS["held high 2026-12-15"]],
                     "briefs": [damaged(APPROVALS[variant], outer, field, junk)]}
            check(scan, monkeypatch, tmp_path, capsys, world, any(same(junk, one) for one in good), (field, junk))


@pytest.mark.parametrize("variant", RECEIPTS)
def test_every_value_of_every_receipt_is_checked(scan, monkeypatch, tmp_path, capsys, variant):
    for field, good in RECEIPT_FIELDS.items():
        for junk in JUNK:
            receipt = dict(RECEIPTS[variant])
            receipt["recorded_at"] = time.time() - receipt.pop("age")
            world = good_world()
            world["ledger"]["deliveries"]["two"] = {**receipt, field: junk}
            check(scan, monkeypatch, tmp_path, capsys, world, any(same(junk, one) for one in good), (field, junk))


@pytest.mark.parametrize("place", ["ledger", "deliveries", "receipt"])
def test_an_unreadable_ledger_leaves_no_partial_report(scan, monkeypatch, tmp_path, capsys, place):
    for junk in JUNK:
        world = good_world()
        if place == "ledger":
            world["ledger"] = junk
        elif place == "deliveries":
            world["ledger"]["deliveries"] = junk
        else:
            world["ledger"]["deliveries"]["two"] = junk
        check(scan, monkeypatch, tmp_path, capsys, world, place == "deliveries" and same(junk, {}), junk)


def test_a_task_time_must_exist_and_not_be_in_the_future(scan):
    for damage in ({"last_observation_at": None}, {"last_observation_at": "2026-12-27T00:00:00Z"},
                   {"created_at": "2999-01-01T00:00:00Z"}, {"last_observation_at": "2026-12-20T00:00:00"}):
        with pytest.raises(RuntimeError, match="time"):
            scan.read_task({**row("ent_1", status="held"), **damage}, NOW)
    during = {**row("ent_1", status="held"), "last_observation_at": "2026-12-26T08:05:00Z"}
    assert scan.read_task(during, NOW).ident == "ent_1"


def test_either_goal_on_a_task_can_be_covered(scan):
    task = tasks_of(scan, row("ent_t", status="held", owner="cicada", goal_entity_id="ent_g", goal_id="ent_h"))
    for goal in ("ent_g", "ent_h"):
        approval = scan.read_approval(row("ent_a", status="approved", goal_entity_id=goal))
        assert scan.scan_approved_holds(task, [approval]) == [
            "HOLD ent_t owner=cicada approval already covers task or goal"]


def test_only_an_approved_record_covers_a_hold(scan, monkeypatch, tmp_path, capsys):
    for status, covered in (("approved", True), ("superseded", False), ("awaiting_operator", False),
                            ("approved_no_release", False)):
        world = good_world()
        world["briefs"][0]["snapshot"]["status"] = status
        with monkeypatch.context() as patched:
            code, out, _ = report(scan, patched, tmp_path, capsys, world)
        assert code == 0
        assert ("HOLD ent_held owner=cicada" in out) is covered


def test_an_unforeseen_error_is_one_line_and_no_report(scan, monkeypatch, capsys):
    def broken(now, probe):
        raise KeyError("unforeseen")

    monkeypatch.setattr(scan, "run", broken)
    assert scan.main([]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.startswith("STALL SCAN UNKNOWN: KeyError")


def test_every_finding_names_an_owner(scan, monkeypatch, tmp_path):
    tasks = [{**row("ent_old", priority="high", status="open", owner="cicada"), "last_observation_at": OLD},
             {**row("ent_unowned", priority="high", status="open"), "last_observation_at": OLD},
             row("ent_held", status="held"), row("ent_low", status="held", priority="low", owner="pavo")]
    fake_server(scan, {"task": tasks, "checkpoint_brief": [  # vocab-ok: live record type
        row("ent_brief", status="approved", task_entity_id="ent_held")]})
    recorded = time.time()
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"deliveries": {
        "new": {"status": "no_changes", "recorded_at": recorded},
        "old": {"status": "no_changes", "recorded_at": recorded - 9 * 86400},
        "held-low": {"status": "no_changes", "task_id": "ent_low", "recorded_at": recorded},
        "old-owned": {"status": "no_time", "task_id": "ent_old", "recorded_at": recorded - 8 * 86400},
        "old-unowned": {"status": "no_time", "task_id": "ent_unowned", "recorded_at": recorded - 8 * 86400}}}))
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    findings = scan.run(NOW)
    assert all("owner=" in line for line in findings), findings
    assert "FLY owner=ateles dev older than 7d count=2 oldest=old" in findings
    assert "FLY owner=cicada older than 7d count=1 oldest=old-owned" in findings
    assert "FLY held-low owner=pavo status=no_changes" in findings
    assert any(line.startswith("HOLD ent_held owner=unknown") for line in findings)


def test_query_rejects_missing_total_short_page_and_duplicate_rows(scan):
    reader = object.__new__(scan.NeotomaRead)
    reader.read = lambda path, body: {"entities": [], "total": 0}
    assert reader.query("task", HELD) == []
    reader.read = lambda path, body: {"entities": []}
    with pytest.raises(RuntimeError, match="total.*task"):
        reader.query("task", HELD)
    reader.read = lambda path, body: {"entities": [], "total": scan.MAX_ROWS + 1}
    with pytest.raises(RuntimeError, match=f"exceeds {scan.MAX_ROWS}"):
        reader.query("task", HELD)
    for rows, total in ((held_rows(1), 201), (held_rows(1, 1), 2), (held_rows(2, 1), 2)):
        reader.read = lambda path, body, rows=rows, total=total: {"entities": rows, "total": total}
        with pytest.raises(RuntimeError, match="in each of 3 tries"):
            reader.query("task", HELD)


def test_zero_report_is_not_trusted_without_known_stall(scan, monkeypatch, tmp_path):
    calls = fake_server(scan, {"task": [], "checkpoint_brief": []})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text('{"deliveries": {}}')
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    with pytest.raises(RuntimeError, match="zero findings unverified"):
        scan.run(NOW)
    assert calls


def test_a_probe_never_turns_an_empty_report_into_an_all_clear(scan, monkeypatch, tmp_path):
    calls = fake_server(scan, {"task": [], "checkpoint_brief": []})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text('{"deliveries": {}}')
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    stalled = {**row("ent_probe", priority="high", status="open", owner="cicada"), "last_observation_at": OLD}
    for answer, reason in ((stalled, "missed by filtered query"), ({**stalled, "last_observation_at": RECENT}, "no longer"),
                           ({**stalled, "snapshot": None}, "snapshot")):
        monkeypatch.setattr(scan.NeotomaRead, "entity", lambda self, ident, answer=answer: answer)
        with pytest.raises(RuntimeError, match=reason):
            scan.run(NOW, "ent_probe")
    assert calls


def test_zero_sections_show_checked_rows_when_another_section_has_finding(scan, monkeypatch, tmp_path):
    calls = fake_server(scan, {"task": [row("ent_held", status="held", owner="cicada")],
                               "checkpoint_brief": [row("ent_brief", status="approved", task_entity_id="ent_held")]})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text('{"deliveries": {}}')
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    findings = scan.run(NOW)
    assert "TASK 0, checked 0 rows" in findings
    assert "FLY 0, checked 0 rows" in findings
    assert len(calls) == 15


def test_time_limit_aborts_without_partial_report(scan):
    with pytest.raises(RuntimeError, match="exceeded 5 minutes; report incomplete"):
        with scan.scan_limit(0.01):
            time.sleep(0.05)


def test_token_is_never_sent_to_a_redirect_target(scan, monkeypatch):
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.path, self.headers.get("Authorization"), self.headers.get("User-Agent")))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("localhost", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("NEOTOMA_BASE_URL", f"http://localhost:{server.server_address[1]}")
        monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "synthetic-token")
        with pytest.raises(RuntimeError, match="302"):
            object.__new__(scan.NeotomaRead).read("/entities/query", {})
    finally:
        server.shutdown()
        server.server_close()
    assert [path for path, _, _ in seen] == ["/entities/query"]
    assert seen[0][1] == "Bearer synthetic-token"
    assert not seen[0][2].startswith("Python-urllib")


PRODUCTION = "https://memory.example.org"


@pytest.mark.parametrize("base, production", [
    ("", PRODUCTION), ("https://", PRODUCTION), ("https://dev.example.org", PRODUCTION),
    ("https://other.example.org", PRODUCTION), ("https://127.0.0.1", PRODUCTION), ("https://[::1]", PRODUCTION),
    ("https://2130706433", PRODUCTION), ("https://memory.example.org.", PRODUCTION),
    ("https://memory.example.org:8443", PRODUCTION), ("https://memory.example.org/dev", PRODUCTION),
    ("https://user@memory.example.org", PRODUCTION), ("https://memory%2eexample.org", PRODUCTION),
    (PRODUCTION, ""), ("https://", "https://"), ("http://localhost:3080", "http://localhost:3080"),
])
def test_only_the_named_production_server_is_read(scan, monkeypatch, base, production):
    monkeypatch.setenv("NEOTOMA_BASE_URL", base)
    monkeypatch.setenv("NEOTOMA_PROD_BASE_URL", production)
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "synthetic-token")
    with pytest.raises(RuntimeError):
        scan.NeotomaRead()


def test_the_named_production_server_is_accepted(scan, monkeypatch):
    monkeypatch.setenv("NEOTOMA_BASE_URL", PRODUCTION + "/")
    monkeypatch.setenv("NEOTOMA_PROD_BASE_URL", PRODUCTION)
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "synthetic-token")
    scan.NeotomaRead()
