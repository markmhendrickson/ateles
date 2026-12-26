"""A dead Fly queue waiter is reported, never relaunched."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import fly_queue_report as report
import fly_runner


RUN = "fly-0123456789abcdef"
TASK = "ent_task"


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
