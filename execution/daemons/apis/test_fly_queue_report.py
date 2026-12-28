"""A dead Fly queue waiter is reported, never relaunched."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import apis
import build_delivery
import fly_queue_report as report
import fly_runner


RUN = "fly-0123456789abcdef"
TASK = "ent_task"


def _record_owner(ledger, *, stale=False):
    owner = fly_runner.this_process_owner("old")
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


def test_startup_settles_dead_waiter_task_and_empty_launching_receipt(monkeypatch, tmp_path):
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
    assert counts == {"tasks": 1, "receipts": 1}
    assert state["status"] == "failed" and RUN in state["notes"]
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
    assert counts == {"tasks": 0, "receipts": 0}
    assert ledger.delivery_receipts()[key]["status"] == "launching"
    text = audit.read_text()
    assert '"stage": "settling"' in text and '"stage": "settled"' not in text
    assert any("receipt" in m and "uncertain (OSError)" in m for m in caplog.messages)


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
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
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
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 1, "receipts": 0}
    assert ledger.delivery_receipts()[key]["status"] == "launching"


def test_startup_leaves_executing_task_with_live_owner(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: False)
    _task_writes(monkeypatch, state)
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
    assert state["status"] == "executing" and state["notes"] == ""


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
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
    assert state["status"] == "executing"
    assert RUN in ledger.snapshot()["queue_waiters"]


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
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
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
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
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

    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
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

    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 1}
    assert state["status"] == "executing"
    assert ledger.delivery_receipts()[key]["status"] == "not_delivered"


def test_startup_leaves_executing_task_with_live_machine(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)

    async def active_machines(_):
        return {"complete": True, "machines": [{"run_id": RUN, "job_run_id": None}]}

    monkeypatch.setattr(apis.fly_machine_status, "collect", active_machines)
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, state)
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
    assert state["status"] == "executing" and state["notes"] == ""


SECOND_RUN = "fly-" + "c" * 16


def _startup_task_world(monkeypatch, tmp_path, machines, *, extra_waiter=False, dead_sibling=False):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    if dead_sibling:
        ledger.queue_enter(SECOND_RUN, "codex", TASK, "old2", 1)
        with ledger._locked():
            doc = ledger._load()
            doc["owners"]["old2"] = {**doc["owners"]["old"], "id": "old2"}
            ledger._save(doc)
    if extra_waiter:
        ledger.queue_enter("fly-" + "b" * 16, "codex", TASK, "live", 1)
        with ledger._locked():
            doc = ledger._load()
            doc["owners"]["live"] = {**doc["owners"]["old"], "id": "live"}
            ledger._save(doc)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead",
                        lambda owner: bool(owner) and owner.get("id") != "live")

    async def collect(_):
        return machines

    monkeypatch.setattr(apis.fly_machine_status, "collect", collect)
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, state)
    return state


def test_startup_leaves_task_when_a_configured_machine_names_no_run(monkeypatch, tmp_path):
    state = _startup_task_world(monkeypatch, tmp_path, _machine_status(job_config=True))
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
    assert state["status"] == "executing" and state["notes"] == ""


@pytest.mark.parametrize("row", [
    {"provider": "codex", "machine_state": "unknown", "run_marker_present": None,
     "job_config_present": None, "run_id": None, "job_run_id": None},
    {"provider": "codex", "machine_state": "started", "run_marker_present": True,
     "job_config_present": False, "run_id": None, "job_run_id": None},
    {"provider": "codex", "machine_state": "started", "run_marker_present": None,
     "job_config_present": None, "run_id": None, "job_run_id": None},
], ids=["unknown-state", "run-marker-without-id", "started-without-proof"])
def test_startup_leaves_task_when_machine_state_is_unproven(monkeypatch, tmp_path, row):
    state = _startup_task_world(monkeypatch, tmp_path, {"complete": True, "machines": [row]})
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
    assert state["status"] == "executing" and state["notes"] == ""


def test_startup_leaves_task_when_another_waiter_has_a_live_owner(monkeypatch, tmp_path):
    state = _startup_task_world(monkeypatch, tmp_path, _machine_status(), extra_waiter=True)
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
    assert state["status"] == "executing" and state["notes"] == ""


def test_startup_still_fails_the_task_when_machines_are_idle_and_no_other_waiter(
    monkeypatch, tmp_path
):
    state = _startup_task_world(monkeypatch, tmp_path, _machine_status())
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 1, "receipts": 0}
    assert state["status"] == "failed" and RUN in state["notes"]


def _sibling_machines(run_id):
    return {"complete": True, "machines": [{
        "provider": "codex", "machine_state": "started", "run_marker_present": True,
        "job_config_present": True, "run_id": run_id, "job_run_id": None}]}


@pytest.mark.parametrize("live_run", [RUN, SECOND_RUN], ids=["first-waiter-live", "second-waiter-live"])
def test_startup_leaves_task_and_every_waiter_when_any_dead_waiters_run_is_live(
    monkeypatch, tmp_path, live_run
):
    state = _startup_task_world(monkeypatch, tmp_path, _sibling_machines(live_run), dead_sibling=True)
    ledger = apis.build_delivery._delivery_ledger()
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
    assert state["status"] == "executing" and state["notes"] == ""
    assert set(ledger.snapshot()["queue_waiters"]) == {RUN, SECOND_RUN}


def test_startup_settles_all_dead_waiters_of_one_task_together(monkeypatch, tmp_path):
    state = _startup_task_world(monkeypatch, tmp_path, _machine_status(), dead_sibling=True)
    ledger = apis.build_delivery._delivery_ledger()
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 1, "receipts": 0}
    assert state["status"] == "failed"
    assert ledger.snapshot()["queue_waiters"] == {}


def test_startup_leaves_task_when_a_live_waiter_appears_while_the_task_is_read(
    monkeypatch, tmp_path
):
    state = _startup_task_world(monkeypatch, tmp_path, _machine_status())
    ledger = apis.build_delivery._delivery_ledger()
    real_fetch = apis.fetch_task_snapshot

    def fetch_then_add_live_waiter(task_id):
        snap = real_fetch(task_id)
        ledger.queue_enter("fly-" + "d" * 16, "codex", TASK, "live", 1)
        with ledger._locked():
            doc = ledger._load()
            doc["owners"]["live"] = {**doc["owners"]["old"], "id": "live"}
            ledger._save(doc)
        return snap

    monkeypatch.setattr(apis, "fetch_task_snapshot", fetch_then_add_live_waiter)
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
    assert state["status"] == "executing" and state["notes"] == ""


def test_startup_clears_waiter_after_prior_task_status_write(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    state = {"status": "failed", "notes": f"Fly run {RUN} orphaned after dispatcher restart",
             "version": 2}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, state)
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
    snapshot = ledger.snapshot()
    assert "queue_waiters" not in snapshot or RUN not in snapshot["queue_waiters"]


def test_startup_leaves_task_with_live_ledger_entry(monkeypatch, tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.queue_enter(RUN, "codex", TASK, "old", 1)
    _record_owner(ledger, stale=True)
    with ledger._locked():
        doc = ledger._load()
        doc["in_flight"][RUN] = {
            "run_id": RUN, "owner": "old", "started_at": 1, "deadline": 2,
            "max_cost_usd": 1, "login": False, "task_id": TASK}
        ledger._save(doc)
    state = {"status": "executing", "notes": "", "version": 1}
    monkeypatch.setattr(apis.build_delivery, "_delivery_ledger", lambda: ledger)
    monkeypatch.setattr(apis.fly_runner, "owner_provably_dead", lambda _: True)
    monkeypatch.setattr(apis.fly_machine_status, "collect", lambda _: _empty_machines())
    monkeypatch.setattr(apis.fly_machine_status, "_check_envelope", lambda _: None)
    _task_writes(monkeypatch, state)
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 0}
    assert state["status"] == "executing"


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
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 1}
    source = Path(apis.__file__).read_text()
    assert "await settle_orphaned_fly_startup()" in source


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
    assert asyncio.run(apis.settle_orphaned_fly_startup()) == {"tasks": 0, "receipts": 1}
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
    assert notices.keys == {"fly-queue-report:unknown"}
    assert notices.messages == [
        "Fly queued build report blocked: ledger or machine state is unknown; "
        "no task note was written."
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
    assert notices.keys == {"fly-queue-report:unknown"}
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
        "unknown_state": "fly-queue-report:unknown",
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
