"""Synthetic coverage for the pre-panel gate decision rules (no network, no credentials)."""

import sys
import json
import os
import signal
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from threading import Barrier
from unittest.mock import patch

import pytest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import pre_panel_gate as gate  # noqa: E402

HEAD = "a" * 40
BASE = "b" * 40
BODY = "Design basis: docs/foundation/principles.md#purpose\nChanged `execution/scripts/a.py`."
_SCAN_CONTEXT = ContextVar("pre_panel_scan_context")


def pr(checks=None, body=BODY, additions=10, deletions=2):
    return {"headRefOid": HEAD, "baseRefName": "main", "baseRefOid": BASE, "body": body,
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


def _runner(tmp_path, *, remote="https://github.com/owner/repo.git\n", fetched=HEAD + "\n",
            config="title = 'synthetic'\n", config_missing=False, scan_exit=0, seen=None, data=None):
    seen = seen if seen is not None else []
    (tmp_path / "objects").mkdir(exist_ok=True)

    def fake_run(command, **kwargs):
        seen.append(command)
        if command[0] == "gh":
            assert kwargs["env"]["GH_TOKEN"] == "synthetic-test-value"
            if command[1:3] == ["pr", "view"]:
                value = data if data is not None else pr()
            elif "check-runs" in command[2]:
                value = [{"total_count": 1, "check_runs": [{"name": "unit", "status": "completed",
                          "conclusion": "success", "id": 20}]}]
            elif "statuses" in command[2]:
                value = [[]]
            else:
                raise AssertionError(command)
            return subprocess.CompletedProcess(command, 0, json.dumps(value), "")
        if command[:3] == ["git", "remote", "get-url"]:
            out = remote
        elif command[:3] == ["git", "rev-parse", "--git-common-dir"]:
            out = ".\n"
        elif command[:2] == ["git", "rev-parse"]:
            out = BASE + "\n" if command[2].startswith("refs/pre-panel/base/") else fetched
        elif command[:3] == ["git", "init", "--bare"]:
            (Path(command[3]) / "objects" / "info").mkdir(parents=True)
            out = ""
        elif command[:2] == ["git", "merge-base"]:
            out = BASE + "\n"
        elif command[:2] == ["git", "show"]:
            if config_missing:
                return subprocess.CompletedProcess(command, 128, "", "")
            out = config
        elif command[0] == "gitleaks":
            return subprocess.CompletedProcess(command, scan_exit, "", "")
        else:
            out = ""
        return subprocess.CompletedProcess(command, 0, out, "")

    return fake_run, seen



def _main(tmp_path, fake_run, capsys=None):
    def fake_gate_run(command, **kwargs):
        result = fake_run(command, **kwargs)
        if result.returncode:
            raise RuntimeError(f"{command[0]} failed (exit {result.returncode})")
        return result.stdout

    with patch.dict("os.environ", {"ATELES_GH_TOKEN": "synthetic-test-value"}), \
         patch.object(gate, "run", fake_gate_run):
        return gate.main(["4", "--repo", "owner/repo", "--scan-tree", str(tmp_path),
                          "--expected-head", HEAD])



def test_cli_uses_stubbed_gh_and_fake_token(tmp_path, capsys):
    fake_run, seen = _runner(tmp_path)
    assert _main(tmp_path, fake_run) == 0
    assert f"GATE PASS {HEAD}" in capsys.readouterr().out
    scan = next(command for command in seen if command[0] == "gitleaks")
    # the scan configuration is a file written from the base revision, not the tree's own file
    assert scan[scan.index("--config") + 1] != str(tmp_path / ".gitleaks.toml")
    assert ["git", "show", "refs/pre-panel/base/4:.gitleaks.toml"] in seen
    assert not any(command[:3] == ["gh", "auth", "token"] for command in seen)



def test_body_path_is_not_checked_and_pass_ends_with_notice(tmp_path, capsys):
    body = BODY + "\nChanged `docs/nonexistent-file.md`."
    fake_run, seen = _runner(tmp_path, data=pr(body=body))

    def missing_body_path(command, **kwargs):
        if command[:3] == ["git", "cat-file", "-e"] and command[3].endswith(":docs/nonexistent-file.md"):
            return subprocess.CompletedProcess(command, 128, "", "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, missing_body_path) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "Paths named in the pull request body are NOT checked by this command.")
    assert not any(command[:3] == ["git", "cat-file", "-e"] for command in seen)



@pytest.mark.parametrize("fault,expected", [
    ("remote_other_host", "origin is not the configured repository"),
    ("remote_suffix_only", "origin is not the configured repository"),
    ("remote_ssh", "origin is not the configured repository"),
    ("head_moved", "PR head moved"),
    ("base_moved", "PR base commit moved before scan"),
    ("config_missing", "gitleaks configuration missing on base"),
    ("config_empty", "gitleaks configuration empty on base"),
    ("scan_fails", "gitleaks failed"),
])
def test_scan_refusals_exit_one_without_a_pass(tmp_path, capsys, fault, expected):
    options = {
        "remote_other_host": {"remote": "https://example.test/owner/repo.git\n"},
        "remote_suffix_only": {"remote": "https://github.com/someone-else/owner/repo.git\n"},
        "remote_ssh": {"remote": "git@github.com:owner/repo.git\n"},
        "head_moved": {"fetched": "c" * 40 + "\n"},
        "base_moved": {},
        "config_missing": {"config_missing": True},
        "config_empty": {"config": "   \n"},
        "scan_fails": {"scan_exit": 1},
    }[fault]
    fake_run, _seen = _runner(tmp_path, **options)
    if fault == "base_moved":
        prior = fake_run

        def fake_run(command, **kwargs):
            if command[:3] == ["git", "rev-parse", "refs/pre-panel/base/4"]:
                return subprocess.CompletedProcess(command, 0, "c" * 40 + "\n", "")
            return prior(command, **kwargs)
    assert _main(tmp_path, fake_run) == 1
    out = capsys.readouterr().out
    assert expected in out and "GATE PASS" not in out



def test_expected_head_mismatch_refuses_and_names_both(tmp_path, capsys):
    fake_run, _seen = _runner(tmp_path)
    with patch.object(gate, "run", lambda command, **kwargs: fake_run(command, **kwargs).stdout), \
         patch.dict("os.environ", {"ATELES_GH_TOKEN": "synthetic-test-value"}):
        result = gate.main(["4", "--repo", "owner/repo", "--scan-tree", str(tmp_path),
                            "--expected-head", BASE])
    out = capsys.readouterr().out
    assert result == 1 and HEAD in out and BASE in out and "GATE PASS" not in out



def test_head_change_before_pass_refuses_and_names_both(tmp_path, capsys):
    fake_run, _seen = _runner(tmp_path)
    reads = 0

    def moving_head(command, **kwargs):
        nonlocal reads
        if command[:3] == ["gh", "pr", "view"]:
            reads += 1
            if reads > 1:
                return subprocess.CompletedProcess(command, 0, json.dumps({"headRefOid": BASE}), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, moving_head) == 1
    out = capsys.readouterr().out
    assert reads > 1 and HEAD in out and BASE in out and "GATE PASS" not in out



def test_an_older_run_that_starts_later_cannot_hide_a_newer_pending_run(tmp_path, capsys):
    """The older run (id 20) started after the newer one (id 30) was created and finished green;
    the newer run is still pending. The command must not pass."""
    fake_run, _seen = _runner(tmp_path)

    def late_old_run(command, **kwargs):
        if command[0] == "gh" and "check-runs" in command[2]:
            return subprocess.CompletedProcess(command, 0, json.dumps([{"total_count": 2, "check_runs": [
                {"id": 20, "name": "unit", "status": "completed", "conclusion": "success",
                 "started_at": "2026-01-02T00:05:00Z"},
                {"id": 30, "name": "unit", "status": "in_progress", "conclusion": None,
                 "started_at": "2026-01-02T00:01:00Z"}]}]), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, late_old_run) == 1
    out = capsys.readouterr().out
    assert "GATE PASS" not in out and "pending" in out



@pytest.mark.parametrize("which,value", [("check-runs", []), ("statuses", [])])
def test_an_empty_page_list_is_refused_not_read_as_no_checks(tmp_path, capsys, which, value):
    fake_run, _seen = _runner(tmp_path)

    def empty(command, **kwargs):
        if command[0] == "gh" and which in command[2]:
            return subprocess.CompletedProcess(command, 0, json.dumps(value), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, empty) == 1
    out = capsys.readouterr().out
    assert "checks unreadable" in out and "GATE PASS" not in out



def test_a_run_without_an_id_in_the_api_reply_is_refused(tmp_path, capsys):
    fake_run, _seen = _runner(tmp_path)

    def no_id(command, **kwargs):
        if command[0] == "gh" and "check-runs" in command[2]:
            return subprocess.CompletedProcess(command, 0, json.dumps([{"total_count": 1, "check_runs": [
                {"name": "unit", "status": "completed", "conclusion": "success",
                 "started_at": "2026-01-02T00:00:00Z"}]}]), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, no_id) == 1
    out = capsys.readouterr().out
    assert "check id unreadable" in out and "GATE PASS" not in out



def test_null_check_row_in_the_api_reply_refuses_with_a_reason(tmp_path, capsys):
    fake_run, _seen = _runner(tmp_path)

    def with_null_row(command, **kwargs):
        if command[0] == "gh" and "check-runs" in command[2]:
            return subprocess.CompletedProcess(command, 0, json.dumps([{"total_count": 1, "check_runs": [None]}]), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, with_null_row) == 1
    out = capsys.readouterr().out
    assert "checks unreadable" in out and "GATE PASS" not in out



def test_a_failed_scan_and_red_checks_are_both_reported(tmp_path, capsys):
    data = pr([check(conclusion="FAILURE")])
    fake_run, _seen = _runner(tmp_path, scan_exit=1, data=data)

    def red_checks(command, **kwargs):
        if command[0] == "gh" and "check-runs" in command[2]:
            return subprocess.CompletedProcess(command, 0, json.dumps(
                [{"total_count": 1, "check_runs": [{"name": "unit", "status": "completed",
                  "conclusion": "failure", "id": 20}]}]), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, red_checks) == 1
    out = capsys.readouterr().out
    assert "gitleaks failed" in out and "checks red: failed: check run 'unit'" in out
    assert "GATE PASS" not in out



def test_unreadable_checks_and_a_failed_scan_are_both_reported(tmp_path, capsys):
    fake_run, _seen = _runner(tmp_path, scan_exit=1)

    def broken_checks(command, **kwargs):
        if command[0] == "gh" and "check-runs" in command[2]:
            return subprocess.CompletedProcess(command, 0, "not json", "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, broken_checks) == 1
    out = capsys.readouterr().out
    assert "checks unreadable" in out and "gitleaks failed" in out



def test_incomplete_changed_line_counts_exit_one(tmp_path, capsys):
    data = pr()
    data.pop("additions")
    fake_run, _seen = _runner(tmp_path, data=data)
    assert _main(tmp_path, fake_run) == 1
    assert "counts unreadable" in capsys.readouterr().out



def test_unset_token_exits_one_with_its_reason_and_no_pass(tmp_path, capsys):
    fake_run, _seen = _runner(tmp_path)
    with patch.dict("os.environ", {}, clear=True), patch.object(gate, "run", fake_run):
        assert gate.main(["4", "--repo", "owner/repo", "--scan-tree", str(tmp_path),
                          "--expected-head", HEAD]) == 1
    out = capsys.readouterr().out
    assert "ATELES_GH_TOKEN is unset" in out and "GATE PASS" not in out



@pytest.mark.parametrize("which,value,expected", [
    ("check-runs", [{"total_count": 1}], "checks unreadable: check-run pages unreadable"),
    ("check-runs", [{"total_count": 2, "check_runs": [{"name": "unit", "status": "completed",
                     "conclusion": "success", "id": 20}]}],
     "checks unreadable: check-run pages incomplete"),
    ("check-runs", {"check_runs": []}, "checks unreadable: check-run pages unreadable"),
    ("statuses", {"state": "success"}, "checks unreadable: commit-status pages unreadable"),
    ("statuses", [["not an object"]], "checks unreadable: commit-status rows unreadable"),
])
def test_malformed_github_check_pages_exit_one_with_their_reason(tmp_path, capsys, which, value, expected):
    fake_run, _seen = _runner(tmp_path)

    def broken(command, **kwargs):
        if command[0] == "gh" and which in command[2]:
            return subprocess.CompletedProcess(command, 0, json.dumps(value), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, broken) == 1
    out = capsys.readouterr().out
    assert expected in out and "GATE PASS" not in out



def test_a_scan_refusal_and_an_evaluation_failure_are_both_reported(tmp_path, capsys):
    data = pr()
    data.pop("additions")
    fake_run, _seen = _runner(tmp_path, remote="https://example.test/owner/repo.git\n", data=data)
    assert _main(tmp_path, fake_run) == 1
    out = capsys.readouterr().out
    assert "origin is not the configured repository" in out
    assert "counts unreadable" in out and "GATE PASS" not in out



def _git(*args, cwd=None):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True, stderr=subprocess.DEVNULL).strip()



def _local_scan(tmp_path, *, with_config=True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    remote = tmp_path / "remote.git"
    source = tmp_path / "source"
    scan = tmp_path / "scan"
    _git("init", "--bare", str(remote))
    _git("init", str(source))
    _git("config", "user.name", "Test", cwd=source)
    _git("config", "user.email", "test@example.invalid", cwd=source)
    if with_config:
        (source / ".gitleaks.toml").write_text("title = 'synthetic'\n")
    (source / "file.txt").write_text("base\n")
    _git("add", ".", cwd=source)
    _git("commit", "-m", "base", cwd=source)
    _git("branch", "-M", "main", cwd=source)
    base = _git("rev-parse", "HEAD", cwd=source)
    _git("push", str(remote), "HEAD:refs/heads/main", cwd=source)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=remote)
    (source / "file.txt").write_text(f"head {tmp_path.name}\n")
    _git("commit", "-am", "head", cwd=source)
    head = _git("rev-parse", "HEAD", cwd=source)
    _git("push", str(remote), "HEAD:refs/pull/4/head", cwd=source)
    _git("clone", "--quiet", str(remote), str(scan))
    return remote, source, scan, base, head



def _scan_snapshot(scan):
    git_dir = Path(_git("rev-parse", "--git-dir", cwd=scan))
    if not git_dir.is_absolute():
        git_dir = scan / git_dir
    fetch_head = git_dir / "FETCH_HEAD"
    refs = subprocess.check_output(
        ["git", "for-each-ref", "--format=%(refname) %(objectname)"], cwd=scan)
    return (refs,
            fetch_head.read_bytes() if fetch_head.exists() else None,
            (git_dir / "config").read_bytes(),
            (scan / "file.txt").read_bytes())



def _patch_local_gate(monkeypatch, recorded=None):
    real_run = gate.run
    real_tempdir = gate.tempfile.TemporaryDirectory
    monkeypatch.setenv("ATELES_GH_TOKEN", "synthetic-test-value")

    def local_run(command, **kwargs):
        remote, _scan, _head, scan_fails, fetched_head, barrier = _SCAN_CONTEXT.get()
        if command[:4] == ["git", "remote", "get-url", "origin"]:
            return "https://github.com/owner/repo.git\n"
        if command[:2] == ["git", "fetch"]:
            command = [*command]
            source = "https://github.com/owner/repo.git" if "https://github.com/owner/repo.git" in command else "origin"
            command[command.index(source)] = remote.as_uri()
            if fetched_head is not None:
                _git("push", "--force", str(remote), f"{fetched_head}:refs/pull/4/head", cwd=_scan)
        if command[0] == "gitleaks":
            if barrier:
                barrier.wait(timeout=10)
            if scan_fails:
                raise RuntimeError("gitleaks failed (exit 1)")
            return ""
        return real_run(command, **kwargs)

    class RecordedDirectory:
        def __init__(self, *args, **kwargs):
            self.inner = real_tempdir(*args, **kwargs)

        def __enter__(self):
            path = self.inner.__enter__()
            if recorded is not None:
                recorded.append(Path(path))
            return path

        def __exit__(self, *args):
            return self.inner.__exit__(*args)

    monkeypatch.setattr(gate, "run", local_run)
    monkeypatch.setattr(gate.tempfile, "TemporaryDirectory", RecordedDirectory)
    monkeypatch.setattr(gate, "gh_json", lambda command: (
        {**pr(), "headRefOid": _SCAN_CONTEXT.get()[2],
         "baseRefOid": subprocess.check_output(
             ["git", "--git-dir", str(_SCAN_CONTEXT.get()[0]), "rev-parse", "refs/heads/main"],
             text=True).strip()}
        if "body,additions" in command[-1]
        else {"headRefOid": _SCAN_CONTEXT.get()[2]}))
    monkeypatch.setattr(gate, "head_checks", lambda repo, sha: [check()])



def _local_gate(remote, scan, head, *, scan_fails=False, fetched_head=None, barrier=None):
    token = _SCAN_CONTEXT.set((remote, scan, head, scan_fails, fetched_head, barrier))
    try:
        return gate.main(["4", "--repo", "owner/repo", "--scan-tree", str(scan),
                          "--expected-head", head])
    finally:
        _SCAN_CONTEXT.reset(token)



def test_local_scan_preserves_checkout_on_success(tmp_path, monkeypatch):
    remote, _source, scan, _base, head = _local_scan(tmp_path)
    before = _scan_snapshot(scan)
    recorded = []
    _patch_local_gate(monkeypatch, recorded)
    assert _local_gate(remote, scan, head) == 0
    assert _scan_snapshot(scan) == before
    assert "refs/pre-panel/" not in _git("for-each-ref", "--format=%(refname)", cwd=scan)
    assert recorded and all(not path.exists() for path in recorded)



@pytest.mark.parametrize("failure", ["secret", "head_moved", "config_missing"])
def test_local_scan_preserves_checkout_on_failure(tmp_path, monkeypatch, failure):
    remote, source, scan, base, head = _local_scan(tmp_path, with_config=failure != "config_missing")
    before = _scan_snapshot(scan)
    recorded = []
    fetched_head = base if failure == "head_moved" else None
    _patch_local_gate(monkeypatch, recorded)
    assert _local_gate(remote, scan, head, scan_fails=failure == "secret",
                       fetched_head=fetched_head) == 1
    assert _scan_snapshot(scan) == before
    assert recorded and all(not path.exists() for path in recorded)



def test_two_scans_of_same_number_do_not_share_writable_refs(tmp_path, monkeypatch):
    first = _local_scan(tmp_path / "first")
    remote, source, scan, _base, head = first
    other_remote = tmp_path / "second.git"
    _git("clone", "--bare", str(remote), str(other_remote))
    (source / "file.txt").write_text("second head\n")
    _git("commit", "-am", "second head", cwd=source)
    other_head = _git("rev-parse", "HEAD", cwd=source)
    _git("push", str(other_remote), "HEAD:refs/pull/4/head", cwd=source)
    before = _scan_snapshot(scan)
    barrier = Barrier(2)
    _patch_local_gate(monkeypatch)
    # Both scans use the same checkout and ref names; each sees a different remote head.
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda item: _local_gate(item[0], item[2], item[4],
                                                         barrier=barrier),
                                (first, (other_remote, source, scan, _base, other_head))))
    assert results == [0, 0]
    assert head != other_head
    assert _scan_snapshot(scan) == before



@pytest.mark.parametrize("state", ["missing", "no_objects"])
def test_missing_scan_checkout_or_objects_refuses_without_traceback(tmp_path, monkeypatch, capsys, state):
    remote, _source, scan, _base, head = _local_scan(tmp_path)
    if state == "missing":
        shutil.rmtree(scan)
    else:
        shutil.rmtree(scan / ".git" / "objects")
    _patch_local_gate(monkeypatch)
    assert _local_gate(remote, scan, head) == 1
    output = capsys.readouterr().out
    expected = "scan tree missing" if state == "missing" else "scan tree object directory missing"
    assert expected in output and "Traceback" not in output



@pytest.mark.parametrize("args,reason", [
    ([], "--expected-head"),
    (["--expected-head", HEAD, "--expected-head", HEAD], "--expected-head"),
    (["--expected-head", "bad"], "arguments invalid: expected head"),
    (["--expected-head", HEAD, "--unknown"], "unrecognized arguments"),
])
def test_argument_errors_refuse_on_stdout_without_github_read(tmp_path, capsys, args, reason):
    with patch.object(gate, "gh_json") as reader:
        result = gate.main(["4", "--repo", "owner/repo", "--scan-tree", str(tmp_path), *args])
    output = capsys.readouterr()
    assert result == 1 and reason in output.out and "GATE PASS" not in output.out
    assert not output.err
    reader.assert_not_called()



def test_unreadable_final_head_refuses_with_stdout_reason(tmp_path, capsys):
    fake_run, _seen = _runner(tmp_path)
    reads = 0

    def unreadable_final(command, **kwargs):
        nonlocal reads
        if command[:3] == ["gh", "pr", "view"]:
            reads += 1
            if reads == 2:
                return subprocess.CompletedProcess(command, 0, json.dumps({"headRefOid": None}), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, unreadable_final) == 1
    out = capsys.readouterr().out
    assert reads == 2 and "final PR head unreadable" in out and "GATE PASS" not in out



@pytest.mark.parametrize("kind", ["check-runs", "statuses"])
@pytest.mark.parametrize("fault", ["missing-status", "unknown-status", "empty-status",
                                     "missing-conclusion", "missing-name", "non-object"])
def test_malformed_older_check_record_refuses_before_newer_green(tmp_path, capsys, kind, fault):
    fake_run, _seen = _runner(tmp_path)
    if kind == "check-runs":
        older = {"id": 10, "name": "unit", "status": "completed", "conclusion": "success"}
        newer = {"id": 20, "name": "unit", "status": "completed", "conclusion": "success"}
        status_key, conclusion_key = "status", "conclusion"
    else:
        older = {"id": 10, "context": "unit", "state": "success"}
        newer = {"id": 20, "context": "unit", "state": "success"}
        status_key = conclusion_key = "state"
    if fault == "non-object":
        older = None
    elif fault == "missing-name":
        older.pop("name" if kind == "check-runs" else "context")
    elif fault in ("missing-status", "missing-conclusion"):
        older.pop(status_key if fault == "missing-status" else conclusion_key)
    elif fault == "unknown-status":
        older[status_key] = "unknown"
    else:
        older[status_key] = ""

    def malformed(command, **kwargs):
        if command[0] == "gh" and kind in command[2]:
            value = ([{"total_count": 2, "check_runs": [older, newer]}]
                     if kind == "check-runs" else [[older, newer]])
            return subprocess.CompletedProcess(command, 0, json.dumps(value), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, malformed) == 1
    out = capsys.readouterr().out
    assert "checks unreadable" in out and "GATE PASS" not in out



def _wait_for(path, process):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if path.exists():
            return
        if process.poll() is not None:
            raise AssertionError(f"gate exited before {path.name}: {process.communicate()}")
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path.name}")



def _signal_gate(tmp_path, phase, signum):
    remote, _source, scan, _base, head = _local_scan(tmp_path / "fixture")
    before = _scan_snapshot(scan)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    shims = tmp_path / "shims"
    shims.mkdir()
    real_git = shutil.which("git")
    (shims / "git").write_text('''#!/usr/bin/env python3
import os, signal, sys
from pathlib import Path
args = sys.argv[1:]
if args[:3] == ["remote", "get-url", "origin"]:
    print("https://github.com/owner/repo.git")
    sys.exit(0)
if args and args[0] == "fetch":
    if os.environ["BLOCK_PHASE"] == "fetch":
        Path(os.environ["PHASE_MARKER"]).write_text(str(os.getpid()))
        signal.pause()
    args = [os.environ["LOCAL_REMOTE"] if a == "https://github.com/owner/repo.git" else a for a in args]
os.execv(os.environ["REAL_GIT"], [os.environ["REAL_GIT"], *args])
''')
    (shims / "gh").write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["pr", "view"] and "body,additions" in args[-1]:
    if os.environ["BLOCK_PHASE"] == "startup":
        Path(os.environ["PHASE_MARKER"]).write_text(str(os.getpid()))
        import signal
        signal.pause()
    value = {"headRefOid": os.environ["TEST_HEAD"], "baseRefName": "main", "baseRefOid": os.environ["TEST_BASE"],
             "body": "Design basis: docs/foundation/principles.md#purpose", "additions": 1, "deletions": 1}
elif args[:2] == ["pr", "view"]:
    value = {"headRefOid": os.environ["TEST_HEAD"]}
elif "check-runs" in args[1]:
    value = [{"total_count": 1, "check_runs": [{"name": "unit", "status": "completed",
              "conclusion": "success", "id": 20}]}]
else:
    value = [[]]
print(json.dumps(value))
''')
    (shims / "gitleaks").write_text('''#!/usr/bin/env python3
import os, signal, sys
from pathlib import Path
assert "synthetic" in Path(sys.argv[sys.argv.index("--config") + 1]).read_text()
if os.environ["BLOCK_PHASE"] == "scan":
    Path(os.environ["PHASE_MARKER"]).write_text(str(os.getpid()))
    signal.pause()
''')
    for shim in shims.iterdir():
        shim.chmod(0o755)
    marker = tmp_path / "phase"
    gh_shim = shims / "gh"
    gh_shim.write_text(gh_shim.read_text().replace('os.environ["TEST_HEAD"]', repr(head))
                       .replace('os.environ["TEST_BASE"]', repr(_base))
                       .replace('os.environ["BLOCK_PHASE"]', repr(phase))
                       .replace('os.environ["PHASE_MARKER"]', repr(str(marker))))
    env = {**os.environ, "PATH": f"{shims}:{os.environ['PATH']}", "TMPDIR": str(scratch),
           "ATELES_GH_TOKEN": "synthetic-test-value", "BLOCK_PHASE": phase,
           "PHASE_MARKER": str(marker), "LOCAL_REMOTE": str(remote),
           "REAL_GIT": real_git, "TEST_HEAD": head, "TEST_BASE": _base}
    process = subprocess.Popen(
        [sys.executable, str(Path(gate.__file__)), "4", "--repo", "owner/repo",
         "--scan-tree", str(scan), "--expected-head", head],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    try:
        _wait_for(marker, process)
        child_pid = int(marker.read_text())
        process.send_signal(signum)
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode != 0
        assert "interrupted" in stdout.lower()
        assert "GATE PASS" not in stdout
        assert "Traceback" not in stdout + stderr
        assert not list(scratch.glob(f"{gate.SCAN_TEMP_PREFIX}*"))
        if phase != "startup":
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
        assert _scan_snapshot(scan) == before
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
        if marker.exists() and phase != "startup":
            try:
                os.kill(int(marker.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass



@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
@pytest.mark.parametrize("phase", ["fetch", "scan"])
def test_signal_stops_child_and_removes_scan_repository(tmp_path, phase, signum):
    _signal_gate(tmp_path, phase, signum)



def test_signal_before_temporary_directory_exists(tmp_path):
    _signal_gate(tmp_path, "startup", signal.SIGTERM)



def test_uncatchable_boundary_is_documented():
    assert gate.SCAN_TEMP_PREFIX in gate.__doc__
    assert "SIGKILL" in gate.__doc__
    assert "power loss" in gate.__doc__



def test_signal_during_scan_directory_removal_finishes_cleanup(tmp_path, monkeypatch, capsys):
    fake_run, _seen = _runner(tmp_path)
    prior_handlers = {signum: signal.getsignal(signum) for signum in gate.TERMINATION_SIGNALS}
    original = gate.tempfile.TemporaryDirectory
    removed = []

    class SignalledDirectory(original):
        def cleanup(self):
            if self.name.endswith(gate.SCAN_TEMP_PREFIX) or gate.SCAN_TEMP_PREFIX in self.name:
                removed.append(Path(self.name))
                signal.raise_signal(signal.SIGTERM)
            super().cleanup()

    monkeypatch.setattr(gate.tempfile, "TemporaryDirectory", SignalledDirectory)
    assert _main(tmp_path, fake_run) != 0
    output = capsys.readouterr()
    assert "interrupted" in output.out.lower()
    assert "GATE PASS" not in output.out
    assert "Traceback" not in output.out + output.err
    assert removed and all(not path.exists() for path in removed)
    assert {signum: signal.getsignal(signum) for signum in gate.TERMINATION_SIGNALS} == prior_handlers


@pytest.mark.parametrize("final_state,expected", [
    ("pending", "checks pending"),
    ("red", "checks red"),
    ("unreadable", "final checks unreadable"),
    ("moved", "differs from expected head"),
])
def test_final_decision_rechecks_live_head_and_checks(tmp_path, capsys, final_state, expected):
    fake_run, _seen = _runner(tmp_path)
    reads = 0
    checks = 0

    def changing(command, **kwargs):
        nonlocal reads, checks
        if command[:3] == ["gh", "pr", "view"]:
            reads += 1
            if reads == 2 and final_state == "moved":
                return subprocess.CompletedProcess(command, 0, json.dumps({**pr(), "headRefOid": BASE}), "")
        if command[0] == "gh" and "check-runs" in command[2]:
            checks += 1
            if checks == 2:
                if final_state == "unreadable":
                    return subprocess.CompletedProcess(command, 0, "not json", "")
                conclusion = "failure" if final_state == "red" else None
                status = "completed" if final_state == "red" else "in_progress"
                return subprocess.CompletedProcess(command, 0, json.dumps([
                    {"total_count": 1, "check_runs": [
                        {"id": 21, "name": "unit", "status": status, "conclusion": conclusion}
                    ]}]), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, changing) != 0
    output = capsys.readouterr().out
    assert expected in output and "GATE PASS" not in output
    assert reads == 2 and checks == 2


@pytest.mark.parametrize("change,expected", [
    ({"body": "No design basis"}, "Design basis"),
    ({"body": BODY + "\nUpdated text"}, "PR body changed during scan"),
    ({"additions": 1201}, "size 1203 exceeds 1200"),
    ({"additions": 11}, "PR additions changed during scan"),
    ({"deletions": 3}, "PR deletions changed during scan"),
    ({"baseRefName": "other"}, "PR base changed during scan"),
    ({"baseRefOid": "c" * 40}, "PR base commit changed during scan"),
])
def test_final_decision_rechecks_body_counts_and_base(tmp_path, capsys, change, expected):
    fake_run, _seen = _runner(tmp_path)
    reads = 0

    def changing(command, **kwargs):
        nonlocal reads
        if command[:3] == ["gh", "pr", "view"]:
            reads += 1
            if reads == 2:
                return subprocess.CompletedProcess(command, 0, json.dumps({**pr(), **change}), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, changing) == 1
    output = capsys.readouterr().out
    assert reads == 2 and expected in output and "GATE PASS" not in output


def test_final_green_check_record_change_refuses(tmp_path, capsys):
    fake_run, _seen = _runner(tmp_path)
    reads = 0

    def changed_check(command, **kwargs):
        nonlocal reads
        if command[0] == "gh" and "check-runs" in command[2]:
            reads += 1
            if reads == 2:
                return subprocess.CompletedProcess(command, 0, json.dumps([{
                    "total_count": 1, "check_runs": [
                        {"id": 21, "name": "unit", "status": "completed", "conclusion": "success"}]}]), "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, changed_check) == 1
    assert "PR checks changed during scan" in capsys.readouterr().out


def test_all_git_calls_discard_inherited_credentials(tmp_path, monkeypatch):
    fake_run, seen = _runner(tmp_path)
    poison = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper",
              "GIT_CONFIG_VALUE_0": "!poison", "GIT_ASKPASS": "/poison",
              "SSH_AUTH_SOCK": "/poison", "SSH_ASKPASS": "/poison",
              "HOME": "/poison", "XDG_CONFIG_HOME": "/poison"}
    monkeypatch.setattr(gate.os, "environ", {**os.environ, **poison,
                                             "ATELES_GH_TOKEN": "synthetic-test-value"})
    captured = []

    def observe(command, **kwargs):
        if command[0] in ("git", "gitleaks"):
            captured.append((command, kwargs["env"]))
        return fake_run(command, **kwargs)

    assert _main(tmp_path, observe) == 0
    assert captured and len(captured) == len([cmd for cmd in seen if cmd[0] in ("git", "gitleaks")])
    for command, env in captured:
        assert env["HOME"] == env["XDG_CONFIG_HOME"] == "/dev/null"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_VALUE_0"] == ""
        assert env["GIT_CONFIG_VALUE_1"] == "/bin/false"
        assert env["GIT_ASKPASS"] == env["SSH_ASKPASS"] == "/bin/false"
        assert "SSH_AUTH_SOCK" not in env and "ATELES_GH_TOKEN" not in env
        if command[1] == "fetch":
            assert env["GIT_CONFIG_COUNT"] == "3"
            assert env["GIT_CONFIG_KEY_2"] == "http.https://github.com/.extraheader"
            assert "synthetic-test-value" not in str(command)
        else:
            assert env["GIT_CONFIG_COUNT"] == "2"


@pytest.mark.parametrize("phase", ["before_pending_check", "before_verdict", "during_verdict",
                                   "after_verdict", "restore", "cleanup"])
def test_completion_signal_has_one_consistent_verdict(tmp_path, monkeypatch, capsys, phase):
    fake_run, _seen = _runner(tmp_path)
    original_handlers = {number: signal.getsignal(number) for number in gate.TERMINATION_SIGNALS}
    original_print = print
    original_signal = signal.signal
    original_directory = gate.tempfile.TemporaryDirectory
    original_main = gate._main
    writer_type = getattr(gate, "VerdictWriter", None)
    original_write = writer_type.write if writer_type else None
    directories = []
    fired = False

    def signal_once():
        nonlocal fired
        if not fired:
            fired = True
            signal.raise_signal(signal.SIGINT if phase == "restore" else signal.SIGTERM)

    def watched_print(*args, **kwargs):
        if args and str(args[0]).startswith("GATE PASS"):
            if phase == "before_verdict":
                signal_once()
            original_print(*args, **kwargs)
            if phase == "after_verdict":
                signal_once()
        else:
            original_print(*args, **kwargs)

    def watched_write(self, value):
        if phase == "during_verdict" and value == "\n" and not self.committed:
            signal_once()
        return original_write(self, value)

    def watched_main(argv):
        value = original_main(argv)
        if phase == "before_pending_check":
            signal_once()
        return value

    def watched_signal(number, handler):
        result = original_signal(number, handler)
        if phase == "restore" and number == gate.TERMINATION_SIGNALS[0] and handler == original_handlers[number]:
            signal_once()
        return result

    class WatchedDirectory(original_directory):
        def __enter__(self):
            path = super().__enter__()
            directories.append(Path(path))
            return path

        def cleanup(self):
            if phase == "cleanup" and gate.SCAN_TEMP_PREFIX in self.name:
                signal_once()
            super().cleanup()

    monkeypatch.setattr("builtins.print", watched_print)
    monkeypatch.setattr(gate, "_main", watched_main)
    if writer_type:
        monkeypatch.setattr(writer_type, "write", watched_write)
    monkeypatch.setattr(signal, "signal", watched_signal)
    monkeypatch.setattr(gate.tempfile, "TemporaryDirectory", WatchedDirectory)
    result = _main(tmp_path, fake_run)
    output = capsys.readouterr().out
    assert fired
    verdicts = [line for line in output.splitlines() if line.startswith(("GATE PASS", "GATE REFUSE"))]
    assert len(verdicts) == 1
    assert (result == 0) == verdicts[0].startswith("GATE PASS")
    if phase in ("before_pending_check", "before_verdict", "during_verdict", "cleanup"):
        assert result != 0 and verdicts[0].startswith("GATE REFUSE")
    else:
        assert result == 0 and verdicts[0] == f"GATE PASS {HEAD}"
    assert {number: signal.getsignal(number) for number in gate.TERMINATION_SIGNALS} == original_handlers
    assert directories and all(not path.exists() for path in directories)
