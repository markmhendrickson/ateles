"""A dead Fly queue waiter is reported, never relaunched."""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import apis
import build_delivery
import fly_queue_report as report
import fly_runner


RUN = "fly-0123456789abcdef"
TASK = "ent_task"


def _record_owner(ledger, *, stale=False, dead=False):
    owner = fly_runner.this_process_owner("old")
    if dead:
        owner["pid"] = 999999999
    heartbeat = ledger._clock() - 10_000 if stale else ledger._clock()
    with ledger._locked():
        doc = ledger._load()
        doc["owners"]["old"] = {**owner, "heartbeat": heartbeat}
        ledger._save(doc)
    assert ledger.snapshot()["owners"]["old"]["heartbeat"] == heartbeat


def _present_empty_waiters(ledger):
    document = json.loads(ledger.path.read_text(encoding="utf-8"))
    document["queue_waiters"] = {}
    ledger.path.write_text(json.dumps(document), encoding="utf-8")


class Notices:
    def __init__(self):
        self.messages = []
        self.keys = set()
        self.send_kwargs = []

    def send(self, message, *, dedupe_key, **kwargs):
        self.send_kwargs.append({"dedupe_key": dedupe_key, **kwargs})
        if dedupe_key not in self.keys:
            self.messages.append(message)
            self.keys.add(dedupe_key)
        return True

    def release_dedupe(self, key):
        self.keys.discard(key)


def _setup(monkeypatch, *, dead=True, active=False, complete=True):
    notes = {"value": "", "version": "v1", "writes": 0}
    owner = {"id": "owner", "pid": 999999, "start": "1", "host": "test", "heartbeat": 1}
    row = {"provider": "codex", "task_id": TASK, "owner": "owner",
           "entered_at": 1, "updated_at": 1, "review": False}

    class Ledger:
        path = Path(__file__)

        def __init__(self, _):
            pass

        def snapshot(self):
            return {"owners": {"owner": owner}, "queue_waiters": {RUN: row}}

    async def collect(_):
        return {"complete": complete,
                "machines": [{"run_id": RUN if active else None, "job_run_id": None}]}

    def read(_):
        return {"notes": notes["value"]}, notes["version"]

    def write(_, field, value, *, expected_version, **_kw):
        assert field == "notes" and expected_version == notes["version"]
        notes["value"] = value
        notes["version"] = "v2"
        notes["writes"] += 1
        return type("Write", (), {"ok": True})()

    monkeypatch.setattr(report.fly_runner, "FlyLedger", Ledger)
    monkeypatch.setattr(report.fly_runner.FlyConfig, "from_env",
                        lambda: SimpleNamespace(ledger_path=Path(__file__)))
    monkeypatch.setattr(report.fly_runner, "owner_provably_dead", lambda _: dead)
    monkeypatch.setattr(report.fly_machine_status, "collect", collect)
    monkeypatch.setattr(report.fly_machine_status, "_check_envelope", lambda _: None)
    monkeypatch.setattr(report, "fetch_task_snapshot_and_version", read)
    monkeypatch.setattr(report, "set_task_field_if_version", write)
    return notes


def test_dead_waiter_gets_one_dated_note_and_one_alert(monkeypatch):
    notes = _setup(monkeypatch)
    notices = Notices()
    asyncio.run(report.report_dead_waiters(notices))
    asyncio.run(report.report_dead_waiters(notices))
    assert notes["writes"] == 1
    assert notes["value"].startswith("20")
    assert report.PREFIX + f"waiter {RUN}: owner process is dead" in notes["value"]
    assert len(notices.messages) == 1 and TASK in notices.messages[0]


def test_live_owner_is_ignored(monkeypatch):
    notes = _setup(monkeypatch, dead=False)
    notices = Notices()
    asyncio.run(report.report_dead_waiters(notices))
    assert notes["writes"] == 0 and notices.messages == []


def test_machine_run_gets_in_flight_note_without_alert(monkeypatch):
    notes = _setup(monkeypatch, active=True)
    notices = Notices()
    asyncio.run(report.report_dead_waiters(notices))
    assert "a run is in flight, so it was not re-queued" in notes["value"]
    assert notices.messages == []


def test_incomplete_machine_read_blocks_all_task_notes(monkeypatch):
    notes = _setup(monkeypatch, complete=False)
    notices = Notices()
    asyncio.run(report.report_dead_waiters(notices))
    assert notes["writes"] == 0
    assert len(notices.messages) == 1 and "unknown" in notices.messages[0]


def test_unreadable_ledger_blocks_all_task_notes(monkeypatch):
    notes = _setup(monkeypatch)
    notices = Notices()

    def unreadable(_):
        raise fly_runner.FlyLedgerError("unreadable")

    monkeypatch.setattr(report.fly_runner, "FlyLedger", unreadable)
    asyncio.run(report.report_dead_waiters(notices))
    assert notes["writes"] == 0
    assert len(notices.messages) == 1 and "unknown" in notices.messages[0]


def test_startup_settles_an_empty_launching_receipt_and_records_task_and_clears_waiter(
    monkeypatch, tmp_path
):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    key = "owner/repo#task:" + TASK
    assert ledger.reserve_delivery(key, {"status": "launching", "run_id": "",
                                         "commit": "", "task_id": TASK,
                                         "recorded_at": 1, "branch": "branch", "token": "t"})
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, state)
    notices = Notices()
    counts = asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert counts == {"receipts": 1}
    assert state["status"] == "blocked"
    assert "not_delivered and push not started" in state["notes"]
    assert "remote branch state was not independently verified" in state["blocked_reason"]
    assert RUN not in ledger.snapshot()["queue_waiters"]
    assert len(notices.messages) == 1 and TASK in notices.messages[0]
    assert ledger.delivery_receipts()[key]["status"] == "not_delivered"
    assert "settle_delivery_receipt" in (tmp_path / "ledger.json.audit.jsonl").read_text()


def test_startup_reports_two_dropped_builds_once_and_leaves_delivered_task_alone(
    monkeypatch, tmp_path
):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    tasks = {TASK: {"status": "executing", "notes": "", "version": 1},
             "ent_second": {"status": "executing", "notes": "", "version": 1},
             "ent_delivered": {"status": "executing", "notes": "", "version": 1},
             "ent_changed": {"status": "executing", "notes": "", "version": 1}}
    for index, task_id in enumerate(tasks):
        run_id = f"fly-{index + 1:016x}"
        ledger.queue_enter(run_id, "codex", task_id, "old", 1)
        key = "owner/repo#task:" + task_id
        entry = {"status": "launching", "run_id": "", "commit": "",
                 "task_id": task_id, "recorded_at": 1, "branch": "branch", "token": task_id}
        if task_id == "ent_delivered":
            entry.update(status="opened", run_id=run_id, commit="a" * 40)
        elif task_id == "ent_changed":
            entry["commit"] = "b" * 40
        assert ledger.reserve_delivery(key, entry)
    _record_owner(ledger, stale=True)
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda task_id: dict(tasks[task_id]))
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version",
                        lambda task_id: (dict(tasks[task_id]), str(tasks[task_id]["version"])))

    def write(task_id, field, value, *, expected_version, **_kw):
        state = tasks[task_id]
        assert expected_version == str(state["version"])
        state[field] = value
        state["version"] += 1
        return SimpleNamespace(ok=True, version=str(state["version"]))

    monkeypatch.setattr(apis, "set_task_field_if_version", write)
    notices = Notices()
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 2}
    assert all(tasks[task_id]["status"] == "blocked" for task_id in (TASK, "ent_second"))
    assert tasks["ent_delivered"]["status"] == "executing"
    assert tasks["ent_changed"]["status"] == "executing"
    assert set(ledger.snapshot()["queue_waiters"]) == {"fly-0000000000000003", "fly-0000000000000004"}
    assert len(notices.messages) == 1
    assert "tasks confirmed blocked (2)" in notices.messages[0]
    assert TASK in notices.messages[0] and "ent_second" in notices.messages[0]
    assert "ent_delivered: delivered or changed receipt" in notices.messages[0]


def test_startup_keeps_waiter_for_retry_when_task_write_fails(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, state)
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *args, **kwargs: SimpleNamespace(ok=False))
    notices = Notices()

    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 0}
    assert state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert len(notices.messages) == 1
    assert "tasks confirmed blocked (0): none" in notices.messages[0]
    assert "task updates unconfirmed (1): " + TASK in notices.messages[0]


def test_startup_reports_uncertain_cleanup_separately_from_confirmed_block(
        monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    _task_writes(monkeypatch, state)
    monkeypatch.setattr(ledger, "remove_dead_waiters",
                        lambda **_: (_ for _ in ()).throw(OSError("write unknown")))
    notices = Notices()
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 0}
    assert state["status"] == "blocked"
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert "tasks confirmed blocked (1): " + TASK in notices.messages[0]
    assert "waiters removed (0): none; cleanup unknown: True" in notices.messages[0]


def test_startup_unconfirmed_readback_does_not_claim_task_blocked(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    _task_writes(monkeypatch, state)
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *args, **kwargs: SimpleNamespace(ok=True, version="2"))
    notices = Notices()
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 0}
    assert state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert "tasks confirmed blocked (0): none" in notices.messages[0]
    assert "task updates unconfirmed (1): " + TASK in notices.messages[0]


def test_startup_does_not_block_task_with_live_machine_run(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)

    async def active_machines(_):
        return _machine_status(run_id=RUN)

    monkeypatch.setattr(apis.fly_machine_status, "collect", active_machines)
    _task_writes(monkeypatch, state)
    notices = Notices()
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 0}
    assert state["status"] == "executing" and state["notes"] == ""
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert "not touched: " + TASK + ": live machine run" in notices.messages[0]


def test_startup_recovers_dead_waiter_despite_unrelated_machine_run(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True, dead=True)
    other_run = "fly-1111111111111111"
    with ledger._locked():
        doc = ledger._load()
        doc["in_flight"][other_run] = {
            "run_id": other_run, "owner": "old", "started_at": 1, "deadline": 2,
            "max_cost_usd": 1, "login": False, "task_id": "ent_other"}
        ledger._save(doc)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    async def machine_read(_):
        return _machine_status(run_id=other_run)

    monkeypatch.setattr(apis.fly_machine_status, "collect", machine_read)
    _task_writes(monkeypatch, state)
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert state["status"] == "blocked"
    assert RUN not in ledger.snapshot()["queue_waiters"]
    assert other_run in ledger.snapshot()["in_flight"]
    assert "tasks confirmed blocked (1)" in notices.messages[0]


def test_startup_leaves_unknown_machine_owner_untouched(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True, dead=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    async def machine_read(_):
        return _machine_status(run_id="fly-2222222222222222")

    monkeypatch.setattr(apis.fly_machine_status, "collect", machine_read)
    _task_writes(monkeypatch, state)
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert "machine run owner unknown" in notices.messages[0]


def test_startup_fences_later_waiter_and_run_before_task_write(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True, dead=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    _task_writes(monkeypatch, state)
    original = apis._startup_task_evidence
    later_run = "fly-3333333333333333"
    injected = False

    def evidence(doc, task_id, machines):
        nonlocal injected
        result = original(doc, task_id, machines)
        if not injected:
            injected = True
            with ledger._locked():
                held = ledger._load()
                held["owners"]["new"] = {**fly_runner.this_process_owner("new"),
                                          "heartbeat": ledger._clock()}
                held["queue_waiters"][later_run] = {
                    "provider": "codex", "task_id": TASK, "owner": "new",
                    "entered_at": 4, "updated_at": 4, "review": False}
                held["in_flight"][later_run] = {
                    "run_id": later_run, "owner": "new", "started_at": 4,
                    "deadline": 5, "max_cost_usd": 1, "login": False, "task_id": TASK}
                ledger._save(held)
        return result

    monkeypatch.setattr(apis, "_startup_task_evidence", evidence)
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert injected and state["status"] == "executing"
    assert set(ledger.snapshot()["queue_waiters"]) == {RUN, later_run}
    assert later_run in ledger.snapshot()["in_flight"]
    assert "not touched: " + TASK in notices.messages[0]


@pytest.mark.parametrize("evidence,reason", [
    ("in_flight", "in-flight run"),
    ("delivered", "delivered or changed receipt"),
    ("review", "review waiter has no separate recovery record"),
])
def test_startup_preserves_waiter_when_other_work_owns_recovery(
        monkeypatch, tmp_path, evidence, reason):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1, review=evidence == "review")
    _record_owner(ledger, stale=True)
    if evidence == "in_flight":
        with ledger._locked():
            doc = ledger._load()
            doc["in_flight"][RUN] = {
                "run_id": RUN, "owner": "old", "started_at": 1, "deadline": 2,
                "max_cost_usd": 1, "login": False, "task_id": TASK}
            ledger._save(doc)
    elif evidence == "delivered":
        assert ledger.reserve_delivery("owner/repo#task:" + TASK, {
            "status": "opened", "run_id": RUN, "commit": "a" * 40,
            "task_id": TASK, "recorded_at": 1, "branch": "branch", "token": "t"})
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    _task_writes(monkeypatch, state)
    notices = Notices()
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 0}
    assert state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert reason in notices.messages[0]


def test_prior_orphaned_receipt_does_not_block_later_live_attempt(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    _present_empty_waiters(ledger)
    assert ledger.settle_orphaned_delivery(
        key, entry, TASK, 3, machine_status=_machine_status(), before=lambda: None)
    later_run = "fly-ffffffffffffffff"
    with ledger._locked():
        doc = ledger._load()
        doc["owners"]["new"] = {**fly_runner.this_process_owner("new"),
                                "heartbeat": ledger._clock()}
        ledger._save(doc)
    read_snapshot = ledger.snapshot
    reads = 0

    def snapshot():
        nonlocal reads
        reads += 1
        if reads == 3:  # after the candidate list, before the task write
            ledger.queue_enter(later_run, "codex", TASK, "new", 4)
        return read_snapshot()

    monkeypatch.setattr(ledger, "snapshot", snapshot)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: False)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    _task_writes(monkeypatch, state)
    notices = Notices()
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 0}
    assert state["status"] == "executing"
    assert later_run in ledger.snapshot()["queue_waiters"]
    assert "later attempt has a live or unknown waiter" in notices.messages[0]


def test_startup_receipt_ledger_write_failure_keeps_launching_receipt_and_logs_uncertain(
    monkeypatch, tmp_path, caplog
):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    _present_empty_waiters(ledger)
    audit = tmp_path / "ledger.json.audit.jsonl"
    real_save = ledger._save

    def failing_replacement(data):
        # the audit intent is already on disk when the replacement is saved
        if audit.exists() and '"stage": "settling"' in audit.read_text():
            raise OSError("ledger write failed")
        return real_save(data)

    monkeypatch.setattr(ledger, "_save", failing_replacement)
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, {"status": "executing", "notes": "", "version": 1})
    with caplog.at_level("ERROR"):
        counts = asyncio.run(apis.settle_orphaned_fly_startup())
    assert counts == {"receipts": 0}
    assert ledger.delivery_receipts()[key]["status"] == "launching"
    text = audit.read_text()
    assert '"stage": "settling"' in text and '"stage": "settled"' not in text
    assert any("receipt" in m and "uncertain (OSError)" in m for m in caplog.messages)


@pytest.mark.parametrize("fault,reason", [
    ("malformed", "its evidence is incomplete or malformed"),
    ("launched", "a run was already launched"),
    ("recent", "it was recorded after this daemon started"),
])
def test_startup_names_each_launching_receipt_it_leaves_alone_and_why(monkeypatch, tmp_path, caplog, fault, reason):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    if fault == "malformed":
        entry["branch"] = 5
    elif fault == "launched":
        entry["run_id"] = "fly-1"
    else:
        entry["recorded_at"] = time.time() + 3600
    assert ledger.reserve_delivery(key, entry)
    _present_empty_waiters(ledger)
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, {"status": "executing", "notes": "", "version": 1})
    with caplog.at_level("INFO"):
        counts = asyncio.run(apis.settle_orphaned_fly_startup())
    assert counts == {"receipts": 0}
    assert any(key in m and reason in m and "fly_delivery_receipt.py list" in m for m in caplog.messages)


def test_startup_reports_a_lost_closing_audit_line_without_calling_the_write_uncertain(
    monkeypatch, tmp_path, caplog
):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    _present_empty_waiters(ledger)
    import fly_delivery_receipt

    real_append = fly_delivery_receipt._append_audit

    def append(ledger_, line):
        if line.get("stage") == "settled":
            raise OSError("disk full")
        return real_append(ledger_, line)

    monkeypatch.setattr(fly_delivery_receipt, "_append_audit", append)
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, {"status": "executing", "notes": "", "version": 1})
    with caplog.at_level("INFO"):
        counts = asyncio.run(apis.settle_orphaned_fly_startup())
    assert counts == {"receipts": 1}
    assert ledger.delivery_receipts()[key]["status"] == "not_delivered"
    assert any("settled in the ledger" in m and "audit line was not written (OSError)" in m
               for m in caplog.messages)
    assert not any("uncertain" in m for m in caplog.messages)


def test_startup_leaves_live_owner_and_launched_receipt_untouched(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger)
    key = "owner/repo#task:" + TASK
    assert ledger.reserve_delivery(key, {"status": "launching", "run_id": RUN,
                                         "task_id": TASK, "recorded_at": 1,
                                         "branch": "branch", "token": "t"})
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: False)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, state)
    notices = Notices()
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 0}
    assert state["status"] == "executing"
    assert ledger.delivery_receipts()[key]["status"] == "launching"
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert "not touched: " + TASK + ": waiter owner live or unknown" in notices.messages[0]


def test_startup_leaves_launched_receipt_with_dead_waiter(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    key = "owner/repo#task:" + TASK
    assert ledger.reserve_delivery(key, {"status": "launching", "run_id": RUN,
                                         "task_id": TASK, "recorded_at": 1,
                                         "branch": "branch", "token": "t"})
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, state)
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"receipts": 0}
    assert ledger.delivery_receipts()[key]["status"] == "launching"
    assert state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]


@pytest.mark.parametrize("machine_answer", ["raises", "incomplete"])
def test_startup_leaves_dead_waiter_when_machine_read_fails_or_is_incomplete(
        monkeypatch, tmp_path, machine_answer):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)

    async def machine_read(_):
        if machine_answer == "raises":
            raise OSError("read failed")
        return {**_machine_status(), "complete": False}

    monkeypatch.setattr(apis.fly_machine_status, "collect", machine_read)
    _task_writes(monkeypatch, state)
    notices = Notices()
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 0}
    assert state["status"] == "executing"
    assert state["notes"] == ""
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert "tasks confirmed blocked (0): none" in notices.messages[0]
    assert "cleanup unknown: True" in notices.messages[0]
    assert "not touched: " + TASK + ": machine or ledger state unknown" in notices.messages[0]


@pytest.mark.parametrize("owner_dead", [False, None])
def test_startup_refuses_receipt_with_live_or_unknown_waiter(monkeypatch, tmp_path,
                                                             owner_dead):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger)
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: owner_dead)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"receipts": 0}
    assert ledger.delivery_receipts()[key] == entry
    assert RUN in ledger.snapshot()["queue_waiters"]


@pytest.mark.parametrize("machine_answer", ["raises", "incomplete", "active", "job_config"])
def test_startup_refuses_receipt_without_complete_clear_machine_read(
        monkeypatch, tmp_path, machine_answer):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    _present_empty_waiters(ledger)
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)

    async def machine_read(_):
        if machine_answer == "raises":
            raise OSError("read failed")
        if machine_answer == "incomplete":
            return {**_machine_status(), "complete": False}
        return (_machine_status(job_config=True) if machine_answer == "job_config"
                else _machine_status(run_id=RUN))

    monkeypatch.setattr(apis.fly_machine_status, "collect", machine_read)
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"receipts": 0}
    assert ledger.delivery_receipts()[key] == entry


@pytest.mark.parametrize("owner_dead", [False, None])
def test_ledger_refuses_receipt_with_live_or_unknown_waiter(tmp_path, monkeypatch,
                                                            owner_dead):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger)
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    monkeypatch.setattr(fly_runner, "owner_provably_dead", lambda _: owner_dead)
    assert not ledger.settle_orphaned_delivery(
        key, entry, TASK, 3, machine_status=_machine_status(),
        before=lambda: pytest.fail("audit called"))
    assert ledger.delivery_receipts()[key] == entry


@pytest.mark.parametrize("machine_answer", ["missing", "incomplete", "active",
                                           "job_config"])
def test_ledger_refuses_receipt_without_complete_clear_machine_read(
        tmp_path, machine_answer):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    _present_empty_waiters(ledger)
    machine_status = (None if machine_answer == "missing" else
                      {**_machine_status(), "complete": False} if machine_answer == "incomplete"
                      else _machine_status(job_config=True) if machine_answer == "job_config"
                      else _machine_status(run_id=RUN))
    assert not ledger.settle_orphaned_delivery(
        key, entry, TASK, 3, machine_status=machine_status,
        before=lambda: pytest.fail("audit called"))
    assert ledger.delivery_receipts()[key] == entry


def test_ledger_settles_receipt_with_only_dead_waiter_and_clear_machine_read(
        tmp_path, monkeypatch):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    monkeypatch.setattr(fly_runner, "owner_provably_dead", lambda _: True)
    assert ledger.settle_orphaned_delivery(
        key, entry, TASK, 3, machine_status=_machine_status(), before=lambda: None)
    settled = ledger.delivery_receipts()[key]
    assert settled["status"] == "not_delivered" and settled["orphaned_at"] == 3


@pytest.mark.parametrize("waiter_state", ["missing", "null", "list"])
def test_unknown_waiter_document_refuses_orphaned_receipt(
        monkeypatch, tmp_path, waiter_state):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    path = ledger.path
    document = json.loads(path.read_text(encoding="utf-8"))
    if waiter_state == "missing":
        document.pop("queue_waiters", None)
    else:
        document["queue_waiters"] = None if waiter_state == "null" else []
    path.write_text(json.dumps(document), encoding="utf-8")
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    _task_writes(monkeypatch, state)

    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"receipts": 0}
    assert state["status"] == "executing"
    assert json.loads(path.read_text(encoding="utf-8")) == document

    assert not ledger.settle_orphaned_delivery(
        key, entry, TASK, 3, machine_status=_machine_status(),
        before=lambda: pytest.fail("audit called"))
    assert json.loads(path.read_text(encoding="utf-8")) == document


def test_present_empty_waiter_document_settles_after_absent_one_refuses(
        monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "commit": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    _record_owner(ledger, stale=True)
    assert not ledger.settle_orphaned_delivery(
        key, entry, TASK, 3, machine_status=_machine_status(),
        before=lambda: pytest.fail("audit called"))
    _present_empty_waiters(ledger)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    _task_writes(monkeypatch, state)

    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"receipts": 1}
    assert state["status"] == "blocked"
    assert ledger.delivery_receipts()[key]["status"] == "not_delivered"


def test_cloud_only_startup_settlement_starts_no_agent(monkeypatch, tmp_path):
    monkeypatch.setenv("APIS_CLOUD_ONLY", "1")
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    assert ledger.reserve_delivery("owner/repo#task:" + TASK, {
        "status": "launching", "run_id": "", "task_id": TASK, "recorded_at": 1,
        "branch": "branch", "token": "t"})
    _present_empty_waiters(ledger)
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis, "run_skill", lambda *a, **k: pytest.fail("agent started"))
    monkeypatch.setattr(apis, "dispatch_task", lambda *a, **k: pytest.fail("dispatch started"))
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"receipts": 1}


def test_settled_runless_correction_can_be_superseded_against_same_head(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#42"
    head = "a" * 40
    target = build_delivery.ExistingPRTarget(42, "branch", "main", head)
    plan = build_delivery.FlyDeliveryPlan("owner/repo", "branch", "main", key, None,
                                          target=target, task_id=TASK)
    receipt = {"status": "launching", "run_id": "", "task_id": TASK,
               "recorded_at": 1, "branch": "branch", "token": "t",
               "existing_pr": {"pr_number": 42, "branch": "branch",
                               "base_branch": "main", "head_sha": head}}
    assert ledger.reserve_delivery(key, receipt)
    _present_empty_waiters(ledger)
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"receipts": 1}
    settled = ledger.delivery_receipts()[key]
    assert build_delivery.supersedable_correction(plan, key, settled)
    assert build_delivery.fly_delivery_entrance_blocker(
        key, receipt_key=key, target=target) == ""
    assert not build_delivery.supersedable_correction(
        build_delivery.FlyDeliveryPlan("owner/repo", "branch", "main", key, None,
                                        target=build_delivery.ExistingPRTarget(
                                            42, "branch", "main", "b" * 40)), key, settled)


def test_settlement_refuses_in_flight_task_and_failed_audit(tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    _record_owner(ledger, stale=True)
    with ledger._locked():
        doc = ledger._load()
        doc["in_flight"][RUN] = {
            "run_id": RUN, "owner": "old", "started_at": 1, "deadline": 2,
            "max_cost_usd": 1, "login": False, "task_id": TASK}
        doc["queue_waiters"] = {}
        ledger._save(doc)
    expected = ledger.delivery_receipts()[key]
    assert not ledger.settle_orphaned_delivery(
        key, expected, TASK, 3, before=lambda: pytest.fail("audit called"))
    with ledger._locked():
        doc = ledger._load()
        del doc["in_flight"][RUN]
        doc["queue_waiters"] = {}
        ledger._save(doc)

    def broken_audit():
        raise OSError("audit unavailable")

    with pytest.raises(OSError):
        ledger.settle_orphaned_delivery(key, expected, TASK, 3,
                                        machine_status=_machine_status(), before=broken_audit)
    assert ledger.delivery_receipts()[key] == expected


def test_settlement_skips_absent_deliveries_without_audit(tmp_path, monkeypatch):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    document = ledger.snapshot()
    assert "deliveries" not in document
    with ledger._locked():
        ledger._save({**document, "queue_waiters": {}})
    monkeypatch.setattr(ledger, "_load", lambda: document)

    assert not ledger.settle_orphaned_delivery(
        key, {"status": "launching"}, TASK, 3,
        before=lambda: pytest.fail("audit called"))


@pytest.mark.parametrize("deliveries", [None, []])
def test_settlement_refuses_malformed_deliveries_without_audit(tmp_path, monkeypatch,
                                                               deliveries):  # fmt: skip
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    key = "owner/repo#task:" + TASK
    entry = {"status": "launching", "run_id": "", "task_id": TASK,
             "recorded_at": 1, "branch": "branch", "token": "t"}
    assert ledger.reserve_delivery(key, entry)
    _present_empty_waiters(ledger)
    document = ledger.snapshot()
    document["deliveries"] = deliveries
    monkeypatch.setattr(ledger, "_load", lambda: document)

    with pytest.raises(fly_runner.FlyLedgerError, match="delivery receipts are unreadable"):
        ledger.settle_orphaned_delivery(
            key, entry, TASK, 3, before=lambda: pytest.fail("audit called"))
    assert ledger.delivery_receipts()[key] == entry


async def _empty_machines():
    return _machine_status()


def _machine_status(run_id=None, *, job_config=False):
    machine = apis.fly_machine_status
    rows = [machine._placed(machine._with_queue(
        fly_runner.status_row(provider, "started" if job_config and provider == "codex"
                              else "absent", False if job_config and provider == "codex"
                              else None, job_config if provider == "codex" and job_config
                              else None),
        run_id if provider == "codex" else None), None, None, 0, 1)
        for provider in machine.PROVIDERS]
    return machine._envelope(rows, [])


def _task_writes(monkeypatch, state):
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda _: dict(state))
    monkeypatch.setattr(apis, "fetch_task_snapshot_and_version",
                        lambda _: (dict(state), str(state["version"])))

    def write(_, field, value, *, expected_version, **_kw):
        assert expected_version == str(state["version"])
        state[field] = value
        state["version"] += 1
        return SimpleNamespace(ok=True, version=str(state["version"]))

    monkeypatch.setattr(apis, "set_task_field_if_version", write)


def test_missing_owner_record_blocks_without_note(monkeypatch):
    notes = _setup(monkeypatch)
    monkeypatch.setattr(report.fly_runner.FlyLedger, "snapshot", lambda _: {
        "owners": {},
        "queue_waiters": {RUN: {"provider": "codex", "task_id": TASK,
                                "owner": "missing", "review": False}},
    })
    notices = Notices()

    asyncio.run(report.report_dead_waiters(notices))

    assert notes["writes"] == 0
    assert notices.keys == {"fly-queue-report:unknown:ledger"}
    assert notices.messages == [
        "Fly queued build report blocked: ledger or machine state is unknown; "
        "no task note was written."
    ]


def test_unknown_queue_read_after_startup_reports_on_later_pass(monkeypatch):
    notes = _setup(monkeypatch)
    monkeypatch.setattr(report.fly_runner.FlyLedger, "snapshot", lambda _: {
        "owners": {},
        "queue_waiters": {RUN: {"provider": "codex", "task_id": TASK,
                                "owner": "missing", "review": False}},
    })
    notices = Notices()

    asyncio.run(report.report_dead_waiters(notices, suppress_unknown_causes={"ledger"}))
    assert notices.messages == []
    asyncio.run(report.report_dead_waiters(notices))
    assert notes["writes"] == 0
    assert notices.keys == {"fly-queue-report:unknown:ledger"}


def test_successful_startup_does_not_suppress_first_reporter_read_failure(
        monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    _task_writes(monkeypatch, state)
    notices = Notices()
    reported = set()
    asyncio.run(apis.settle_orphaned_fly_startup(notices, reported))
    assert reported == set()
    initial_count = len(notices.messages)
    _setup(monkeypatch)
    monkeypatch.setattr(report.fly_runner.FlyLedger, "snapshot",
                        lambda _: (_ for _ in ()).throw(OSError("read failed")))
    asyncio.run(report.report_dead_waiters(notices, suppress_unknown_causes=reported))
    assert len(notices.messages) == initial_count + 1
    assert notices.send_kwargs[-1]["dedupe_key"] == "fly-queue-report:unknown:ledger"


@pytest.mark.parametrize("reporter_cause,expected_extra", [
    ("machine", 0), ("ledger", 1),
])
def test_first_reporter_suppresses_only_startup_reported_cause(
        monkeypatch, tmp_path, reporter_cause, expected_extra):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True, dead=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)

    async def unreadable_machine(_):
        raise OSError("machine read failed")

    monkeypatch.setattr(apis.fly_machine_status, "collect", unreadable_machine)
    _task_writes(monkeypatch, state)
    notices = Notices()
    reported = set()
    asyncio.run(apis.settle_orphaned_fly_startup(notices, reported))
    assert reported == {"machine"}
    assert len(notices.messages) == 1
    _setup(monkeypatch, complete=False)
    if reporter_cause == "ledger":
        monkeypatch.setattr(report.fly_runner.FlyLedger, "snapshot",
                            lambda _: (_ for _ in ()).throw(OSError("read failed")))
    asyncio.run(report.report_dead_waiters(notices, suppress_unknown_causes=reported))
    assert len(notices.messages) == 1 + expected_extra


def _assert_malformed_queue_identity_blocks(monkeypatch, run_id, task_id):
    notes = _setup(monkeypatch)
    monkeypatch.setattr(report.fly_runner.FlyLedger, "snapshot", lambda _: {
        "owners": {"owner": {"id": "owner"}},
        "queue_waiters": {run_id: {"provider": "codex", "task_id": task_id,
                                   "owner": "owner", "review": False}},
    })
    notices = Notices()

    asyncio.run(report.report_dead_waiters(notices))

    assert notes["writes"] == 0
    assert notices.keys == {"fly-queue-report:unknown:ledger"}
    assert notices.messages == [
        "Fly queued build report blocked: ledger or machine state is unknown; "
        "no task note was written."
    ]


def test_malformed_run_id_blocks_without_note(monkeypatch):
    _assert_malformed_queue_identity_blocks(monkeypatch, "malformed-run", TASK)


def test_malformed_task_id_blocks_without_note(monkeypatch):
    _assert_malformed_queue_identity_blocks(monkeypatch, RUN, "bad id")


def _assert_note_failure(notices):
    assert notices.keys == {f"fly-queue-report:note:{RUN}"}
    assert notices.messages == [
        f"Fly queued build report blocked for task {TASK}: "
        "task note could not be confirmed."
    ]


def test_task_snapshot_failure_emits_note_alert(monkeypatch):
    notes = _setup(monkeypatch)

    def unreadable(_):
        raise RuntimeError("task read failed")

    monkeypatch.setattr(report, "fetch_task_snapshot_and_version", unreadable)
    notices = Notices()

    asyncio.run(report.report_dead_waiters(notices))

    assert notes["writes"] == 0
    _assert_note_failure(notices)


def test_failed_versioned_note_write_emits_note_alert(monkeypatch):
    notes = _setup(monkeypatch)
    attempts = []

    def rejected(task_id, field, value, *, expected_version, **_):
        attempts.append((task_id, field, expected_version))
        return SimpleNamespace(ok=False)

    monkeypatch.setattr(report, "set_task_field_if_version", rejected)
    notices = Notices()

    asyncio.run(report.report_dead_waiters(notices))

    assert attempts == [(TASK, "notes", "v1")]
    assert notes["writes"] == 0
    _assert_note_failure(notices)


@pytest.mark.parametrize("alert_path", ["dead_waiter", "unknown_state", "note_write_failure"])
def test_report_alerts_are_retryable(monkeypatch, alert_path):
    _setup(monkeypatch, complete=alert_path != "unknown_state")
    if alert_path == "note_write_failure":
        monkeypatch.setattr(report, "set_task_field_if_version",
                            lambda *args, **kwargs: SimpleNamespace(ok=False))
    notices = Notices()

    asyncio.run(report.report_dead_waiters(notices))

    assert len(notices.send_kwargs) == 1
    assert notices.send_kwargs[0]["dedupe_key"] == {
        "dead_waiter": f"fly-queue-report:{RUN}",
        "unknown_state": "fly-queue-report:unknown:machine",
        "note_write_failure": f"fly-queue-report:note:{RUN}",
    }[alert_path]
    assert notices.send_kwargs[0]["retryable"] is True


@pytest.mark.parametrize("malformed_notes", [0, False, [], {}])
def test_malformed_existing_notes_block_without_write(monkeypatch, malformed_notes):
    notes = _setup(monkeypatch)
    notes["value"] = malformed_notes
    notices = Notices()

    asyncio.run(report.report_dead_waiters(notices))

    assert notes["value"] == malformed_notes
    assert notes["writes"] == 0
    _assert_note_failure(notices)


def test_mismatched_note_read_back_emits_note_alert(monkeypatch):
    notes = _setup(monkeypatch)
    reads = 0

    def stale_read(_):
        nonlocal reads
        reads += 1
        return {"notes": ""}, "v1"

    monkeypatch.setattr(report, "fetch_task_snapshot_and_version", stale_read)
    notices = Notices()

    asyncio.run(report.report_dead_waiters(notices))

    assert reads == 2
    assert notes["writes"] == 1
    _assert_note_failure(notices)


def test_matching_note_still_emits_dedupe_journal_alert(monkeypatch):
    notes = _setup(monkeypatch)
    notes["value"] = "2026-01-01T00:00:00+00:00: " + report.PREFIX + \
        f"waiter {RUN}: owner process is dead"
    notices = Notices()

    asyncio.run(report.report_dead_waiters(notices))

    assert notes["writes"] == 0
    assert notices.keys == {f"fly-queue-report:{RUN}"}
    assert notices.messages == [
        f"Fly queued build found after dispatcher restart: task {TASK}; "
        f"waiter {RUN}: owner process is dead; not re-queued."
    ]


def test_reporter_has_no_delivery_or_dispatch_calls():
    source = Path(report.__file__).read_text()
    assert "run_fly_delivery(" not in source
    assert "dispatch_task(" not in source


def test_report_scheduled_in_cloud_only_mode():
    source = (Path(__file__).parent / "apis.py").read_text()
    sweep = source.split("    async def fly_queue_report_sweep() -> None:", 1)[1]
    sweep = sweep.split("    # 7.", 1)[0]
    assert "cloud_only.skip_catch_up" not in sweep
    assert "await fly_queue_report.report_dead_waiters(notifier)" in sweep
    assert "await asyncio.sleep(_RECOVERY_INTERVAL_S)" in sweep
    assert "        fly_queue_report_sweep()," in source


def test_ledger_keeps_stale_waiter_and_its_owner(tmp_path, monkeypatch):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json",
                                  owner=fly_runner.this_process_owner("former"))
    ledger.queue_enter(RUN, "codex", TASK, "former", 1)
    ledger.owner = fly_runner.this_process_owner("current")
    ledger.queue_enter("fly-1111111111111111", "codex", TASK, "current", 1300)
    doc = ledger.snapshot()
    assert RUN in doc["queue_waiters"] and "former" in doc["owners"]
