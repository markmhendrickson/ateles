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
    owner = {**fly_runner.this_process_owner("owner"), "heartbeat": 1}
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


def test_startup_settles_an_empty_launching_receipt_and_leaves_the_task_and_waiter(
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
    counts = asyncio.run(apis.settle_orphaned_fly_startup())
    assert counts == {"receipts": 1}
    # the task is not written and the dead owner's waiter is not removed here
    assert state["status"] == "executing" and state["notes"] == ""
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert ledger.delivery_receipts()[key]["status"] == "not_delivered"
    assert "settle_delivery_receipt" in (tmp_path / "ledger.json.audit.jsonl").read_text()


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
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"receipts": 0}
    assert state["status"] == "executing"
    assert ledger.delivery_receipts()[key]["status"] == "launching"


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
    reported = set()
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices, reported)) == {"receipts": 0}
    assert state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert len(notices.messages) == 1
    assert "machine read unknown" in notices.messages[0]
    assert TASK in notices.messages[0]
    assert "cleanup unknown" not in notices.messages[0]
    assert reported == {TASK}


def test_unknown_machine_report_is_not_suppressed_by_rejected_startup_alert(
        monkeypatch, tmp_path):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    monkeypatch.setattr(apis.fly_machine_status, "collect",
                        lambda _: _incomplete_machines())
    notices = Notices()
    notices.send = lambda *a, **k: False
    reported = set()
    asyncio.run(apis.settle_orphaned_fly_startup(notices, reported))
    assert reported == set()
    assert state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]
    reporter = Notices()
    monkeypatch.setattr(report.fly_runner.FlyConfig, "from_env",
                        lambda: SimpleNamespace(ledger_path=ledger.path))
    asyncio.run(report.report_dead_waiters(reporter, suppress_unknown_causes=reported))
    assert len(reporter.messages) == 1 and "unknown" in reporter.messages[0]


def test_specific_startup_machine_alert_suppresses_duplicate_reporter_unknown(
        monkeypatch, tmp_path):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    monkeypatch.setattr(apis.fly_machine_status, "collect",
                        lambda _: _incomplete_machines())
    monkeypatch.setattr(report.fly_runner.FlyConfig, "from_env",
                        lambda: SimpleNamespace(ledger_path=ledger.path))
    notices = Notices()
    reported = set()
    asyncio.run(apis.settle_orphaned_fly_startup(notices, reported))
    assert state["status"] == "executing"
    assert f"machine read unknown for queued tasks: {TASK}" in notices.messages[0]
    assert reported == {TASK}
    reporter = Notices()
    asyncio.run(report.report_dead_waiters(reporter, suppress_unknown_causes=reported))
    assert reporter.messages == []


def test_machine_alert_for_one_waiter_does_not_suppress_another(
        monkeypatch, tmp_path):
    ledger, _ = _dead_build(monkeypatch, tmp_path)
    monkeypatch.setattr(apis.fly_machine_status, "collect",
                        lambda _: _incomplete_machines())
    reported = set()
    asyncio.run(apis.settle_orphaned_fly_startup(Notices(), reported))
    assert reported == {TASK}
    other = "ent_other"
    ledger.queue_enter("fly-aaaaaaaaaaaaaaaa", "codex", other, "old", 2)
    monkeypatch.setattr(report.fly_runner.FlyConfig, "from_env",
                        lambda: SimpleNamespace(ledger_path=ledger.path))
    notices = Notices()
    asyncio.run(report.report_dead_waiters(notices, suppress_unknown_causes=reported))
    assert len(notices.messages) == 1 and other in notices.messages[0]
    assert TASK not in notices.messages[0]


async def _incomplete_machines():
    return {**_machine_status(), "complete": False}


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

    notices = Notices()
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 0}
    assert state["status"] == "executing"
    assert json.loads(path.read_text(encoding="utf-8")) == document
    if waiter_state != "missing":
        assert len(notices.messages) == 1
        assert "ledger unreadable" in notices.messages[0]
        assert TASK in notices.messages[0]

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
    assert state["status"] == "executing"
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
    source = Path(apis.__file__).read_text()
    assert "await settle_orphaned_fly_startup(notifier, reported_fly_unknown)" in source


def _dead_build(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True, dead=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    _task_writes(monkeypatch, state)
    return ledger, state


def _claimed_waiter(monkeypatch, tmp_path):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    reason = "startup recovery"
    ledger.with_task_recovery_claim(TASK, reason,
                                    lambda _snap, claim, confirm: (claim(), confirm()))
    return ledger, state


def test_claimed_task_refused_at_each_new_work_entry_point(monkeypatch, tmp_path):
    ledger, _ = _dead_build(monkeypatch, tmp_path)
    key = "owner/repo#42"
    receipt = {"status": "not_delivered", "task_id": TASK, "token": "t"}
    assert ledger.reserve_delivery(key, receipt)
    ledger.with_task_recovery_claim(TASK, "startup recovery",
                                    lambda _snap, claim, confirm: (claim(), confirm()))
    before = ledger.snapshot()
    config = fly_runner.FlyConfig(app="x", api_token="", image="", region="")
    attempts = [
        lambda: ledger.queue_enter("later", "codex", TASK, "new", 2),
        lambda: ledger.reserve(config, run_id="later", owner="new",
                               max_run_seconds=60, task_id=TASK),
        lambda: ledger.reserve_delivery("new-build", {
            "status": "launching", "task_id": TASK}),
        lambda: ledger.supersede_delivery(key, receipt, "next-build", {
            "status": "launching", "task_id": TASK},
            before=lambda: pytest.fail("supersede audit ran")),
    ]
    for attempt in attempts:
        with pytest.raises(fly_runner.FlyLedgerError, match="recovery claim: startup recovery"):
            attempt()
        assert ledger.snapshot() == before
    assert ledger.delivery_receipts()[key] == receipt


def test_different_recovery_claim_refuses_decision_and_preserves_ledger(monkeypatch, tmp_path):
    ledger, _ = _claimed_waiter(monkeypatch, tmp_path)
    before = ledger.snapshot()
    with pytest.raises(fly_runner.FlyLedgerError, match="different recovery claim"):
        ledger.with_task_recovery_claim(TASK, "other reason",
                                        lambda *_: pytest.fail("decision ran"))
    assert ledger.snapshot() == before


def test_claim_save_failure_prevents_task_write_and_alerts(monkeypatch, tmp_path):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    real_save = ledger._save
    task_writes = []
    cleanup_calls = []

    def fail_claim(data):
        if TASK in data.get("recovery_claims", {}):
            raise OSError("claim write failed")
        return real_save(data)

    monkeypatch.setattr(ledger, "_save", fail_claim)
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: task_writes.append((a, k)))
    monkeypatch.setattr(ledger, "remove_dead_waiters", lambda **kw: cleanup_calls.append(kw))
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert task_writes == [] and cleanup_calls == [] and state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert TASK not in ledger.snapshot().get("recovery_claims", {})
    assert len(notices.messages) == 1
    assert "recovery claim persistence unknown" in notices.messages[0]
    assert "task updates unconfirmed" not in notices.messages[0]
    assert TASK in notices.messages[0]


def test_unreadable_startup_ledger_skips_task_write_and_reports_unknown(
        monkeypatch, tmp_path):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    ledger.path.write_text("{", encoding="utf-8")
    task_writes = []
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: task_writes.append((a, k)))
    notices = Notices()
    reported = set()
    asyncio.run(apis.settle_orphaned_fly_startup(notices, reported))
    assert task_writes == [] and state["status"] == "executing"
    assert ledger.path.read_text(encoding="utf-8") == "{"
    assert reported == set()  # no task id could be named or suppressed
    assert len(notices.messages) == 1
    assert "ledger unreadable" in notices.messages[0]
    assert "queued task ids unavailable" in notices.messages[0]


@pytest.mark.parametrize("record,change", [
    (record, change) for record in ("claim", "waiter", "owner", "in_flight")
    for change in ("missing", "wrong_type", "unparseable_time")
])
def test_malformed_ledger_record_is_unknown_on_startup_and_reporter(
        monkeypatch, tmp_path, record, change):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    raw = json.loads(ledger.path.read_text(encoding="utf-8"))
    if record == "claim":
        raw["recovery_claims"] = {TASK: {"reason": "held", "claimed_at": 1}}
        row, field = raw["recovery_claims"][TASK], "claimed_at"
    elif record == "waiter":
        row, field = raw["queue_waiters"][RUN], "updated_at"
    elif record == "owner":
        row, field = raw["owners"]["old"], "heartbeat"
    else:
        raw["in_flight"] = {RUN: {"task_id": TASK, "run_id": RUN, "owner": "old",
                                  "started_at": 1, "deadline": 2,
                                  "max_cost_usd": 1.0, "login": False}}
        row, field = raw["in_flight"][RUN], "run_id"
    if change == "unparseable_time":
        timestamp_field = {"claim": "claimed_at", "waiter": "updated_at",
                           "owner": "heartbeat", "in_flight": "started_at"}[record]
        row[timestamp_field] = 1e12  # finite but outside datetime's calendar range
    elif change == "missing":
        row.pop(field)
    else:
        row[field] = []
    ledger.path.write_text(json.dumps(raw), encoding="utf-8")
    writes = []
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: writes.append((a, k)))
    startup = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(startup))
    assert writes == [] and state["status"] == "executing"
    assert RUN in json.loads(ledger.path.read_text())["queue_waiters"]
    assert len(startup.messages) == 1 and TASK in startup.messages[0]
    monkeypatch.setattr(report.fly_runner.FlyConfig, "from_env",
                        lambda: SimpleNamespace(ledger_path=ledger.path))
    reporter = Notices()
    asyncio.run(report.report_dead_waiters(reporter))
    assert len(reporter.messages) == 1 and TASK in reporter.messages[0]
    assert writes == []


@pytest.mark.parametrize("change", ["waiter_row", "owner_live"])
def test_evidence_change_before_claim_skips_task_write_and_alerts(monkeypatch, tmp_path, change):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    original = ledger.with_task_recovery_claim
    task_writes = []

    def change_before_claim(task_id, reason, decision):
        if change == "owner_live":
            _record_owner(ledger)
        else:
            with ledger._locked():
                document = ledger._load()
                document["queue_waiters"][RUN]["updated_at"] = 2
                ledger._save(document)
        return original(task_id, reason, decision)

    monkeypatch.setattr(ledger, "with_task_recovery_claim", change_before_claim)
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: task_writes.append((a, k)))
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert task_writes == [] and state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]
    if change == "owner_live":
        assert not fly_runner.owner_provably_dead(ledger.snapshot()["owners"]["old"])
    if change == "owner_live":
        assert notices.messages == []
    else:
        assert len(notices.messages) == 1
        assert "waiter evidence unconfirmed before task update" in notices.messages[0]
        assert TASK in notices.messages[0]


@pytest.mark.parametrize("change", ["waiter_row", "owner_live"])
def test_cleanup_rechecks_changed_evidence_under_lock(monkeypatch, tmp_path, change):
    ledger, _ = _claimed_waiter(monkeypatch, tmp_path)
    before = ledger.snapshot()
    row = before["queue_waiters"][RUN]
    claim = before["recovery_claims"][TASK]
    if change == "owner_live":
        _record_owner(ledger)
    else:
        with ledger._locked():
            document = ledger._load()
            document["queue_waiters"][RUN]["updated_at"] = 2
            ledger._save(document)
    changed = ledger.snapshot()
    with pytest.raises(fly_runner.FlyLedgerError, match="evidence changed"):
        ledger.remove_dead_waiters(expected={RUN: row}, claims={TASK: claim})
    assert ledger.snapshot() == changed
    assert RUN in ledger.snapshot()["queue_waiters"]
    if change == "owner_live":
        assert not fly_runner.owner_provably_dead(changed["owners"]["old"])


def test_dead_waiter_block_claim_and_real_attempt_entries(monkeypatch, tmp_path):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    notices = Notices()
    # This is the snapshot a competing dispatcher read before startup blocks.
    prior, _ = apis.fetch_task_snapshot_and_version(TASK)
    assert asyncio.run(apis.settle_orphaned_fly_startup(notices)) == {"receipts": 0}
    assert prior["status"] == "executing" and state["status"] == "blocked"
    assert state["blocked_reason"] == (
        "Former dispatcher owned a queued Fly build. Delivery evidence is incomplete; "
        "inspect the branch and ledger before refiling the task.")
    assert f"Fly queued build {TASK} interrupted by dispatcher restart. " \
        f"{state['blocked_reason']}" in state["notes"]
    assert apis._dated_recovery_note(state["notes"].splitlines()[-1])
    assert RUN not in ledger.snapshot()["queue_waiters"]
    assert TASK in ledger.snapshot()["recovery_claims"]
    assert len(notices.messages) == 1 and "tasks confirmed blocked (1)" in notices.messages[0]
    with pytest.raises(fly_runner.FlyLedgerError, match="recovery claim"):
        ledger.queue_enter("later", "codex", TASK, "new", 2)
    config = fly_runner.FlyConfig(app="x", api_token="", image="", region="")
    with pytest.raises(fly_runner.FlyLedgerError, match="recovery claim"):
        ledger.reserve(config, run_id="later", owner="new", max_run_seconds=60,
                       task_id=TASK)
    with pytest.raises(fly_runner.FlyLedgerError, match="recovery claim"):
        ledger.reserve_delivery("new-build", {"status": "launching", "task_id": TASK})


def test_dead_waiter_unconfirmed_task_write_keeps_waiter(monkeypatch, tmp_path):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    cleanup_calls = []
    monkeypatch.setattr(ledger, "remove_dead_waiters", lambda **kw: cleanup_calls.append(kw))
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: SimpleNamespace(ok=False, version=None, conflict=False))
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert TASK in ledger.snapshot()["recovery_claims"]
    assert cleanup_calls == []
    assert len(notices.messages) == 1 and "task updates unconfirmed (1)" in notices.messages[0]
    assert TASK in notices.messages[0]
    assert "cleanup unknown" not in notices.messages[0]


def test_dead_waiter_unconfirmed_readback_does_not_remove_waiter(monkeypatch, tmp_path):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    cleanup_calls = []
    monkeypatch.setattr(ledger, "remove_dead_waiters", lambda **kw: cleanup_calls.append(kw))
    monkeypatch.setattr(apis, "set_task_field_if_version",
                        lambda *a, **k: SimpleNamespace(ok=True, version="2", conflict=False))
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert cleanup_calls == []
    assert "task updates unconfirmed (1)" in notices.messages[0]
    assert TASK in notices.messages[0]
    assert "cleanup unknown" not in notices.messages[0]


@pytest.mark.parametrize("partial", ["blocked_no_note", "note_no_status", "wrong_reason"])
def test_partial_block_readback_keeps_waiter_and_claim_unconfirmed(
        monkeypatch, tmp_path, partial):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    cleanup_calls = []
    monkeypatch.setattr(ledger, "remove_dead_waiters", lambda **kw: cleanup_calls.append(kw))

    def partial_write(task_id, expected_status, writes, key_suffix, *, evidence):
        reason = writes[1][1]
        note = writes[0][1]
        if partial != "note_no_status":
            state["status"] = "blocked"
        if partial != "blocked_no_note":
            state["notes"] = note
        state["blocked_reason"] = "different reason" if partial == "wrong_reason" else reason
        return True

    monkeypatch.setattr(apis, "_conditional_recovery_write", partial_write)
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert "confirmed_at" not in ledger.snapshot()["recovery_claims"][TASK]
    assert cleanup_calls == []
    assert "task updates unconfirmed (1)" in notices.messages[0]
    assert TASK in notices.messages[0]


def test_dead_waiter_cleanup_crash_retries_without_second_task_write(monkeypatch, tmp_path):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    original = ledger.remove_dead_waiters
    monkeypatch.setattr(ledger, "remove_dead_waiters",
                        lambda **_: (_ for _ in ()).throw(OSError("cleanup interrupted")))
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert state["status"] == "blocked" and RUN in ledger.snapshot()["queue_waiters"]
    assert "waiter cleanup unknown for queued tasks: " + TASK in notices.messages[0]
    assert "task updates unconfirmed" not in notices.messages[0]
    version = state["version"]
    monkeypatch.setattr(ledger, "remove_dead_waiters", original)
    asyncio.run(apis.settle_orphaned_fly_startup(Notices()))
    assert state["version"] == version
    assert RUN not in ledger.snapshot()["queue_waiters"]


@pytest.mark.parametrize("change", ["waiter_row", "owner_live"])
def test_changed_cleanup_evidence_keeps_waiter_and_alerts(monkeypatch, tmp_path, change):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    original = ledger.remove_dead_waiters
    cleanup_calls = []

    def changed_evidence(*, expected, claims):
        cleanup_calls.append((expected, claims))
        if change == "owner_live":
            _record_owner(ledger)
        else:
            with ledger._locked():
                document = ledger._load()
                document["queue_waiters"][RUN]["updated_at"] = 2
                ledger._save(document)
        return original(expected=expected, claims=claims)

    monkeypatch.setattr(ledger, "remove_dead_waiters", changed_evidence)
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert state["status"] == "blocked"
    assert len(cleanup_calls) == 1
    assert RUN in ledger.snapshot()["queue_waiters"]
    if change == "owner_live":
        assert not fly_runner.owner_provably_dead(ledger.snapshot()["owners"]["old"])
    assert len(notices.messages) == 1
    assert f"waiter cleanup unknown for queued tasks: {TASK}" in notices.messages[0]


def test_confirmed_claim_save_failure_keeps_waiter_and_alerts(monkeypatch, tmp_path):
    ledger, state = _dead_build(monkeypatch, tmp_path)
    real_save = ledger._save
    cleanup_calls = []

    def fail_confirmation(data):
        claim = data.get("recovery_claims", {}).get(TASK, {})
        if "confirmed_at" in claim:
            raise OSError("confirmation write failed")
        return real_save(data)

    monkeypatch.setattr(ledger, "_save", fail_confirmation)
    monkeypatch.setattr(ledger, "remove_dead_waiters",
                        lambda **kw: cleanup_calls.append(kw))
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert state["status"] == "blocked"
    assert cleanup_calls == []
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert "recovery claim confirmation unknown" in notices.messages[0]
    assert "task updates unconfirmed" not in notices.messages[0]
    assert TASK in notices.messages[0]


def test_remove_dead_waiters_requires_expected_row_and_claim(monkeypatch, tmp_path):
    ledger, _ = _dead_build(monkeypatch, tmp_path)
    row = ledger.snapshot()["queue_waiters"][RUN]
    with pytest.raises(TypeError):
        ledger.remove_dead_waiters(claims={TASK: {"reason": "x"}})
    with pytest.raises(TypeError):
        ledger.remove_dead_waiters(expected={RUN: row})
    with pytest.raises(fly_runner.FlyLedgerError, match="required"):
        ledger.remove_dead_waiters(expected={}, claims={})
    with pytest.raises(fly_runner.FlyLedgerError, match="required"):
        ledger.remove_dead_waiters(expected={RUN: row}, claims={})
    with pytest.raises(fly_runner.FlyLedgerError, match="evidence changed"):
        ledger.remove_dead_waiters(expected={RUN: row}, claims={"other": {"reason": "x"}})
    assert RUN in ledger.snapshot()["queue_waiters"]


def test_legacy_ledger_loads_without_recovery_claims(tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    assert "recovery_claims" not in json.loads(ledger.path.read_text())
    assert "recovery_claims" not in ledger.snapshot()


def test_live_waiter_startup_sends_no_alert(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger)
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    notices = Notices()
    asyncio.run(apis.settle_orphaned_fly_startup(notices))
    assert RUN in ledger.snapshot()["queue_waiters"]
    assert notices.messages == []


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
    assert notices.keys == {f"fly-queue-report:unknown:{TASK}"}
    assert notices.messages == [
        "Fly queued build report blocked: ledger or machine state is unknown; "
        f"no task note was written. Affected queued tasks: {TASK}."
    ]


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
    assert notices.keys == ({f"fly-queue-report:unknown:{TASK}"} if task_id == TASK
                            else {"fly-queue-report:unknown"})
    assert notices.messages == [
        "Fly queued build report blocked: ledger or machine state is unknown; "
        "no task note was written." + (f" Affected queued tasks: {task_id}."
                                       if task_id == TASK else " Queued task ids unavailable.")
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
        "unknown_state": f"fly-queue-report:unknown:{TASK}",
        "note_write_failure": f"fly-queue-report:note:{RUN}",
    }[alert_path]
    assert notices.send_kwargs[0]["retryable"] is True


@pytest.mark.parametrize("alert_path", ["dead_waiter", "unknown_state", "note_write_failure"])
@pytest.mark.parametrize("failure", ["false", "none", "exception"])
def test_report_alert_rejection_is_logged(monkeypatch, caplog, alert_path, failure):
    _setup(monkeypatch, complete=alert_path != "unknown_state")
    if alert_path == "note_write_failure":
        monkeypatch.setattr(report, "set_task_field_if_version",
                            lambda *a, **k: SimpleNamespace(ok=False))
    notices = Notices()
    def reject(*args, **kwargs):
        if failure == "exception":
            raise RuntimeError("delivery failed")
        return None if failure == "none" else False
    notices.send = reject
    with caplog.at_level("ERROR"):
        asyncio.run(report.report_dead_waiters(notices))
    assert any("Fly queue report alert" in message for message in caplog.messages)


@pytest.mark.parametrize("path", ["unreadable", "aggregate"])
@pytest.mark.parametrize("failure", ["false", "none", "exception"])
def test_startup_alert_rejection_is_logged(monkeypatch, tmp_path, caplog, path, failure):
    ledger, _ = _dead_build(monkeypatch, tmp_path)
    if path == "unreadable":
        ledger.path.write_text("{", encoding="utf-8")
    else:
        monkeypatch.setattr(apis.fly_machine_status, "collect",
                            lambda _: _incomplete_machines())
    notices = Notices()
    def reject(*args, **kwargs):
        if failure == "exception":
            raise RuntimeError("delivery failed")
        return None if failure == "none" else False
    notices.send = reject
    with caplog.at_level("ERROR"):
        asyncio.run(apis.settle_orphaned_fly_startup(notices))
    label = "ledger-unreadable" if path == "unreadable" else "queued-task summary"
    assert any(f"Fly startup {label} alert" in message for message in caplog.messages)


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
    assert "await fly_queue_report.report_dead_waiters(" in sweep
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
