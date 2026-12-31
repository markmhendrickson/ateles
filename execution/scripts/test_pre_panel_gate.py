"""Synthetic, credential-free coverage for the pre-panel gate."""

import sys
import json
import subprocess
import unicodedata

import pytest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import pre_panel_gate as gate  # noqa: E402

HEAD = "a" * 40
BASE = "b" * 40
BODY = "Design basis: docs/foundation/principles.md#purpose\nChanged `execution/scripts/a.py`."


def pr(checks=None, body=BODY, additions=10, deletions=2):
    return {"headRefOid": HEAD, "baseRefName": "main", "body": body,
            "files": [{"path": "execution/scripts/a.py"}], "additions": additions,
            "deletions": deletions, "statusCheckRollup": checks if checks is not None else
            [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "id": 20}]}


def check(status="COMPLETED", conclusion="SUCCESS", id=20):
    return {"name": "unit", "status": status, "conclusion": conclusion, "id": id}


def reasons(data, *, paths=None, scan=True, limit=1200):
    paths = paths or {"docs/foundation/principles.md", "execution/scripts/a.py"}
    return gate.evaluate(data, path_exists=lambda p: p in paths,
                         scan_clean=lambda: scan, size_limit=limit)


def test_superseded_failure_and_clean_pass():
    assert reasons(pr([check(conclusion="FAILURE", id=10), check()])) == []


def test_pending_and_no_checks_refuse():
    assert any("pending" in x for x in reasons(pr([check(status="IN_PROGRESS", conclusion="")])))
    assert any("checks" in x for x in reasons(pr([])))
    assert any("red" in x for x in reasons(pr([check(conclusion="SKIPPED")])))


def test_missing_and_invalid_design_basis():
    assert any("Design basis" in x for x in reasons(pr(body="Changed `execution/scripts/a.py`.")))
    assert any("Design basis" in x for x in reasons(pr(body="Design basis: docs/foundation/missing.md#x")))


def test_named_paths_must_exist_on_base():
    assert any("execution/scripts/a.py" in x for x in reasons(pr(), paths={"docs/foundation/principles.md"}))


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


def _runner(tmp_path, *, remote="https://github.com/owner/repo.git\n", fetched=HEAD + "\n",
            config="title = 'synthetic'\n", config_missing=False, scan_exit=0, seen=None, data=None):
    seen = seen if seen is not None else []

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
        elif command[:2] == ["git", "rev-parse"]:
            out = fetched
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
    with patch.dict("os.environ", {"ATELES_GH_TOKEN": "synthetic-test-value"}), \
         patch.object(gate.subprocess, "run", fake_run):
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


@pytest.mark.parametrize("fault,expected", [
    ("remote_other_host", "origin is not the configured repository"),
    ("remote_suffix_only", "origin is not the configured repository"),
    ("head_moved", "PR head moved"),
    ("config_missing", "gitleaks configuration missing on base"),
    ("config_empty", "gitleaks configuration empty on base"),
    ("scan_fails", "gitleaks failed"),
])
def test_scan_refusals_exit_one_without_a_pass(tmp_path, capsys, fault, expected):
    options = {
        "remote_other_host": {"remote": "https://example.test/owner/repo.git\n"},
        "remote_suffix_only": {"remote": "https://github.com/someone-else/owner/repo.git\n"},
        "head_moved": {"fetched": "c" * 40 + "\n"},
        "config_missing": {"config_missing": True},
        "config_empty": {"config": "   \n"},
        "scan_fails": {"scan_exit": 1},
    }[fault]
    fake_run, _seen = _runner(tmp_path, **options)
    assert _main(tmp_path, fake_run) == 1
    out = capsys.readouterr().out
    assert expected in out and "GATE PASS" not in out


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


def test_expected_head_mismatch_refuses_and_names_both(tmp_path, capsys):
    fake_run, _seen = _runner(tmp_path)
    with patch.dict("os.environ", {"ATELES_GH_TOKEN": "synthetic-test-value"}), \
         patch.object(gate.subprocess, "run", fake_run):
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


def test_failed_scan_still_reports_missing_base_path(tmp_path, capsys):
    fake_run, seen = _runner(tmp_path, scan_exit=1)

    def missing_path(command, **kwargs):
        if command[:3] == ["git", "cat-file", "-e"] and command[3].endswith(":execution/scripts/a.py"):
            seen.append(command)
            return subprocess.CompletedProcess(command, 128, "", "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, missing_path) == 1
    out = capsys.readouterr().out
    assert "gitleaks failed" in out and "body paths missing on base: execution/scripts/a.py" in out


def test_percent_encoded_first_path_character_is_checked(tmp_path, capsys):
    data = pr(body=BODY + "\nChanged `%65xecution/scripts/missing.py`.")
    fake_run, seen = _runner(tmp_path, data=data)

    def missing_decoded_path(command, **kwargs):
        if command[:3] == ["git", "cat-file", "-e"] and command[3].endswith(":execution/scripts/missing.py"):
            seen.append(command)
            return subprocess.CompletedProcess(command, 128, "", "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, missing_decoded_path) == 1
    out = capsys.readouterr().out
    assert "execution/scripts/missing.py" in out and "GATE PASS" not in out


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
    with patch.dict("os.environ", {}, clear=True), patch.object(gate.subprocess, "run", fake_run):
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


@pytest.mark.parametrize("body_path,missing_path", [
    ("docs/missing file.md", "docs/missing file.md"),
    ("docs/cafe\u0301.md", "docs/cafe\u0301.md"),
    ("docs/missing%20file.md", "docs/missing file.md"),
    ("docs/missing%2520file.md", "docs/missing file.md"),
])
def test_cli_refuses_missing_base_paths_with_spaces_or_unicode(
        tmp_path, capsys, body_path, missing_path):
    data = pr(body=BODY + f"\nChanged `{body_path}`.")
    fake_run, seen = _runner(tmp_path, data=data)

    def missing(command, **kwargs):
        if command[:3] == ["git", "cat-file", "-e"] and command[3].split(":", 1)[1] in (
                missing_path, unicodedata.normalize("NFC", missing_path)):
            seen.append(command)
            return subprocess.CompletedProcess(command, 128, "", "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, missing) == 1
    out = capsys.readouterr().out
    assert "body paths missing on base:" in out and missing_path in out and "GATE PASS" not in out
    assert any(command[:3] == ["git", "cat-file", "-e"] and
               command[3].endswith(":" + missing_path) for command in seen)


def test_cli_refuses_nested_percent_encoding_beyond_limit(tmp_path, capsys):
    encoded_space = "%20"
    for _ in range(6):
        encoded_space = encoded_space.replace("%", "%25")
    encoded = "docs/missing" + encoded_space + "file.md"
    fake_run, _seen = _runner(tmp_path, data=pr(body=BODY + f"\nChanged `{encoded}`."))
    assert _main(tmp_path, fake_run) == 1
    out = capsys.readouterr().out
    assert "percent decoding exceeded" in out and "docs/missing" in out
    assert "GATE PASS" not in out


def test_unquoted_path_with_a_space_is_checked(tmp_path, capsys):
    missing_path = "docs/missing file.md"
    fake_run, seen = _runner(tmp_path, data=pr(body=BODY + f"\nChanged {missing_path}."))

    def missing(command, **kwargs):
        if command[:3] == ["git", "cat-file", "-e"] and command[3].endswith(":" + missing_path):
            seen.append(command)
            return subprocess.CompletedProcess(command, 128, "", "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, missing) == 1
    out = capsys.readouterr().out
    assert missing_path in out and "GATE PASS" not in out
    assert any(command[:3] == ["git", "cat-file", "-e"] and
               command[3].endswith(":" + missing_path) for command in seen)


def test_base_path_tries_raw_then_nfc(tmp_path):
    raw = "docs/cafe\u0301.md"
    normalized = unicodedata.normalize("NFC", raw)
    seen = []

    def fake_run(command, **kwargs):
        seen.append(command[3])
        if command[3].endswith(":" + raw):
            raise RuntimeError("raw spelling absent")
        return ""

    with patch.object(gate, "run", fake_run):
        assert gate.path_on_base(tmp_path, "base", raw)
    assert seen == ["base:" + raw, "base:" + normalized]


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


@pytest.mark.parametrize("missing_path", [
    "/docs/invalid.md",
    "docs/missing  file.md",
    "docs/missing(file).md",
    "docs/missing+file.md",
    "docs/missing,file.md",
    "docs/missing&file.md",
    "docs/missing.py(extra).md",
    "docs/missing.py(extra)",
    "my dir/file.py",
])
def test_unquoted_invalid_base_path_refuses(tmp_path, capsys, missing_path):
    data = pr(body=BODY + f"\nChanged {missing_path}.")
    fake_run, _seen = _runner(tmp_path, data=data)

    def missing(command, **kwargs):
        if command[:3] == ["git", "cat-file", "-e"] and command[3].endswith(":" + missing_path):
            return subprocess.CompletedProcess(command, 128, "", "")
        return fake_run(command, **kwargs)

    assert _main(tmp_path, missing) == 1
    out = capsys.readouterr().out
    assert missing_path in out and "body path" in out and "GATE PASS" not in out


def test_unvalidated_path_token_never_passes_for_small_alphabet(tmp_path, capsys):
    for middle in ("  ", "(", "+", ",", "&", ")"):
        token = f"docs/a{middle}b.py"
        data = pr(body=BODY + f"\nChanged {token}.")
        fake_run, _seen = _runner(tmp_path, data=data)
        with patch.object(gate, "path_on_base", side_effect=lambda tree, base, path: path != token):
            result = _main(tmp_path, fake_run)
        out = capsys.readouterr().out
        assert result == 1 and token in out and "GATE PASS" not in out


def test_complete_dotted_path_remains_valid():
    body = BODY + "\nChanged docs/release.v2.md."
    assert reasons(pr(body=body), paths={"docs/foundation/principles.md", "execution/scripts/a.py",
                                         "docs/release.v2.md"}) == []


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
