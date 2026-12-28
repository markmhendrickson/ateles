"""Synthetic watcher events and persistent deduplication."""

import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import open_pr_status as status  # noqa: E402

HEAD = "a" * 40


def row(*, verdicts=None, checks="green", age=1300, panel=False, delivery=False):
    return {"number": 12, "head": HEAD, "checks": checks, "rounds": 1,
            "verdicts": verdicts or {}, "panel_on_head": panel,
            "age_seconds": age, "delivery_failed": delivery}


def test_one_line_per_change_and_quiet_when_unchanged(tmp_path):
    path = tmp_path / "state.json"
    ready = row(verdicts={lens: {"verdict": "APPROVE", "on_head": True}
                          for lens in status.LENSES}, panel=True)
    assert len(status.changed_events([ready], path)) == 1
    assert status.changed_events([ready], path) == []
    blocked = row(verdicts={**ready["verdicts"], "qa": {"verdict": "BLOCKED", "on_head": True}}, panel=True)
    assert status.changed_events([blocked], path) == ["BLOCKED PR 12 head aaaaaaaa"]
    assert status.changed_events([blocked], path) == []


def test_no_panel_red_and_failed_delivery(tmp_path):
    path = tmp_path / "state.json"
    assert status.changed_events([row()], path) == ["NO PANEL PR 12 head aaaaaaaa"]
    assert status.changed_events([row(checks="red")], path) == ["RED CHECKS PR 12 head aaaaaaaa"]
    assert status.changed_events([row(checks="red", delivery=True)], path) == [
        "FAILED DELIVERY PR 12 head aaaaaaaa"]


def test_delivery_log_finds_pr_before_or_after_failure_text(tmp_path):
    log = tmp_path / "delivery.log"
    log.write_text("PR #12 Fly delivery needs operator reconciliation\n"
                   "dispatch failed for PR #13\n")
    assert status.delivery_failures(log) == {12, 13}


def test_table_shows_head_lens_and_round():
    text = status.render([row(verdicts={"qa": {"verdict": "APPROVE", "on_head": False}})])
    assert "aaaaaaa" in text and "qa" in text and "APPROVE@old" in text
    assert "1" in text


def test_snapshot_uses_review_round_counter_without_credentials():
    lens_authors = ModuleType("lens_authors")
    lens_authors.scope_lens_comments = lambda comments, authors: comments
    swarm_dispatch = ModuleType("swarm_dispatch")
    record = SimpleNamespace(head=HEAD, verdict="APPROVE", created_at="2026-01-02T00:00:00Z",
                             comment_id=1, source_order=0, blocking=False)
    swarm_dispatch.lens_records = lambda comments: {"qa": [record]}

    def fake_json(args):
        if args[:2] == ["pr", "list"]:
            return [{"number": 12}]
        return {"headRefOid": HEAD, "commits": [{"committedDate": "2026-01-02T00:00:00Z"}]}

    with patch.dict(sys.modules, {"lens_authors": lens_authors, "swarm_dispatch": swarm_dispatch}), \
         patch.dict("os.environ", {"ATELES_LENS_COMMENT_AUTHORS": "synthetic-author"}), \
         patch.object(status.gate, "gh_json", fake_json), \
         patch.object(status.gate, "comments", lambda repo, number: []), \
         patch.object(status.gate, "head_checks", lambda repo, head: [
             {"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "startedAt": "2026-01-02T00:00:00Z"}]):
        rows = status.snapshot("owner/repo", now=1767312300)
    assert rows[0]["rounds"] == 1
    assert rows[0]["verdicts"]["qa"] == {"verdict": "APPROVE", "on_head": True}
