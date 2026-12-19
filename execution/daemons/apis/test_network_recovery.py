"""Synthetic executing-task recovery checks: no network or child process is used."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import apis  # noqa: E402
import build_delivery  # noqa: E402
import fly_runner  # noqa: E402
from lib.daemon_runtime import artifact_resolver  # noqa: E402
from lib.daemon_runtime.task_lifecycle import FieldWrite  # noqa: E402

TASK = "ent_synthetic_recovery"
KEY = "owner/repo#task:" + TASK
URL = "https://github.com/owner/repo/pull/42"


class Notice:
    def __init__(self):
        self.sent = []

    def send(self, message, **kwargs):
        self.sent.append(message)
        return True  # Notifier.send: True when delivered


@pytest.fixture
def world(monkeypatch):
    row = {"status": "executing", "title": "Build", "repo": "owner/repo",
           "assigned_to": "cicada", "action_type": "open_or_merge_pr"}
    version = {"n": 1}
    writes = []
    ledger = {"deliveries": {}, "in_flight": {}, "owners": {}}

    def query(*args, **kwargs):
        assert kwargs.get("strict") is True
        wanted = kwargs["snapshot_filters"]["status"]["value"]
        return [{"entity_id": TASK, "snapshot": dict(row)}] if row["status"] == wanted else []

    def read_versioned(task_id):
        return dict(row), f"v{version['n']}"

    def save_if_version(task_id, field, value, *, expected_version, **kwargs):
        assert task_id == TASK
        if expected_version != f"v{version['n']}":
            return FieldWrite(False, conflict=True)
        row[field] = value
        writes.append((field, value))
        version["n"] += 1
        return FieldWrite(True, version=f"v{version['n']}")

    def unconditional(*args, **kwargs):
        raise AssertionError("recovery used an unconditional status write")

    monkeypatch.setattr(apis, "query_all_entities", query)
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda _: dict(row))
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", read_versioned)
    monkeypatch.setattr(apis, "set_task_status", unconditional)
    monkeypatch.setattr(apis, "set_task_field_if_version", save_if_version)
    monkeypatch.setattr(build_delivery, "_delivery_ledger",
                        lambda: SimpleNamespace(snapshot=lambda: ledger))
    monkeypatch.setattr(apis, "_tasks_in_dispatch", {})
    monkeypatch.setattr(apis, "_detached_runs_in_progress", set())
    monkeypatch.setattr(apis, "_last_recovery_notice", [()])
    return row, writes, ledger


def _statuses(writes):
    return [value for field, value in writes if field == "status"]


def _no_delivery(ledger, **extra):
    ledger["deliveries"][KEY] = {"task_id": TASK, "status": "not_delivered",
                                 "run_id": "fly-x", **extra}


def _opened(ledger, **extra):
    ledger["deliveries"][KEY] = {"task_id": TASK, "status": "opened", "run_id": "fly-done",
                                 "pr_number": 42, "pr_url": URL, "readback": "passed",
                                 **extra}


def _recover(notice=None):
    return asyncio.run(apis.recover_stranded_tasks(notice or Notice()))


# --- positive evidence -------------------------------------------------------

def test_finished_undelivered_run_is_blocked_for_reconciliation_and_starts_nothing(
        world, monkeypatch):
    row, writes, ledger = world
    _no_delivery(ledger, commit=None)

    async def forbidden(*args, **kwargs):
        raise AssertionError("recovery started a process")
    monkeypatch.setattr(apis, "_spawn_harness_skill", forbidden)
    monkeypatch.setattr(apis, "dispatch_task", forbidden)
    notice = Notice()
    assert _recover(notice)["blocked"] == 1
    assert row["status"] == "blocked"
    assert row["blocked_reason"].startswith(apis._RECOVERY_RECONCILE_NOTE)
    assert "receipt status not_delivered" in row["blocked_reason"]
    assert "no commit recorded" in row["blocked_reason"]
    assert "branch read-back: not performed" in row["blocked_reason"]
    assert [f for f, _ in writes] == ["blocked_reason", "status"]  # status last
    assert "automatic retry is not part of this change" in notice.sent[0]
    # Blocked is not executing: the next pass writes nothing more.
    assert _recover(notice)["blocked"] == 0 and len(writes) == 2


def test_recovery_has_no_retry_entrance():
    assert not hasattr(apis, "resume_requeued_tasks")
    assert not hasattr(apis, "_requeue_stranded_task")


@pytest.mark.parametrize("receipt_commit,evidence", [
    ("absent", "commit unknown (the receipt has no commit field)"),
    ("", "no commit recorded"),
    (None, "no commit recorded"),
    ("b" * 40, "commit " + "b" * 40 + " recorded"),
    ("not-a-sha", "commit unknown (the receipt's commit field is malformed)"),
])
def test_omitted_commit_is_recorded_as_unknown_never_as_no_commit(world, receipt_commit,
                                                                   evidence):
    row, _, ledger = world
    if receipt_commit == "absent":
        _no_delivery(ledger)
    else:
        _no_delivery(ledger, commit=receipt_commit)
    assert _recover()["blocked"] == 1
    assert evidence in row["blocked_reason"]
    if receipt_commit == "absent":
        assert "no commit recorded" not in row["blocked_reason"]


def test_finished_delivered_run_is_marked_done_without_relaunch(world):
    row, writes, ledger = world
    _opened(ledger)
    assert _recover()["done"] == 1
    assert row["status"] == "done" and row["result"] == URL
    assert [f for f, _ in writes] == ["result", "blocked_reason", "status"]


def test_pushed_branch_is_done_only_after_a_matching_remote_head(world, monkeypatch):
    row, _, ledger = world
    commit = "a" * 40
    ledger["deliveries"][KEY] = {"task_id": TASK, "status": "pr_failed", "run_id": "fly-done",
                                 "branch": "cicada/recovery", "commit": commit}
    calls = []
    monkeypatch.setattr(artifact_resolver, "read_back_delivered_branch",
                        lambda **kw: calls.append(kw["commit"]) or True)
    assert _recover()["done"] == 1 and row["status"] == "done"
    assert row["result"] == f"https://github.com/owner/repo/commit/{commit}"
    assert calls == [commit]


def test_unproven_pushed_branch_is_blocked_with_the_read_back_result(world, monkeypatch):
    row, _, ledger = world
    commit = "a" * 40
    ledger["deliveries"][KEY] = {"task_id": TASK, "status": "pr_failed", "run_id": "fly-done",
                                 "branch": "cicada/recovery", "commit": commit}
    monkeypatch.setattr(artifact_resolver, "read_back_delivered_branch", lambda **kw: False)
    assert _recover()["blocked"] == 1 and row["status"] == "blocked"
    assert "branch read-back: not proven" in row["blocked_reason"]
    assert f"commit {commit} recorded" in row["blocked_reason"]


@pytest.mark.parametrize("missing", ["branch", "commit", "z" * 40, "A" * 40])
def test_pushed_branch_with_an_absent_field_is_never_read_back(world, monkeypatch, missing):
    row, _, ledger = world
    entry = {"task_id": TASK, "status": "pr_failed", "run_id": "fly-done",
             "branch": "cicada/recovery", "commit": "a" * 40}
    if missing in entry:
        del entry[missing]
    else:
        entry["commit"] = missing  # present but not a full lowercase sha
    ledger["deliveries"][KEY] = entry
    monkeypatch.setattr(artifact_resolver, "read_back_delivered_branch",
                        lambda **kw: pytest.fail("read back without a recorded field"))
    assert _recover()["blocked"] == 1 and row["status"] == "blocked"
    assert "branch read-back: not performed" in row["blocked_reason"]


def test_task_in_dispatch_here_is_left_to_that_dispatch(world, monkeypatch):
    _, writes, ledger = world
    _no_delivery(ledger)
    monkeypatch.setattr(apis, "_tasks_in_dispatch", {TASK: 1})
    assert _recover()["blocked"] == 0 and writes == []


# --- no positive evidence: leave the task alone, one notice ----------------

def test_no_receipt_is_not_evidence_a_run_never_started(world):
    row, writes, _ = world
    notice = Notice()
    counts = _recover(notice)
    assert counts["unknown"] == 1 and writes == [] and row["status"] == "executing"
    assert len(notice.sent) == 1 and TASK in notice.sent[0]


def test_an_unchanged_outcome_is_not_resent_every_pass(world):
    notice = Notice()
    _recover(notice)
    _recover(notice)
    assert len(notice.sent) == 1


@pytest.mark.parametrize("dead,expected", [(True, "unknown"), (False, None)])
def test_reservation_in_flight_is_never_moved(world, monkeypatch, dead, expected):
    """A dead dispatcher owner does not prove its Fly machine stopped."""
    row, writes, ledger = world
    _no_delivery(ledger)
    ledger["in_flight"]["fly-x"] = {"owner": "old-dispatcher"}
    ledger["owners"]["old-dispatcher"] = {"id": "old-dispatcher"}
    monkeypatch.setattr(fly_runner, "owner_provably_dead", lambda _: dead)
    notice = Notice()
    counts = _recover(notice)
    assert counts["blocked"] == 0 and writes == [] and row["status"] == "executing"
    assert counts["unknown"] == (1 if expected else 0)
    assert len(notice.sent) == (1 if expected else 0)
    # Once the reaper settles the reservation, the task is blocked for reconciliation.
    del ledger["in_flight"]["fly-x"]
    assert _recover()["blocked"] == 1 and row["status"] == "blocked"


def test_strict_inventory_read_raising_makes_no_writes_and_one_notice(world, monkeypatch):
    row, writes, ledger = world
    _no_delivery(ledger)

    def broken(*args, **kwargs):
        raise OSError("inventory unavailable")
    monkeypatch.setattr(apis, "query_all_entities", broken)
    notice = Notice()
    counts = _recover(notice)
    assert writes == [] and counts["unknown"] == 1 and len(notice.sent) == 1
    assert row["status"] == "executing"


_RECEIPT = {KEY: {"task_id": TASK, "status": "not_delivered", "run_id": "fly-x"}}


@pytest.mark.parametrize("ledger_doc", ["raise", None, {"deliveries": _RECEIPT},
                                        {"deliveries": _RECEIPT, "in_flight": {}},
                                        {"in_flight": {}, "owners": {}},
                                        {"deliveries": [], "in_flight": {}, "owners": {}}])
def test_unreadable_or_partial_ledger_makes_no_writes(world, monkeypatch, ledger_doc):
    row, writes, _ = world

    def snapshot():
        if ledger_doc == "raise":
            raise OSError("ledger unavailable")
        return ledger_doc
    monkeypatch.setattr(build_delivery, "_delivery_ledger",
                        lambda: SimpleNamespace(snapshot=snapshot))
    notice = Notice()
    counts = _recover(notice)
    assert writes == [] and row["status"] == "executing"
    assert counts["unknown"] == 1 and counts["scanned"] == 0 and len(notice.sent) == 1
    assert "could not read the full task inventory" in notice.sent[0]


@pytest.mark.parametrize("read", ["raise", None, "done", "routed"])
def test_unreadable_task_read_is_left_alone(world, monkeypatch, read):
    _, writes, ledger = world
    _no_delivery(ledger)

    def fetch(_):
        if read == "raise":
            raise OSError("task unavailable")
        return None if read is None else {"status": read}
    monkeypatch.setattr(apis, "fetch_task_snapshot", fetch)
    counts = _recover()
    assert writes == [] and counts["unknown"] == 1 and counts["blocked"] == 0


def test_duplicate_receipts_for_one_task_are_unknown(world):
    row, writes, ledger = world
    for run in ("fly-a", "fly-b"):
        ledger["deliveries"][f"owner/repo#{run}"] = {
            "task_id": TASK, "status": "not_delivered", "run_id": run}
    assert _recover()["unknown"] == 1 and writes == [] and row["status"] == "executing"


@pytest.mark.parametrize("status", ["unknown", "unreported", "launching",
                                    "a-future-status", "", None, "absent"])
def test_unsettled_or_unrecognized_receipt_status_is_left_alone(world, status):
    row, writes, ledger = world
    entry = {"task_id": TASK, "status": status, "run_id": "fly-x"}
    if status == "absent":
        del entry["status"]
    ledger["deliveries"][KEY] = entry
    assert _recover()["unknown"] == 1 and writes == [] and row["status"] == "executing"


@pytest.mark.parametrize("status", ["pr_failed", "push_failed", "no_time", "opened",
                                    "updated", "no_changes", "clone_failed"])
def test_settled_receipt_without_proof_is_blocked_with_its_status(world, status):
    row, _, ledger = world
    ledger["deliveries"][KEY] = {"task_id": TASK, "status": status, "run_id": "fly-x"}
    assert _recover()["blocked"] == 1 and row["status"] == "blocked"
    assert f"receipt status {status};" in row["blocked_reason"]


@pytest.mark.parametrize("extra", [{"run_id": None}, {"run_id": ["x"]}])
def test_no_delivery_receipt_with_a_bad_run_id_is_unknown(world, extra):
    row, writes, ledger = world
    _no_delivery(ledger, **extra)
    assert _recover()["unknown"] == 1 and writes == [] and row["status"] == "executing"


# --- receipt identity -------------------------------------------------------

@pytest.mark.parametrize("key,entry_task", [
    (KEY, "ent_another_task"),                    # key names us, receipt another task
    (KEY, None),                                  # receipt records no task
    ("other/repo#task:" + TASK, TASK),            # another repository's key
    ("owner/repo#task:ent_another_task", TASK),   # key for another task
    ("owner/repo#7", TASK),                       # issue key this task does not derive
])
@pytest.mark.parametrize("status", ["opened", "not_delivered"])
def test_receipt_with_disagreeing_identifiers_is_not_proof(world, key, entry_task, status):
    row, writes, ledger = world
    entry = {"status": status, "run_id": "fly-other", "pr_number": 42, "pr_url": URL,
             "readback": "passed"}
    if entry_task is not None:
        entry["task_id"] = entry_task
    ledger["deliveries"][key] = entry
    counts = _recover()
    assert counts["done"] == 0 and counts["blocked"] == 0 and counts["unknown"] == 1
    assert writes == [] and row["status"] == "executing"


@pytest.mark.parametrize("extra", [
    {"pr_url": "https://github.com/other/repo/pull/42"},
    {"pr_url": "https://github.com/owner/repo/pull/43"},
    {"pr_number": "42"}, {"pr_number": None}, {"pr_number": True},
    {"readback": "failed"}, {"pr_url": None},
])
def test_delivery_receipt_with_disagreeing_pull_request_is_not_proof(world, extra):
    row, _, ledger = world
    _opened(ledger, **extra)
    counts = _recover()
    assert counts["done"] == 0 and counts["blocked"] == 1 and row["status"] == "blocked"
    assert "result" not in row


@pytest.mark.parametrize("entry_task", ["ent_another_task", None])
def test_receipt_with_disagreeing_identifiers_never_proves_a_branch(world, monkeypatch,
                                                                    entry_task):
    row, writes, ledger = world
    entry = {"status": "pr_failed", "run_id": "fly-x", "branch": "b", "commit": "c" * 40}
    if entry_task:
        entry["task_id"] = entry_task
    ledger["deliveries"][KEY] = entry
    monkeypatch.setattr(artifact_resolver, "read_back_delivered_branch",
                        lambda **kw: pytest.fail("a foreign receipt was used as proof"))
    assert _recover()["unknown"] == 1 and writes == [] and row["status"] == "executing"


# --- conditional writes -----------------------------------------------------

@pytest.mark.parametrize("prepare", [_no_delivery, _opened])
def test_task_completed_between_read_and_write_is_not_reopened(world, monkeypatch, prepare):
    """Each recovery write is conditioned on the version read with ``executing``."""
    row, writes, ledger = world
    prepare(ledger)
    real_read = apis.fetch_task_snapshot_and_version

    def read_then_complete(task_id):
        snap, version = real_read(task_id)
        row["status"] = "done"  # another worker completes the task right after the read
        return snap, version + "-stale"
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version", read_then_complete)
    counts = _recover()
    assert counts["blocked"] == 0 and counts["done"] == 0 and counts["unknown"] == 1
    assert row["status"] == "done" and writes == []


def test_task_terminal_at_write_time_is_never_moved(world, monkeypatch):
    row, writes, ledger = world
    _no_delivery(ledger)
    real_fetch = apis.fetch_task_snapshot

    def fetch(task_id):
        snap = real_fetch(task_id)
        row["status"] = "done"  # completed after the scan's own read
        return snap
    monkeypatch.setattr(apis, "fetch_task_snapshot", fetch)
    counts = _recover()
    assert counts["blocked"] == 0 and row["status"] == "done" and writes == []


@pytest.mark.parametrize("status", ["done", "declined", "superseded", "completed"])
def test_conditional_write_never_writes_from_a_terminal_status(world, monkeypatch, status):
    _, writes, _ = world
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version",
                        lambda _: pytest.fail("a terminal task was read for writing"))
    assert not apis._conditional_recovery_write(TASK, status, [("status", "routed")], "t")
    assert writes == []


@pytest.mark.parametrize("prepare", [_no_delivery, _opened])
def test_sequence_stops_when_a_committed_write_returns_no_version(world, monkeypatch, prepare):
    """A later write is never conditioned on a re-read made after the version
    proof was lost, even when the task still reads ``executing``."""
    row, writes, ledger = world
    prepare(ledger)

    def no_version(task_id, field, value, *, expected_version, **kwargs):
        row[field] = value
        writes.append((field, value))
        return FieldWrite(True, version=None)
    monkeypatch.setattr(apis, "set_task_field_if_version", no_version)
    counts = _recover()
    assert counts["done"] == 0 and counts["blocked"] == 0 and counts["unknown"] == 1
    assert len(writes) == 1 and row["status"] == "executing"


@pytest.mark.parametrize("prepare", [_no_delivery, _opened])
def test_write_reported_committed_but_not_read_back_is_unknown(world, monkeypatch, prepare):
    """The status write reports success, but the read-back shows another status."""
    row, _, ledger = world
    prepare(ledger)
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: FieldWrite(True, version="v9"))  # nothing persisted
    notice = Notice()
    counts = _recover(notice)
    assert counts["blocked"] == 0 and counts["done"] == 0 and counts["unknown"] == 1
    assert row["status"] == "executing" and TASK in notice.sent[0]


# --- end to end on a real ledger file ---------------------------------------

def _real_ledger(tmp_path, monkeypatch, settled: dict) -> None:
    """Reserve and settle one receipt through the FlyLedger the dispatcher uses."""
    ledger = fly_runner.FlyLedger(tmp_path / "fly_ledger.json")
    assert ledger.reserve_delivery(KEY, {"status": "launching", "branch": "cicada/recovery",
                                         "run_id": "", "token": "t1", "task_id": TASK})
    assert ledger.settle_delivery(KEY, "t1", {"token": "t1", "run_id": "fly-real",
                                              "branch": "cicada/recovery", **settled})
    monkeypatch.setattr(build_delivery, "_delivery_ledger", lambda: ledger)


def test_real_ledger_pushed_branch_proven_is_done(world, tmp_path, monkeypatch):
    row, _, _ = world
    commit = "c" * 40
    _real_ledger(tmp_path, monkeypatch, {"status": "pr_failed", "commit": commit})
    reads = []

    def branch_view(repo, branch, token):
        reads.append((repo, branch))
        return 0, json.dumps({"ref": "refs/heads/cicada/recovery",
                              "object": {"type": "commit", "sha": commit}})
    monkeypatch.setattr(artifact_resolver, "_gh_branch_view", branch_view)
    from lib import github_app_token
    monkeypatch.setattr(github_app_token, "identity_token", lambda *a: "scoped")
    assert _recover()["done"] == 1 and row["status"] == "done"
    assert row["result"] == f"https://github.com/owner/repo/commit/{commit}"
    assert reads == [("owner/repo", "cicada/recovery")]


def test_real_ledger_prefix_ref_answer_is_blocked_not_done(world, tmp_path, monkeypatch):
    row, _, _ = world
    commit = "c" * 40
    _real_ledger(tmp_path, monkeypatch, {"status": "pr_failed", "commit": commit})
    monkeypatch.setattr(artifact_resolver, "_gh_branch_view", lambda *a: (
        0, json.dumps([{"ref": "refs/heads/cicada/recovery-2",
                        "object": {"type": "commit", "sha": commit}}])))
    from lib import github_app_token
    monkeypatch.setattr(github_app_token, "identity_token", lambda *a: "scoped")
    assert _recover()["blocked"] == 1 and row["status"] == "blocked"
    assert "branch read-back: not proven" in row["blocked_reason"]


def test_real_ledger_not_delivered_is_blocked_with_its_evidence(world, tmp_path, monkeypatch):
    row, _, _ = world
    _real_ledger(tmp_path, monkeypatch, {"status": "not_delivered", "commit": None})

    async def forbidden(*args, **kwargs):
        raise AssertionError("recovery dispatched the task again")
    monkeypatch.setattr(apis, "dispatch_task", forbidden)
    assert _recover()["blocked"] == 1 and row["status"] == "blocked"
    assert "Fly run fly-real settled with receipt status not_delivered" in row["blocked_reason"]
    assert "no commit recorded" in row["blocked_reason"]


# --- notice identity and delivery -------------------------------------------

class ScriptedNotice:
    """Returns each scripted result in turn; an Exception instance is raised."""

    def __init__(self, *results):
        self.results = list(results)
        self.sent = []

    def send(self, message, **kwargs):
        self.sent.append(message)
        result = self.results.pop(0) if self.results else True
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def outcomes(monkeypatch):
    """Executing task ids and the outcome each pass decides for them."""
    state = {"tasks": {}}

    def query(*args, **kwargs):
        return [{"entity_id": task_id, "snapshot": {}} for task_id in state["tasks"]]

    async def recover_one(task_id, doc):
        return state["tasks"][task_id]

    monkeypatch.setattr(apis, "query_all_entities", query)
    monkeypatch.setattr(apis, "_recover_one", recover_one)
    monkeypatch.setattr(build_delivery, "_delivery_ledger", lambda: SimpleNamespace(
        snapshot=lambda: {"deliveries": {}, "in_flight": {}, "owners": {}}))
    monkeypatch.setattr(apis, "_tasks_in_dispatch", {})
    monkeypatch.setattr(apis, "_detached_runs_in_progress", set())
    monkeypatch.setattr(apis, "_last_recovery_notice", [()])
    return state


def test_different_tasks_done_with_equal_counts_each_notify(outcomes):
    notice = ScriptedNotice()
    outcomes["tasks"] = {"ent_task_a": "done"}
    _recover(notice)
    outcomes["tasks"] = {"ent_task_b": "done"}
    _recover(notice)
    assert len(notice.sent) == 2
    assert notice.sent[0] == notice.sent[1]  # same text, different outcome


def test_same_outcome_set_twice_notifies_once(outcomes):
    notice = ScriptedNotice()
    outcomes["tasks"] = {"ent_task_a": "blocked", "ent_task_b": "unknown"}
    _recover(notice)
    _recover(notice)
    assert len(notice.sent) == 1


def test_changed_outcome_set_notifies_again(outcomes):
    notice = ScriptedNotice()
    outcomes["tasks"] = {"ent_task_a": "unknown"}
    _recover(notice)
    outcomes["tasks"] = {"ent_task_a": "unknown", "ent_task_b": "unknown"}
    _recover(notice)
    assert len(notice.sent) == 2


def test_same_task_changing_outcome_kind_notifies_again(outcomes):
    notice = ScriptedNotice()
    outcomes["tasks"] = {"ent_task_a": "unknown"}
    _recover(notice)
    outcomes["tasks"] = {"ent_task_a": "blocked"}
    _recover(notice)
    assert len(notice.sent) == 2


def test_failed_send_is_retried_on_the_next_pass(outcomes):
    notice = ScriptedNotice(False, True)
    outcomes["tasks"] = {"ent_task_a": "unknown"}
    _recover(notice)
    _recover(notice)
    assert len(notice.sent) == 2
    _recover(notice)  # delivered on the second pass: not re-sent
    assert len(notice.sent) == 2


def test_raising_send_neither_poisons_the_cache_nor_stops_the_pass(outcomes):
    notice = ScriptedNotice(RuntimeError("transport down"), True)
    outcomes["tasks"] = {"ent_task_a": "done", "ent_task_b": "blocked"}
    counts = _recover(notice)
    assert counts["done"] == 1 and counts["blocked"] == 1
    _recover(notice)
    assert len(notice.sent) == 2
    _recover(notice)
    assert len(notice.sent) == 2


def test_failed_inventory_notice_is_retried(outcomes, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("down")
    monkeypatch.setattr(apis, "query_all_entities", broken)
    notice = ScriptedNotice(False, True)
    _recover(notice)
    _recover(notice)
    _recover(notice)
    assert len(notice.sent) == 2
    assert all("could not read the full task inventory" in m for m in notice.sent)


def test_outcome_that_recurs_after_a_clear_pass_notifies_again(outcomes):
    notice = ScriptedNotice()
    outcomes["tasks"] = {"ent_task_a": "unknown"}
    _recover(notice)
    outcomes["tasks"] = {}
    _recover(notice)
    outcomes["tasks"] = {"ent_task_a": "unknown"}
    _recover(notice)
    assert len(notice.sent) == 2
