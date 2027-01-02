"""Synthetic coverage for the pre-panel gate decision rules (no network, no credentials)."""

import sys

import pytest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import pre_panel_gate as gate  # noqa: E402

HEAD = "a" * 40
BASE = "b" * 40
BODY = "Design basis: docs/foundation/principles.md#purpose\nChanged `execution/scripts/a.py`."


def pr(checks=None, body=BODY, additions=10, deletions=2):
    return {"headRefOid": HEAD, "baseRefName": "main", "body": body,
            "additions": additions, "deletions": deletions, "statusCheckRollup": checks if checks is not None else
            [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "id": 20}]}


def check(status="COMPLETED", conclusion="SUCCESS", id=20):
    return {"name": "unit", "status": status, "conclusion": conclusion, "id": id}


def reasons(data, *, scan=True, limit=1200):
    return gate.evaluate(data, scan_clean=lambda: scan, size_limit=limit)


def test_superseded_failure_and_clean_pass():
    assert reasons(pr([check(conclusion="FAILURE", id=10), check()])) == []


def test_pending_and_no_checks_refuse():
    assert any("pending" in x for x in reasons(pr([check(status="IN_PROGRESS", conclusion="")])))
    assert any("checks" in x for x in reasons(pr([])))
    assert any("red" in x for x in reasons(pr([check(conclusion="SKIPPED")])))


def test_missing_and_invalid_design_basis():
    assert any("Design basis" in x for x in reasons(pr(body="Changed `execution/scripts/a.py`.")))
    assert any("Design basis" in x for x in reasons(pr(body="Design basis: docs/foundation/missing.md#x")))


def test_size_and_scan_fail_closed():
    assert any("1200" in x for x in reasons(pr(additions=1201)))
    assert any("scan" in x for x in reasons(pr(), scan=False))


@pytest.mark.parametrize("field", ["additions", "deletions"])
@pytest.mark.parametrize("bad", [None, "missing", "12", -1, True, 1.5])
def test_unreadable_changed_line_counts_refuse(field, bad):
    data = pr()
    if bad == "missing":
        data.pop(field)
    else:
        data[field] = bad
    assert any("counts unreadable" in x for x in reasons(data))


@pytest.mark.parametrize("rows", [
    [None], ["text"], [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "id": "later"}],
    [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "id": 0}],
    [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "id": True}],
    [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "startedAt": "2026-01-02T00:00:00Z"}],
    [{"name": 5, "status": "COMPLETED", "conclusion": "SUCCESS", "id": 20}],
    [check(), check(conclusion="FAILURE")],  # two different results for the same record
], ids=["null-row", "text-row", "no-id", "text-id", "zero-id", "bool-id", "start-time-only", "bad-name",
        "same-record-conflict"])
def test_malformed_or_unresolved_check_history_never_passes(rows):
    state, _names = gate.check_state(rows)
    assert state == "unreadable"
    assert any(x.startswith("checks unreadable") for x in reasons(pr(rows)))


def test_identical_duplicate_results_for_the_same_record_are_fine():
    assert reasons(pr([check(), check()])) == []


def test_newest_record_wins_by_creation_order_not_by_list_position():
    assert reasons(pr([check(id=30), check(conclusion="FAILURE", id=20)])) == []
    assert any("red" in x for x in reasons(pr([check(id=20), check(conclusion="FAILURE", id=30)])))


def test_a_status_and_a_check_run_with_the_same_name_are_separate_checks():
    status = {"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE", "id": 5, "kind": "status"}
    assert any("red" in x for x in reasons(pr([check(id=99), status])))


def test_status_name_suffix_cannot_collide_with_check_run():
    status = {"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE", "id": 5,
              "kind": "status"}
    run = {"name": "unit [status]", "status": "COMPLETED", "conclusion": "SUCCESS", "id": 99}
    assert any("checks red" in reason for reason in reasons(pr([status, run])))

def test_check_diagnosis_keeps_state_kind_and_shared_name():
    rows = [
        {"kind": "status", "name": "ci/build", "status": "COMPLETED",
         "conclusion": "FAILURE", "id": 1},
        {"kind": "check_run", "name": "pytest", "status": "IN_PROGRESS",
         "conclusion": "", "id": 2},
        {"kind": "check_run", "name": "ci/build", "status": "IN_PROGRESS",
         "conclusion": "", "id": 3},
    ]
    result = reasons(pr(rows))
    assert any("failed: status 'ci/build'" in line for line in result)
    assert any("pending: check run 'pytest'" in line for line in result)
    assert any("pending: check run 'ci/build'" in line for line in result)



@pytest.mark.parametrize("kind", ["check_run", "status"])
@pytest.mark.parametrize("fault", ["status", "conclusion", "name", "row"])
def test_selector_validates_older_rows_before_replacement(kind, fault):
    older = {"kind": kind, "name": "unit", "status": "COMPLETED",
             "conclusion": "SUCCESS", "id": 10}
    newer = {**older, "id": 20}
    if fault == "row":
        older = None
    else:
        older.pop(fault)
    state, _details = gate.check_state([older, newer])
    assert state == "unreadable"


@pytest.mark.parametrize("kind", ["check_run", "status"])
@pytest.mark.parametrize("rows", [
    [check(id=10), check(id=20), check(conclusion="FAILURE", id=10)],
    [check(id=10), check(conclusion="FAILURE", id=10), check(id=20)],
    [check(id=10), check(id=20), check(id=30), check(conclusion="FAILURE", id=10)],
], ids=["after-newest", "before-newest", "far-apart"])
def test_nonlatest_same_record_conflict_refuses(kind, rows):
    rows = [{**row, "kind": kind} for row in rows]
    assert gate.check_state(rows)[0] == "unreadable"
    assert any("checks unreadable" in reason for reason in reasons(pr(rows)))


@pytest.mark.parametrize("kind", ["check_run", "status"])
@pytest.mark.parametrize("ids", [[10, 20, 10], [10, 10, 20], [10, 20, 30, 10]])
def test_identical_nonlatest_duplicate_is_fine(kind, ids):
    rows = [{**check(id=record_id), "kind": kind} for record_id in ids]
    assert gate.check_state(rows)[0] == "green"
    assert reasons(pr(rows)) == []


@pytest.mark.parametrize("kind", ["check_run", "status"])
def test_same_record_conflicting_status_before_newest_refuses(kind):
    rows = [{**check(status="IN_PROGRESS", conclusion="", id=10), "kind": kind},
            {**check(id=10), "kind": kind}, {**check(id=20), "kind": kind}]
    assert gate.check_state(rows)[0] == "unreadable"
    assert any("checks unreadable" in reason for reason in reasons(pr(rows)))


@pytest.mark.parametrize("kind", ["check_run", "status"])
@pytest.mark.parametrize("case,second,expected", [
    ("identical", {}, "green"),
    ("different-name", {"name": "build"}, "unreadable"),
    ("different-status", {"status": "QUEUED"}, "unreadable"),
    ("different-conclusion", {"conclusion": "FAILURE"}, "unreadable"),
    ("name-and-result", {"name": "build", "conclusion": "FAILURE"}, "unreadable"),
    ("different-kind", {"kind": "other"}, "green"),
    ("different-id", {"id": 20}, "green"),
    ("older-red", {"id": 20}, "green"),
    ("newer-red", {"id": 20, "conclusion": "FAILURE"}, "red"),
])
def test_record_identity_relationships(kind, case, second, expected):
    first = {**check(id=10), "kind": kind}
    if case == "different-status":
        first.update(status="IN_PROGRESS", conclusion="")
    next_row = {**first, **second}
    if case == "different-kind":
        next_row["kind"] = "status" if kind == "check_run" else "check_run"
        next_row["name"] = "build"
    if case == "older-red":
        first["conclusion"] = "FAILURE"
    rows = [first, next_row]
    if case == "newer-red":
        rows.reverse()
    state, _details = gate.check_state(rows)
    assert state == expected
    result = reasons(pr(rows))
    if expected == "green":
        assert result == []
    else:
        assert any(reason.startswith(f"checks {expected}") for reason in result)


def test_same_id_different_name_and_result_refuses():
    rows = [
        {**check(id=10, conclusion="FAILURE"), "name": "unit"},
        {**check(id=10), "name": "build"},
        {**check(id=20), "name": "unit"},
    ]
    state, details = gate.check_state(rows)
    assert state == "unreadable"
    assert details == ["check build has conflicting content for the same record"]
    assert any(reason.startswith("checks unreadable") for reason in reasons(pr(rows)))


def test_same_check_run_id_with_two_successful_names_refuses():
    rows = [{**check(id=10), "name": "unit", "kind": "check_run"},
            {**check(id=10), "name": "build", "kind": "check_run"}]
    assert gate.check_state(rows)[0] == "unreadable"
    assert any(reason.startswith("checks unreadable") for reason in reasons(pr(rows)))


@pytest.mark.parametrize("kind", ["check_run", "status"])
@pytest.mark.parametrize("ids", [[10, 10, 20], [10, 20, 10], [20, 10, 10]])
def test_conflicting_name_before_or_after_newer_record_refuses(kind, ids):
    rows = [{**check(id=record_id), "kind": kind} for record_id in ids]
    duplicate_positions = [index for index, row in enumerate(rows) if row["id"] == 10]
    rows[duplicate_positions[1]]["name"] = "build"
    assert gate.check_state(rows)[0] == "unreadable"
    assert any(reason.startswith("checks unreadable") for reason in reasons(pr(rows)))


@pytest.mark.parametrize("field,bad", [
    ("headRefOid", "missing"), ("headRefOid", None), ("headRefOid", 42),
    ("statusCheckRollup", "missing"), ("statusCheckRollup", None),
    ("statusCheckRollup", (check(),)), ("statusCheckRollup", {"rows": [check()]}),
    ("body", "missing"), ("body", None), ("body", [BODY]),
    ("additions", "missing"), ("additions", None), ("additions", "10"),
    ("deletions", "missing"), ("deletions", None), ("deletions", "2"),
])
def test_missing_null_or_wrong_type_input_refuses(field, bad):
    data = pr()
    if bad == "missing":
        data.pop(field)
    else:
        data[field] = bad
    result = reasons(data)
    assert result
    if field == "statusCheckRollup":
        assert any("checks unreadable" in reason for reason in result)
    assert reasons(pr()) == []


@pytest.mark.parametrize("scan_clean", [None, "not callable", lambda: None, lambda: "clean"])
def test_unreadable_scan_result_refuses(scan_clean):
    assert gate.evaluate(pr(), scan_clean=scan_clean)


def test_scan_exception_refuses():
    def broken_scan():
        raise RuntimeError("scan failed")

    assert any("scan" in reason for reason in gate.evaluate(pr(), scan_clean=broken_scan))


@pytest.mark.parametrize("bad", [None, "1200", True, -1])
def test_unreadable_size_limit_refuses(bad):
    assert any("size limit unreadable" in reason for reason in reasons(pr(), limit=bad))


@pytest.mark.parametrize("data", [None, [], "not a pull request"])
def test_unreadable_pull_request_refuses(data):
    assert gate.evaluate(data, scan_clean=lambda: True)
