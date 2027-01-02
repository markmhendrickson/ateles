"""The daily report's delivery check: one alert for anything short of a delivered run, silence for that alone."""

import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from execution.scripts import daily_report_delivery_check as check
from execution.scripts import daily_report_state as state
from execution.scripts import daily_report_trigger as trigger

START = datetime(2026, 12, 28, 7, 0, tzinfo=ZoneInfo("Europe/Madrid"))
END, NOW = START + timedelta(minutes=2), START + timedelta(minutes=10)
SETTING = "ATELES_DAILY_REPORT_STATE_DIR"
OWN, SHARED = "daily-report:delivery:2026-12-28", "daily-report:trigger:2026-12-28"
RESERVED = {"started_at": START.isoformat(), "ended_at": None, "exit_code": None,
            "delivery_marker": "/m", "delivered": None}
GOOD = {**RESERVED, "ended_at": END.isoformat(), "exit_code": 0, "delivered": True}


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


def _save(folder, record):
    path = folder / "run-2026-12-28.json"
    path.write_bytes(record if isinstance(record, bytes) else json.dumps(record, sort_keys=True).encode())
    path.chmod(0o600)
    return path


def _check(folder, now=NOW):
    """The result, and the text and the key of every alert."""
    alerts = []

    def notify(text, **kwargs):
        assert (kwargs["priority"], kwargs["handler"], kwargs["retryable"]) == ("critical", "daily-report", True)
        alerts.append((text, kwargs["dedupe_key"]))
        return True

    return check.check({SETTING: str(folder)}, now, notify), alerts


def _refused(folder, text, key=OWN, now=NOW):
    good, alerts = _check(folder, now)
    assert good is False
    ((message, used),) = alerts
    assert text in message and used == key, alerts


def _run(folder, command):
    """A whole run of the trigger; its alerts are not under test here."""
    env = {SETTING: str(folder), "ATELES_DAILY_REPORT_COMMAND": "report"}
    return trigger.trigger(env, START, command, lambda *_a, **_k: True, end_clock=lambda: END)


def _delivers(_argv, *, env, **_kwargs):
    Path(env["ATELES_DAILY_REPORT_DELIVERY_MARKER"]).touch()
    return SimpleNamespace(returncode=0)


def test_a_delivered_run_of_the_trigger_is_silent(folder):
    assert _run(folder, _delivers) is True
    assert _check(folder) == (True, [])


@pytest.mark.parametrize("failure, text", [
    (0, "exit code 0; no delivery marker was found"), (3, "exit code 3"),
    (subprocess.TimeoutExpired("report", 480), "exit code 124"), (FileNotFoundError(), "exit code 127"),
])
def test_a_failed_run_is_reported_under_the_name_that_the_trigger_uses(folder, failure, text):
    def command(*_args, **_kwargs):
        if isinstance(failure, Exception):
            raise failure
        return SimpleNamespace(returncode=failure)

    assert _run(folder, command) is False
    _refused(folder, text, key=SHARED)


def test_a_failed_command_that_left_a_marker_is_no_success(folder):
    _run(folder, lambda *args, **kwargs: _delivers(*args, **kwargs) and SimpleNamespace(returncode=3))
    _refused(folder, "exit code 3; the delivery marker is there", key=SHARED)


def test_unknown_delivery_is_named_as_such(folder):
    _save(folder, {**GOOD, "delivered": None})
    _refused(folder, "delivery is unknown", key=SHARED)


def test_no_run_today_alerts(folder):
    _save(folder, GOOD).rename(folder / "run-2026-12-27.json")
    _refused(folder, "there is no run record")


def test_an_unfinished_run_alerts(folder):
    state.reserve(folder / "run-2026-12-28.json", START.isoformat(), "/m")
    _refused(folder, "started at 07:00 has not finished")


@pytest.mark.parametrize("change", [
    {"delivered": 1}, {"delivered": "true"}, {"exit_code": False}, {"exit_code": None}, {"exit_code": 0.0},
    {"ended_at": None}, {"ended_at": "2026-12-28T07:02:00"}, {"started_at": 7}, {"delivery_marker": "m"}, {"more": 1},
])
def test_a_wrong_value_is_damage(folder, change):
    _save(folder, {**GOOD, **change})
    _refused(folder, "the run record is damaged")


@pytest.mark.parametrize("content", [
    json.dumps(GOOD).encode() + b" ", json.dumps({k: v for k, v in GOOD.items() if k != "delivered"}).encode(),
    b"[]", b"null", b'"x"', json.dumps(GOOD, sort_keys=True).encode().replace(b'"exit_code": 0', b'"exit_code": 1, "exit_code": 0'),
])
def test_a_record_that_the_trigger_did_not_write_so_is_damage(folder, content):
    _save(folder, content)
    _refused(folder, "the run record is damaged")


@pytest.mark.parametrize("content", [
    b"", b"{", b"\xff\xfe", b"[" * 60000,
])
def test_a_record_that_is_no_json_alerts(folder, content):
    _save(folder, content)
    _refused(folder, "the run record cannot be read")


def test_the_whole_file_counts_up_to_its_last_byte(folder):
    """A good record of the largest size, with anything behind it, must not pass for the good one."""
    empty = len(json.dumps({**GOOD, "delivery_marker": "/"}, sort_keys=True))
    largest = json.dumps({**GOOD, "delivery_marker": "/" * (state.LARGEST - empty + 1)}, sort_keys=True).encode()
    assert len(largest) == state.LARGEST
    _save(folder, largest)
    assert _check(folder) == (True, [])
    for behind in (b" ", b"x", b"{}" * state.LARGEST):
        _save(folder, largest + behind)
        _refused(folder, "the run record is too long, so it is damaged")


@pytest.mark.parametrize("change, text", [
    ({"started_at": (START - timedelta(days=1)).isoformat()}, "does not start today"),
    ({"started_at": (NOW + timedelta(minutes=1)).isoformat()}, "does not start today"),
    ({"started_at": "0001-01-01T00:00:00+14:00"}, "a time that no calendar has"),
    ({"ended_at": (START - timedelta(minutes=1)).isoformat()}, "end time lies before its start"),
    ({"ended_at": (NOW + timedelta(minutes=1)).isoformat()}, "after this check"),
])
def test_times_that_do_not_fit_alert(folder, change, text):
    _save(folder, {**GOOD, **change})
    _refused(folder, text)


@pytest.mark.parametrize("ended", [START - timedelta(seconds=1), NOW + timedelta(seconds=1)])
@pytest.mark.parametrize("failure, outcome", [
    ({"exit_code": 3}, "exit code 3; the delivery marker is there"),
    ({"delivered": False}, "exit code 0; no delivery marker was found"),
    ({"exit_code": 3, "delivered": None}, "exit code 3; delivery is unknown"),
])
def test_a_failed_run_with_an_impossible_end_reports_the_time_under_the_checks_own_name(folder, ended, failure, outcome):
    """The trigger did not see that time: under its name the notifier could hold the alert back as a repeat."""
    _save(folder, {**GOOD, "ended_at": ended.isoformat(), **failure})
    _refused(folder, "but its end time lies before its start or after this check", OWN)
    _refused(folder, outcome, OWN)


def test_the_day_is_the_one_in_madrid(folder):
    _save(folder, GOOD)
    assert _check(folder, NOW.astimezone(ZoneInfo("UTC"))) == (True, [])
    night = datetime(2026, 12, 28, 23, 30, tzinfo=ZoneInfo("UTC"))  # 29 December in Madrid
    good, ((text, key),) = _check(folder, night)
    assert good is False and "2026-12-29: there is no run record" in text and key == "daily-report:delivery:2026-12-29"


@pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
def test_a_record_that_others_can_write_is_not_trusted(folder, mode):
    _save(folder, GOOD).chmod(mode)
    _refused(folder, "another user could have written the run record")


def test_a_record_of_another_user_is_not_trusted(folder, monkeypatch):
    path, me = _save(folder, GOOD), os.geteuid()
    with monkeypatch.context() as patch:
        patch.setattr(state.os, "geteuid", lambda: me + 1)
        with pytest.raises(state.RecordError, match="another user could have written"):
            state.read(path)
    assert state.read(path) == GOOD


@pytest.mark.parametrize("kind, text", [
    ("link", "cannot be opened as a file of its own"), ("folder", "is not a regular file"), ("pipe", "is not a regular file"),
])
def test_a_record_that_is_no_file_of_its_own_alerts(folder, tmp_path, kind, text):
    path = _save(folder, GOOD)
    if kind == "link":
        path.rename(tmp_path / "elsewhere.json")
        path.symlink_to(tmp_path / "elsewhere.json")
    else:
        path.unlink()
        path.mkdir() if kind == "folder" else os.mkfifo(path)
    _refused(folder, text)


@pytest.mark.parametrize("kind, text", [
    ("open", "is not private"), ("above", "another user can change"), ("link", "leads through a link"),
    ("missing", "does not exist"), ("relative", "is not an absolute path"), ("unset", "is missing"),
])
def test_a_folder_that_cannot_be_trusted_alerts_and_is_not_made(folder, tmp_path, kind, text):
    _save(folder, GOOD)
    where = folder
    if kind == "open":
        folder.chmod(0o770)
    elif kind == "above":
        tmp_path.chmod(0o777)
    elif kind == "link":
        where = tmp_path / "link"
        where.symlink_to(folder)
    elif kind == "missing":
        where = tmp_path / "none"
    else:
        where = {"relative": "state", "unset": ""}[kind]
    try:
        _refused(where, text)
    finally:
        tmp_path.chmod(0o700)
    assert not (tmp_path / "none").exists()


def test_an_alert_that_does_not_go_out_is_written_to_the_log(folder, capsys):
    assert check.check({SETTING: str(folder)}, NOW, lambda *_a, **_k: False) is False
    assert "No alert went out now" in (err := capsys.readouterr().err) and "there is no run record" in err


def test_the_check_changes_nothing(folder):
    path = _save(folder, GOOD)
    before = (path.read_bytes(), path.stat().st_mtime_ns, sorted(os.listdir(folder)))
    _check(folder)
    assert (path.read_bytes(), path.stat().st_mtime_ns, sorted(os.listdir(folder))) == before


@pytest.mark.parametrize("good, code", [(True, 0), (False, 1)])
def test_the_exit_code_tells_the_result(monkeypatch, good, code):
    import lib.notify

    monkeypatch.setattr(lib.notify, "Notifier", lambda: SimpleNamespace(has_transport=lambda: True, send=None))
    monkeypatch.setattr(check, "check", lambda *_args: good)
    assert check.main() == code


def test_without_a_way_to_alert_the_check_is_an_error(monkeypatch):
    import lib.notify

    monkeypatch.setattr(lib.notify, "Notifier", lambda: SimpleNamespace(has_transport=lambda: False))
    with pytest.raises(RuntimeError, match="transport unavailable"):
        check.main()
