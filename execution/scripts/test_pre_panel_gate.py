"""Synthetic, credential-free coverage for the pre-panel gate."""

import sys
import json
import subprocess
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
            [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "startedAt": "2026-01-02T00:00:00Z"}]}


def check(status="COMPLETED", conclusion="SUCCESS", when="2026-01-02T00:00:00Z"):
    return {"name": "unit", "status": status, "conclusion": conclusion, "startedAt": when}


def reasons(data, *, paths=None, panel=False, scan=True, limit=1200, lens=None):
    paths = paths or {"docs/foundation/principles.md", "execution/scripts/a.py"}
    return gate.evaluate(data, path_exists=lambda p: p in paths,
                         scan_clean=lambda: scan, panel_exists=lambda h: panel,
                         size_limit=limit, lens=lens)


def test_superseded_failure_and_clean_pass():
    assert reasons(pr([check(conclusion="FAILURE", when="2026-01-01T00:00:00Z"), check()])) == []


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


def test_full_panel_once_per_head_but_lens_retry_allowed():
    assert any("panel" in x for x in reasons(pr(), panel=True))
    assert reasons(pr(), panel=True, lens="qa") == []


def test_cli_uses_stubbed_gh_and_fake_token(tmp_path):
    (tmp_path / ".gitleaks.toml").write_text("title = 'synthetic'\n")
    seen = []

    def fake_run(command, **kwargs):
        seen.append(command)
        if command[0] == "gh":
            assert kwargs["env"]["GH_TOKEN"] == "synthetic-test-value"
            if command[1:3] == ["pr", "view"]:
                value = pr()
            elif "check-runs" in command[2]:
                value = [{"total_count": 1, "check_runs": [{"name": "unit", "status": "completed",
                          "conclusion": "success", "started_at": "2026-01-02T00:00:00Z"}]}]
            elif "statuses" in command[2]:
                value = [[]]
            else:
                raise AssertionError(command)
            return subprocess.CompletedProcess(command, 0, json.dumps(value), "")
        if command[:3] == ["git", "remote", "get-url"]:
            out = "https://example.test/owner/repo.git\n"
        elif command[:2] == ["git", "rev-parse"]:
            out = HEAD + "\n"
        elif command[:2] == ["git", "merge-base"]:
            out = BASE + "\n"
        else:
            out = ""
        return subprocess.CompletedProcess(command, 0, out, "")

    with patch.dict("os.environ", {"ATELES_GH_TOKEN": "synthetic-test-value"}), \
         patch.object(gate.subprocess, "run", fake_run):
        assert gate.main(["4", "--repo", "owner/repo", "--scan-tree", str(tmp_path), "--lens", "qa"]) == 0
    assert any(command[0] == "gitleaks" for command in seen)
    assert not any(command[:3] == ["gh", "auth", "token"] for command in seen)
