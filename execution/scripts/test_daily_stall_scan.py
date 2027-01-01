"""Effect tests for the coordinator's daily, read-only stall scan."""

import http.server
import importlib.util
import json
import subprocess
import sys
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


@pytest.mark.parametrize("age", [7 * 3600, 9 * 86400])
def test_a_launch_receipt_counts_until_its_task_is_closed(scan, age):
    def findings(status, state):
        receipts = receipts_of(scan, {"one": {"status": status, "task_id": "ent_t", "recorded_at": NOW.timestamp() - age}})
        tasks = {} if state == "no task" else {"ent_t": tasks_of(scan, row("ent_t", status=state, owner="cicada"))[0]}
        return scan.scan_receipts(receipts, tasks)

    for state in (*scan.CLOSED, " Done "):
        assert findings("launching", state) == [], state
        assert len(findings("no_changes", state)) == 1, state  # a build that failed is reported all the same
    for state in ("executing", "in_progress", "pending", "blocked", "failed", "verified", "held", "someday", None, "no task"):
        assert len(findings("launching", state)) == 1, state


def test_closed_words_are_those_of_the_task_lifecycle(scan):
    from lib.daemon_runtime import task_lifecycle

    assert scan.CLOSED == task_lifecycle.TERMINAL | {
        word for word, state in task_lifecycle._STATUS_SYNONYMS.items() if state in task_lifecycle.TERMINAL}


def test_old_receipts_have_one_summary_line(scan):
    receipts = {str(i): {"status": status, "recorded_at": NOW.timestamp() - 9 * 86400}
                for i, status in enumerate(("not_delivered", "push_failed", "pr_failed", "clone_failed", "unknown"))}
    findings = scan.scan_receipts(receipts_of(scan, receipts), {})
    assert len(findings) == 1
    assert "count=5" in findings[0]


def fake_server(scan, rows):
    """Pages like the real server: no filter, ID order, and a cursor only after a full page. Links come in one answer."""
    calls = []

    def read(path, body):
        if path == "/list_relationships":
            assert body == {"relationship_type": "FOLLOWS", "limit": scan.MAX_ROWS}
            calls.append(body)
            links = rows.get("links", [])
            return {"relationships": links, "total": len(links)}
        assert path == "/entities/query"
        calls.append(body)
        assert set(body) <= {"entity_type", "include_snapshots", "sort_by", "limit", "cursor"}
        assert body["include_snapshots"] is True and body["sort_by"] == "entity_id"
        ordered = sorted(rows[body["entity_type"]], key=lambda item: str(item.get("entity_id")))
        start = int(body.get("cursor", 0))
        page = ordered[start:start + body["limit"]]
        return {"entities": page, "total": len(ordered),
                **({"next_cursor": str(start + body["limit"])} if len(page) == body["limit"] else {})}

    scan.NeotomaRead.__init__ = lambda self: None
    scan.NeotomaRead.read = lambda self, path, body=None: read(path, body)
    return calls


def test_large_scan_paginates_without_per_task_reads(scan, monkeypatch, tmp_path):
    tasks = [row(f"ent_done_{i}", priority="high", status="done", owner="cicada") for i in range(2300)]
    tasks += [row(f"ent_held_{i}", status="held" if i < 1250 else "awaiting_approval", owner="cicada",
                  **({"goal_id": "ent_goal"} if i == 1 else {}))
              for i in range(2500)]
    briefs = [row(f"ent_brief_{i}", status="approved", task_entity_id="ent_held_0" if i == 0 else f"ent_absent_{i}",
                  **({"goal_entity_id": "ent_goal"} if i == 1 else {}))
              for i in range(1500)]
    calls = fake_server(scan, {"task": tasks, "checkpoint_brief": briefs})  # vocab-ok: live record type
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"deliveries": {}}))
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    findings = scan.run(NOW)
    assert [line.split()[1] for line in findings if line.startswith("HOLD")] == ["ent_held_0", "ent_held_1"]
    assert len(calls) == 10 + 4 + 1  # 4,800 tasks; 1,500 approvals fill three pages, so an empty fourth ends the list; the links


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
    just = receipts_of(scan, {"just": {"status": "not_delivered", "recorded_at": NOW.timestamp()}})
    assert scan.scan_receipts(just, {}) == ["FLY just owner=ateles dev status=not_delivered"]
    with pytest.raises(RuntimeError, match="time"):
        receipts_of(scan, {"ahead": {"status": "opened", "recorded_at": NOW.timestamp() + 1}})


def listing(scan, *answers, may_miss=0.0):
    """What the scan reads when the server gives these answers, one per page."""
    reader, left = object.__new__(scan.NeotomaRead), list(answers)
    reader.read = lambda path, body: left.pop(0)
    return reader.every("task", lambda one: scan.read_task(one, NOW), may_miss)


def rows_of(*numbers):
    return [row(f"ent_{number:04}", status="held") for number in numbers]


def test_a_list_must_be_whole_and_in_order(scan, monkeypatch):
    full, tail = rows_of(*range(500)), rows_of(500)
    assert listing(scan, {"entities": [], "total": 0}) == []
    assert len(listing(scan, {"entities": full, "total": 501, "next_cursor": "c"}, {"entities": tail, "total": 501})) == 501
    assert len(listing(scan, {"entities": rows_of(*range(3)), "total": 2})) == 3  # new since the count
    assert len(listing(scan, {"entities": rows_of(*range(99)), "total": 100}, may_miss=0.01)) == 99
    with pytest.raises(RuntimeError, match="ended after 98 of 100"):
        listing(scan, {"entities": rows_of(*range(98)), "total": 100}, may_miss=0.01)
    for answers, reason in (
            ([{"entities": rows_of(1)}], "no total"), ([{"entities": rows_of(1), "total": True}], "no total"),
            ([{"entities": rows_of(1), "total": -1}], "no total"), ([[]], "no rows"), ([{"entities": {}, "total": 1}], "no rows"),
            ([{"entities": rows_of(*range(99)), "total": 100}], "ended after 99 of 100"), ([{"entities": [], "total": 1}], "ended after 0"),
            ([{"entities": full, "total": 500}], "goes on"), ([{"entities": full, "total": 500, "next_cursor": ""}], "goes on"),
            ([{"entities": full, "total": 500, "next_cursor": 7}], "goes on"),
            ([{"entities": tail, "total": 900, "next_cursor": "c"}], "goes on"),
            ([{"entities": rows_of(1, 1), "total": 2}], "out of order"), ([{"entities": rows_of(2, 1), "total": 2}], "out of order"),
            ([{"entities": full, "total": 501, "next_cursor": "c"}, {"entities": rows_of(499), "total": 501}], "out of order")):
        with pytest.raises(RuntimeError, match=reason):
            listing(scan, *answers)
    monkeypatch.setattr(scan, "MAX_ROWS", 500)
    with pytest.raises(RuntimeError, match="exceeds 500 rows"):
        listing(scan, {"entities": full, "total": 501, "next_cursor": "c"}, {"entities": tail, "total": 501})


def test_a_missing_approval_ends_the_scan_and_a_missing_task_is_reported(scan, monkeypatch, tmp_path, capsys):
    clean = fake_server

    def short(kind, by):
        def server(module, rows):
            clean(module, rows)
            read = module.NeotomaRead.read

            def answer(self, path, body=None):
                got = read(self, path, body)
                return {**got, "total": got["total"] + (by if body.get("entity_type") == kind else 0)}

            module.NeotomaRead.read = answer
        return server

    world = {**good_world(), "tasks": [row(f"ent_{n:03}", status="done") for n in range(150)] + good_world()["tasks"],
             "briefs": [row(f"ent_b{n:03}", status="superseded") for n in range(150)] + good_world()["briefs"]}
    brief = "checkpoint_brief"  # vocab-ok: live record type
    for kind, by, code, text in (("task", 1, 0, "TASK list has 1 fewer records than the server counts\n"), ("task", 2, 1, "ended after 151 of 153"),
                                 (brief, 1, 1, "ended after 151 of 152"), ("task", -1, 0, "HOLD ent_held"), (brief, -3, 0, "HOLD ent_held")):
        with monkeypatch.context() as patched:
            patched.setitem(globals(), "fake_server", short(kind, by))
            got, out, err = report(scan, patched, tmp_path, capsys, world)
        assert got == code and text in out + err and bool(out) is not bool(err), (kind, by, out, err)
        assert ("fewer records" in out) is ((kind, by) == ("task", 1))


def test_the_scan_starts_after_eight_in_madrid(scan, monkeypatch, tmp_path):
    fake_server(scan, {"task": [], "checkpoint_brief": []})  # vocab-ok: live record type
    (tmp_path / "ledger.json").write_text('{"deliveries": {}}')
    monkeypatch.setattr(scan, "receipt_file", lambda: tmp_path / "ledger.json")
    for eight in (datetime(2026, 12, 26, 7, 0, tzinfo=timezone.utc), datetime(2026, 7, 1, 6, 0, tzinfo=timezone.utc)):
        for early in (eight, eight + scan.timedelta(seconds=59), eight - scan.timedelta(minutes=1)):
            with pytest.raises(RuntimeError, match="after 08:00"):
                scan.run(early)
        with pytest.raises(RuntimeError, match="zero findings unverified"):
            scan.run(eight + scan.timedelta(minutes=1))


def test_stored_text_cannot_add_lines_or_fields(scan, monkeypatch, tmp_path, capsys):
    bad = "cicada\nTASK forged\r\x1b[31m\u202e\u2028\x9b owner=nobody"
    world = good_world()
    world["tasks"] = [{**row("ent_old\n\x1b", priority="high", status="held", owner=bad), "last_observation_at": "2026-12-23T08:00:00Z"}]
    world["tasks"].append(row("ent_held", status="held", assigned_to=bad))
    world["ledger"]["deliveries"][bad] = {"status": "no_time", "recorded_at": time.time()}
    with monkeypatch.context() as patched:
        code, out, _ = report(scan, patched, tmp_path, capsys, world)
    lines = out.splitlines()
    assert code == 0 and len(lines) == 5 and out.isascii(), lines
    lines.remove("SERIES 0, checked 0 rows")
    assert all(line.isprintable() and line.count("owner=") == 1 for line in lines), lines
    assert "HOLD ent_held owner=cicada TASK forged [31m owner-nobody approval already covers task or goal" in lines
    assert scan.label("\x1b\n") == "unknown"
    world["briefs"][0]["snapshot"]["status"] = bad
    code, out, err = report(scan, monkeypatch, tmp_path, capsys, world)
    assert (code, out) == (1, "") and err.count("\n") == 1 and err[:-1].isprintable()

    def broken(now, probe):
        raise ValueError(bad)

    monkeypatch.setattr(scan, "run", broken)
    assert scan.main([]) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err[:-1].isprintable()


def test_the_record_that_ended_the_scan_is_named(scan):
    for bad, name in (({**row("ent_7"), "snapshot": None}, "ent_7: "), (row("ent_8", owner=["a"]), "ent_8: owner is not text"),
                      (None, "unknown: "), ({"snapshot": {}}, "unknown: ")):
        with pytest.raises(RuntimeError, match="task " + name):
            listing(scan, {"entities": [bad], "total": 1})


@pytest.mark.parametrize("kind", ["task", "checkpoint_brief"])  # vocab-ok: live record type
def test_unreadable_row_leaves_no_partial_report(scan, monkeypatch, tmp_path, capsys, kind):
    rows = {"task": [row("ent_held", status="held", owner="cicada")],
            "checkpoint_brief": [row("ent_brief", status="approved", task_entity_id="ent_held")]}  # vocab-ok: live record type
    fake_server(scan, rows)
    clean = scan.NeotomaRead.read

    def read(self, path, body=None):
        answer = clean(self, path, body)
        if body.get("entity_type") == kind and answer["entities"]:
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
    fake_server(scan, {"task": world["tasks"], "checkpoint_brief": world["briefs"], "links": world.get("links", [])})  # vocab-ok: live record type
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
TASK_FIELDS = {**dict.fromkeys(("current_owner", "assigned_to", "owner", "status", "priority", "recurrence"), ANY_TEXT),
               **dict.fromkeys(("goal_entity_id", "goal_id"), BLANK), "last_observation_at": [None]}
ANY_DICT = [{}, {"a": 1}]
RECEIPT_FIELDS = {"status": [], "task_id": ANY_TEXT, "recorded_at": [7]}
# Every variant a report treats differently, so a value is also checked where the report would skip it.
TASKS = {f"{state} {priority} {seen[:10]}": {**row("ent_t", **FULL_TASK, status=state, priority=priority),
                                            "last_observation_at": seen, "created_at": seen}
         for state in ("held", "open", "done") for priority in ("high", "low") for seen in (RECENT, OLD)}
APPROVALS = {f"{status} {name}": row("ent_a", status=status, task_entity_id=name, goal_entity_id="ent_x")
             for status in ("approved", "superseded", "awaiting_operator") for name in ("ent_t", "ent_elsewhere")}
RECEIPTS = {f"{status} {age}": {"status": status, "task_id": "ent_t", "age": age}
            for status in ("opened", "launching", "no_changes") for age in (60, 9 * 86400)}


def damaged(record, outer, field, junk):
    """A copy with one bad value."""
    copy = json.loads(json.dumps(record))
    (copy if outer else copy["snapshot"])[field] = junk
    return copy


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
    places += [(True, "last_observation_at", [None]), (True, "created_at", [None]), (True, "entity_id", ["text"]),
               (True, "snapshot", ANY_DICT)]
    for outer, field, good in places:
        for junk in JUNK:
            world = {**good_world(), "tasks": [damaged(TASKS[variant], outer, field, junk)]}
            check(scan, monkeypatch, tmp_path, capsys, world, any(same(junk, one) for one in good), (field, junk))


@pytest.mark.parametrize("variant", APPROVALS)
def test_every_value_of_every_approval_is_checked(scan, monkeypatch, tmp_path, capsys, variant):
    places = [(False, "status", ANY_TEXT if "elsewhere" in variant else []), (False, "task_entity_id", BLANK),
              (False, "goal_entity_id", BLANK), (True, "entity_id", ["text"]), (True, "snapshot", ANY_DICT)]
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
    assert scan.read_task({**row("ent_1", status="held"), "last_observation_at": "2026-12-26T08:00:00Z"}, NOW).ident == "ent_1"


def test_a_task_time_ahead_of_its_reading_ends_the_scan(scan, monkeypatch, tmp_path, capsys):
    ahead = {**row("ent_quiet", priority="high", status="open", owner="cicada"), "last_observation_at": "2026-12-26T08:01:00Z"}
    for seconds, code in ((0, 1), (59, 1), (61, 0)):  # the scan had been running this long when the row arrived
        clock = iter([100.0, *[100.0 + seconds] * 9])
        with monkeypatch.context() as patched:
            patched.setattr(scan, "time", type("Clock", (), {"monotonic": staticmethod(lambda: next(clock))}))  # noqa: B023
            got, out, err = report(scan, patched, tmp_path, capsys, {**good_world(), "tasks": [ahead, *good_world()["tasks"]]})
        assert got == code and bool(out) is not bool(code), (seconds, out, err)
        assert ("ent_quiet: task has an observation time in the future" in err) is bool(code)


def test_either_goal_on_a_task_can_be_covered(scan):
    task = tasks_of(scan, row("ent_t", status="held", owner="cicada", goal_entity_id="ent_g", goal_id="ent_h"))
    for goal in ("ent_g", "ent_h"):
        approval = scan.read_approval(row("ent_a", status="approved", goal_entity_id=goal))
        assert scan.scan_approved_holds(task, [approval]) == [
            "HOLD ent_t owner=cicada approval already covers task or goal"]


def test_only_an_approved_record_covers_a_hold(scan, monkeypatch, tmp_path, capsys):
    known = dict.fromkeys(scan.APPROVED, True) | dict.fromkeys(scan.NOT_APPROVED, False) | {" Approved ": True}
    for status, covered in known.items():
        world = good_world()
        world["briefs"][0]["snapshot"]["status"] = status
        with monkeypatch.context() as patched:
            code, out, _ = report(scan, patched, tmp_path, capsys, world)
        assert code == 0
        assert ("HOLD ent_held owner=cicada" in out) is covered


def test_an_unknown_status_matters_only_on_a_held_task(scan, monkeypatch, tmp_path, capsys):
    """Other records of this type have statuses of their own, or none; those name no held task."""
    for status in ("aproved", "pending", "approved by phone", None):
        for name, ends in (("ent_held", True), ("ent_goal", True), ("ent_done", False), (None, False)):
            world = good_world()
            world["briefs"].append(row("ent_other", status=status, **{
                "goal_entity_id" if name == "ent_goal" else "task_entity_id": name}))
            with monkeypatch.context() as patched:
                code, out, err = report(scan, patched, tmp_path, capsys, world)
            assert (code, bool(out)) == ((1, False) if ends else (0, True)), (status, name)
            assert ("ent_other of a held task has unknown status" in err) is ends


def test_a_bad_link_ends_the_scan_whatever_else_the_record_says(scan, monkeypatch, tmp_path, capsys):
    """The record that cannot be tied to a task is the one a filter on that task would never return."""
    for link in ("ent_held ", "task ent_held", "ent-held", ["ent_held"], 7):
        for key in ("task_entity_id", "goal_entity_id"):
            for status in ("approved", "superseded", None):
                world = good_world()
                world["briefs"].append(row("ent_other", status=status, **{key: link}))
                check(scan, monkeypatch, tmp_path, capsys, world, False, (key, link, status))


def test_approval_words_are_those_of_the_dispatcher(scan):
    from lib.daemon_runtime import gating

    assert scan.APPROVED == gating.CHECKPOINT_APPROVED_STATES
    assert scan.NOT_APPROVED == gating.CHECKPOINT_REJECTED_STATES | {
        gating.CHECKPOINT_AWAITING_OPERATOR, gating.CHECKPOINT_SUPERSEDED,
        gating.CHECKPOINT_APPROVED_NO_RELEASE, gating.CHECKPOINT_REQUIRES_FRESH_APPROVAL}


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
             row("ent_held", status="held"), row("ent_low", status="held", priority="low", owner="pavo"),
             row("ent_open_low", status="open", priority="low", owner="anthus"), row("ent_done", status="done", priority="high", owner="tyto")]
    fake_server(scan, {"task": tasks, "checkpoint_brief": [  # vocab-ok: live record type
        row("ent_brief", status="approved", task_entity_id="ent_held")]})
    recorded = time.time()
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"deliveries": {
        "new": {"status": "no_changes", "recorded_at": recorded},
        "old": {"status": "no_changes", "recorded_at": recorded - 9 * 86400},
        "open-low": {"status": "no_changes", "task_id": "ent_open_low", "recorded_at": recorded},
        "finished": {"status": "push_failed", "task_id": "ent_done", "recorded_at": recorded},
        "held-low": {"status": "no_changes", "task_id": "ent_low", "recorded_at": recorded},
        "old-owned": {"status": "no_time", "task_id": "ent_old", "recorded_at": recorded - 8 * 86400},
        "old-unowned": {"status": "no_time", "task_id": "ent_unowned", "recorded_at": recorded - 8 * 86400}}}))
    monkeypatch.setattr(scan, "receipt_file", lambda: ledger)
    findings = scan.run(NOW)
    findings.remove("SERIES 0, checked 0 rows")
    assert all("owner=" in line for line in findings), findings
    assert "FLY owner=ateles dev older than 7d count=2 oldest=old" in findings
    assert "FLY owner=cicada older than 7d count=1 oldest=old-owned" in findings
    assert "FLY held-low owner=pavo status=no_changes" in findings
    assert "FLY open-low owner=anthus status=no_changes" in findings
    assert "FLY finished owner=tyto status=push_failed" in findings
    assert any(line.startswith("HOLD ent_held owner=unknown") for line in findings)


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
    for answer, reason in ((stalled, "missing from the task list"), ({**stalled, "last_observation_at": RECENT}, "no longer"),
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
    assert "SERIES 0, checked 0 rows" in findings
    assert len(calls) == 3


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


def follows(following, followed, kind="FOLLOWS"):
    return {"relationship_type": kind, "source_entity_id": following, "target_entity_id": followed}


def series(scan, monkeypatch, tmp_path, capsys, tasks, links=()):
    """The SERIES lines of a report on these tasks and links."""
    with monkeypatch.context() as patched:
        code, out, err = report(scan, patched, tmp_path, capsys, {
            **good_world(), "tasks": [*good_world()["tasks"], *tasks], "links": list(links)})
    assert code == 0, err
    return [line for line in out.splitlines() if line.startswith("SERIES")]


def test_a_finished_recurring_task_without_a_next_one_is_reported(scan, monkeypatch, tmp_path, capsys):
    found = ["SERIES ent_r owner=cicada recurring task closed without a next one"]
    clean, none = ["SERIES 0, checked 1 rows"], ["SERIES 0, checked 0 rows"]

    def lines(links=(), **fields):
        return series(scan, monkeypatch, tmp_path, capsys, [
            row("ent_r", **{"owner": "cicada", "status": "done", "recurrence": "weekly", "due_date": "2026-12-20", **fields})], links)

    for status in (*scan.CLOSED, " Done ", " Superseded "):
        assert lines(status=status) == (none if status.strip().lower() in ("superseded", "replaced") else found), status
    for status in ("pending", "executing", "held", "blocked", "someday", None):
        assert lines(status=status) == none, status
    for rule in (None, "", " "):
        assert lines(recurrence=rule) == none
    assert lines([follows("ent_next", "ent_r")]) == clean
    assert lines([follows("ent_r", "ent_r"), follows("ent_next", "ent_r")]) == clean
    assert lines([follows("ent_later", "ent_r"), follows("ent_next", "ent_r")]) == clean
    for links in ([follows("ent_r", "ent_before")], [follows("ent_next", "ent_other")], [follows("ent_r", "ent_r")]):
        assert lines(links) == found, links


def test_a_series_that_has_ended_is_not_reported_and_one_that_cannot_be_read_is(scan, monkeypatch, tmp_path, capsys):
    for rule, due, ended in (
            ("weekly until 2026-12-24", "2026-12-20", True), ("weekly until 2026-12-27", "2026-12-20", False),
            ("weekly", "2026-12-20", False), ("each visit", "2026-12-20", False),
            ("weekly until 2026-12-24", None, False), ("weekly until 2026-12-24", "soon", False),
            ("weekly until 2026-12-24", 20261220, False), ("weekly until 2026-12-24", ["2026-12-20"], False)):
        lines = series(scan, monkeypatch, tmp_path, capsys, [row("ent_r", status="done", recurrence=rule, due_date=due)])
        assert ("closed without" in lines[0]) is not ended, (rule, due, lines)


def test_a_series_is_judged_by_the_day_on_which_its_task_was_closed(scan, monkeypatch, tmp_path, capsys):
    """With "skip missed" a late closing can end a series. One that was cut off stays in the report after its last day has passed."""
    for closed, ended in (
            ("2026-12-20", False), ("2026-12-23", False), ("2026-12-24", True), ("2026-12-26", True),
            ("2026-12-23T23:00:00+00:00", False), ("2026-12-24T10:00:00+01:00", True),
            ("2026-12-27", False), ("2027-12-24", False), (None, False), ("", False), ("soon", False), (20261224, False), (["2026-12-24"], False)):
        lines = series(scan, monkeypatch, tmp_path, capsys, [
            row("ent_r", status="done", recurrence="daily until 2026-12-24 skip missed", due_date="2026-12-20", completed_date=closed)])
        assert ("closed without" in lines[0]) is not ended, (closed, lines)


def test_an_unreadable_list_of_links_leaves_no_partial_report(scan, monkeypatch, tmp_path, capsys):
    good = follows("ent_b", "ent_a")
    bad = [None, [], {}, {"relationships": [good]}, {"total": 1}, {"relationships": [good], "total": 2},
           {"relationships": [good], "total": 0}, {"relationships": [good], "total": True},
           {"relationships": [good], "total": 1.0}, {"relationships": {}, "total": 0},
           {"relationships": [good, good], "total": 2},
           {"relationships": [good, follows("ent_c", "ent_a"), dict(good, relationship_key="other")], "total": 3}]
    bad += [{"relationships": [good, one], "total": 2} for one in (
        None, "text", [], {}, follows("ent_b", None), follows(None, "ent_a"), follows("", "ent_a"), follows("ent_b", " "),
        follows(7, "ent_a"), follows("ent_b", ["ent_a"]), follows("ent_c", "ent_a", "PART_OF"), follows("ent_c", "ent_a", None),
        *(follows(bad_id, "ent_r") for bad_id in ("not-an-id", "ent_", " ent_b", "ent_b\n", "ent-b", "x ent_b")),
        *(follows("ent_b", bad_id) for bad_id in ("not-an-id", "ent_", " ent_a", "ent_a\n", "ent-a", "x ent_a")))]
    clean = fake_server
    for answer in bad:
        def server(module, rows, answer=answer):
            clean(module, rows)
            read = module.NeotomaRead.read
            module.NeotomaRead.read = lambda self, path, body=None: (
                answer if path == "/list_relationships" else read(self, path, body))

        with monkeypatch.context() as patched:
            patched.setitem(globals(), "fake_server", server)
            code, out, err = report(scan, patched, tmp_path, capsys, good_world())
        assert (code, out) == (1, "") and "FOLLOWS" in err and err.count("\n") == 1, (answer, err)


def test_the_links_are_read_after_the_tasks(scan, monkeypatch, tmp_path):
    """A task that is closed while the scan runs already has its next one by then."""
    calls = fake_server(scan, {"task": [row("ent_held", status="held")], "checkpoint_brief": [  # vocab-ok: live record type
        row("ent_brief", status="approved", task_entity_id="ent_held")]})
    (tmp_path / "ledger.json").write_text('{"deliveries": {}}')
    monkeypatch.setattr(scan, "receipt_file", lambda: tmp_path / "ledger.json")
    scan.run(NOW)
    kinds = [call.get("entity_type") or call["relationship_type"] for call in calls]
    assert kinds.index("FOLLOWS") > kinds.index("task")


def test_the_date_rules_come_without_the_modules_of_the_daemons():
    code = "import runpy, sys; runpy.run_path(sys.argv[1]); assert not {'httpx', 'lib.daemon_runtime'} & set(sys.modules)"
    done = subprocess.run([sys.executable, "-c", code, str(MODULE)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
