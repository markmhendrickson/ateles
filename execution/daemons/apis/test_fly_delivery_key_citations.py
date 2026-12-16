"""A cited pull request does not decide a build's delivery key, and an approved
release refused by the Fly in-flight check does not strand its task.

Seen on 16 December 2026:

1. A new-PR build task whose text only CITED another pull request took that
   pull request's number as its delivery key (``build_delivery.issue_key``
   inferred it from one same-repository reference). A second new-PR build
   naming the same pull request was then refused as "a delivery for this issue
   or task is already recorded".
2. After that refusal, the task stayed ``awaiting_approval`` behind an
   approved, consumed checkpoint ("a Fly run is in flight"), with nothing on
   it saying why and nothing that would ever release it again.

What these looked like RED, before the fix:

    test_two_builds_citing_the_same_pr_get_separate_deliveries
        AssertionError: 'Fly delivery refused: a delivery for this issue or
        task is already recorded. ...' (both keys were owner/name#77)
    test_pull_request_forms_do_not_decide_the_key[...]
        AssertionError: ('markmhendrickson/ateles', 77) is not None
    test_refused_approved_release_is_blocked_with_why_and_retry
        AssertionError: no BLOCKED write (writes == [])

Run: pytest execution/daemons/apis/test_fly_delivery_key_citations.py -q
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import apis  # noqa: E402
import build_delivery  # noqa: E402
import fly_runner  # noqa: E402

REPO = "markmhendrickson/ateles"
URL = f"https://github.com/{REPO}"


# ── 1. Which text forms decide the key ──────────────────────────────────────

@pytest.mark.parametrize("text", [
    f"Address the review on {URL}/pull/77",
    f"Follow the approach in PR {REPO}#77",
    "Follow the approach in PR #77",
    "Follow the approach in PR 77",
    f"Same fix as pull request {REPO}#77",
    "Same fix as pull request #77",
    f"Fixes the regression from PR {REPO}#77",  # a verb, but the target is a PR
])
def test_pull_request_forms_do_not_decide_the_key(text):
    assert build_delivery.issue_key({"description": text}, REPO) is None


@pytest.mark.parametrize("text", [
    f"See {REPO}#77 for context",
    f"Follow-up to {REPO}#77",
    f"Per {REPO}#77, extend the parser",
    f"{REPO}#77",
])
def test_a_bare_citation_does_not_decide_the_key(text):
    assert build_delivery.issue_key({"description": text}, REPO) is None


@pytest.mark.parametrize("text", [
    f"Closes {REPO}#77",
    f"closed {REPO}#77",
    f"Fixes: {REPO}#77",
    f"fix {REPO}#77",
    f"Resolves {REPO}#77",
    f"Implement {REPO}#77",
    f"Implements issue {REPO}#77",
    f"{URL}/issues/77",
    f"Context: {URL}/issues/77#issuecomment-1",
])
def test_issue_forms_decide_the_key(text):
    assert build_delivery.issue_key({"description": text}, REPO) == (REPO, 77)


def test_issue_form_plus_pr_citations_keeps_the_issue():
    text = f"Implement {REPO}#12, following the pattern in PR {REPO}#77 and {URL}/pull/78"
    assert build_delivery.issue_key({"body": text}, REPO) == (REPO, 12)


def test_a_number_also_named_as_a_pull_request_does_not_count():
    text = f"Fixes {REPO}#77 (PR #77 was the first attempt)"
    assert build_delivery.issue_key({"description": text}, REPO) is None


def test_a_structured_issue_number_still_wins():
    snap = {"issue_number": 9, "description": f"See {URL}/pull/77"}
    assert build_delivery.issue_key(snap, REPO) == (REPO, 9)


def test_two_builds_citing_the_same_pr_get_separate_deliveries(tmp_path, monkeypatch):
    """The reported effect: the second build is not refused as the first's."""
    monkeypatch.setenv("APIS_FLY_LEDGER_FILE", str(tmp_path / "ledger.json"))
    text = f"Build the follow-up to {URL}/pull/77 (see PR {REPO}#77)"
    first = apis._fly_receipt_key({"repo": REPO, "description": text}, "ent_first")
    second = apis._fly_receipt_key({"repo": REPO, "description": text}, "ent_second")
    assert first == f"{REPO}#task:ent_first" and second == f"{REPO}#task:ent_second"
    assert fly_runner.FlyLedger(tmp_path / "ledger.json").reserve_delivery(
        first, {"status": "opened", "branch": "b", "run_id": "", "token": "x",
                "task_id": "ent_first"})
    assert build_delivery.fly_delivery_blocker(second) == ""
    assert "already recorded" in build_delivery.fly_delivery_blocker(first)


def test_two_builds_of_the_same_issue_still_share_one_delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("APIS_FLY_LEDGER_FILE", str(tmp_path / "ledger.json"))
    text = f"Closes {REPO}#12"
    first = apis._fly_receipt_key({"repo": REPO, "description": text}, "ent_first")
    second = apis._fly_receipt_key({"repo": REPO, "description": text}, "ent_second")
    assert first == second == f"{REPO}#12"
    assert fly_runner.FlyLedger(tmp_path / "ledger.json").reserve_delivery(
        first, {"status": "opened", "branch": "b", "run_id": "", "token": "x",
                "task_id": "ent_first"})
    assert "already recorded" in build_delivery.fly_delivery_blocker(second)


def test_an_existing_pr_correction_keeps_its_pr_number_key():
    import json
    snap = {"repo": REPO, "task_type": "existing_pr_correction", "pr_number": 77,
            "head_sha": "a" * 40, "description": f"See {URL}/pull/99",
            "context": json.dumps({"branch": "feature/x", "base_branch": "main"})}
    assert apis._fly_receipt_key(snap, "ent_fix") == f"{REPO}#77"


# ── 1b. Receipts stored under a text-derived key are still found ─────────────

def _ledger(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    monkeypatch.setenv("APIS_FLY_LEDGER_FILE", str(path))
    return fly_runner.FlyLedger(path)


def test_old_text_derived_receipt_is_still_found_for_the_task_that_wrote_it(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path, monkeypatch)
    # Written before this change, when "PR markmhendrickson/ateles#77" keyed it.
    assert ledger.reserve_delivery(f"{REPO}#77", {
        "status": "opened", "branch": "b", "run_id": "", "token": "x", "task_id": "ent_old"})
    snap = {"repo": REPO, "description": f"Follow PR {REPO}#77"}
    key = apis._fly_receipt_key(snap, "ent_old")
    assert key == f"{REPO}#task:ent_old"
    blocker = build_delivery.fly_delivery_blocker(key)
    assert "already recorded" in blocker
    # The refusal names the key the operator's clear command looks up.
    assert f"{REPO}#77" in blocker
    # Another task citing the same PR is not that task's delivery.
    assert build_delivery.fly_delivery_blocker(f"{REPO}#task:ent_new") == ""


def test_a_correction_or_lens_receipt_naming_the_task_is_not_its_first_delivery(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path, monkeypatch)
    assert ledger.reserve_delivery(f"{REPO}#77", {
        "status": "updated", "branch": "b", "run_id": "", "token": "x", "task_id": "ent_t",
        "existing_pr": {"pr_number": 77}})
    assert build_delivery.fly_delivery_blocker(f"{REPO}#task:ent_t") == ""


def test_a_receipt_in_another_repository_is_not_found_by_task_id(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path, monkeypatch)
    assert ledger.reserve_delivery("markmhendrickson/other#77", {
        "status": "opened", "branch": "b", "run_id": "", "token": "x", "task_id": "ent_t"})
    assert build_delivery.fly_delivery_blocker(f"{REPO}#task:ent_t") == ""


# ── 2. A refused approved release leaves a retryable, explained state ───────

TASK = "ent_task_held"


class _Notifier:
    def __init__(self):
        self.sent = []

    def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))

    def clear_dedupe(self, key):
        pass


@pytest.fixture
def held(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    monkeypatch.setenv("APIS_FLY_LEDGER_FILE", str(path))
    writes: list = []
    spawns: list = []
    saved: dict = {}

    def _write(entity_id, status, **kwargs):
        writes.append((entity_id, status, kwargs))
        saved.update(status=status.value, blocked_reason=kwargs.get("reason"))
        return True

    async def _spawn(*args, **kwargs):
        spawns.append((args, kwargs))

    monkeypatch.setattr(apis, "set_task_status", _write)
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda eid: dict(saved))
    monkeypatch.setattr(apis, "_spawn_harness_skill", _spawn)
    monkeypatch.setattr(apis, "run_skill", _spawn)
    return fly_runner.FlyLedger(path), path, writes, spawns


def _task(**extra) -> dict:
    return {"title": "t", "status": "awaiting_approval", "repo": REPO, "issue_number": 12, **extra}


def _other_tasks_live_run(ledger) -> None:
    assert ledger.reserve_delivery(f"{REPO}#12", {
        "status": "launching", "branch": "b", "run_id": "", "token": "x",
        "task_id": "ent_other"})


def test_refused_approved_release_is_blocked_with_why_and_retry(held):
    ledger, _, writes, spawns = held
    _other_tasks_live_run(ledger)
    before = ledger.delivery_receipts()
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    assert spawns == []
    assert [(e, s) for e, s, _ in writes] == [(TASK, apis.TaskStatus.BLOCKED)]
    reason = writes[0][2]["reason"]
    assert "approved release not started" in reason and "Fly run is in flight" in reason
    assert "reissue_held_checkpoints.py --task " + TASK in reason
    assert "no Fly delivery was reserved" in reason
    assert writes[0][2]["key_suffix"] == "approved-fly-refused"
    # No second delivery: the ledger is exactly as it was.
    assert ledger.delivery_receipts() == before
    assert notifier.sent and "could not be read back" not in notifier.sent[0][0][0]


def test_a_failed_read_back_is_reported(held, monkeypatch):
    ledger, _, writes, _ = held
    _other_tasks_live_run(ledger)
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda eid: {"status": "awaiting_approval"})
    notifier = _Notifier()
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", notifier, gate_override=True))
    assert writes and "could not be read back" in notifier.sent[0][0][0]


def test_unreadable_ledger_on_approved_release_is_blocked(held):
    _, path, writes, spawns = held
    path.write_text("{not json")
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Notifier(), gate_override=True))
    assert spawns == []
    assert [s for _, s, _ in writes] == [apis.TaskStatus.BLOCKED]
    reason = writes[0][2]["reason"]
    assert "could not be read" in reason and "unknown until the ledger reads" in reason
    assert "no Fly delivery was reserved" not in reason


def test_each_release_writes_its_own_refusal(held):
    ledger, _, writes, _ = held
    _other_tasks_live_run(ledger)
    for checkpoint in ("ent_cp_1", "ent_cp_2"):
        asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Notifier(),
                                       gate_override=True, release_key=checkpoint))
    assert [w[2]["key_suffix"] for w in writes] == [
        "approved-ent_cp_1-fly-refused", "approved-ent_cp_2-fly-refused"]


def test_the_tasks_own_live_run_is_left_untouched(held):
    ledger, _, writes, spawns = held
    assert ledger.reserve_delivery(f"{REPO}#12", {
        "status": "launching", "branch": "b", "run_id": "", "token": "x", "task_id": TASK})
    asyncio.run(apis.dispatch_task(TASK, _task(), "approved", _Notifier(), gate_override=True))
    assert writes == [] and spawns == []


def test_a_task_not_held_is_left_untouched(held):
    ledger, _, writes, spawns = held
    _other_tasks_live_run(ledger)
    asyncio.run(apis.dispatch_task(TASK, _task(status="executing"), "approved", _Notifier(),
                                   gate_override=True))
    assert writes == [] and spawns == []


def test_a_refusal_without_an_approval_writes_nothing(held):
    ledger, _, writes, spawns = held
    _other_tasks_live_run(ledger)
    asyncio.run(apis.dispatch_task(TASK, _task(status="pending"), "reconcile", _Notifier()))
    assert writes == [] and spawns == []
