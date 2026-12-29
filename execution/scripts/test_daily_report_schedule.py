"""Daily report schedule contract, with no live launchd or notifier."""

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from execution.scripts import daily_report_delivery_check as check
from execution.scripts import daily_report_trigger as trigger

NOW = datetime(2026, 12, 28, 7, 0, tzinfo=ZoneInfo("Europe/Madrid"))
TEMPLATES = Path(__file__).resolve().parents[2] / "deploy/launchd"


@pytest.mark.parametrize("error", [OSError, RuntimeError, ValueError])
@pytest.mark.parametrize("job", [trigger, check])
def test_state_folder_resolution_alerts(job, error, monkeypatch, tmp_path):
    notices = []
    monkeypatch.setattr(job, "Path", lambda _value: (_ for _ in ()).throw(error("bad state")))
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path),
           "ATELES_DAILY_REPORT_COMMAND": "report"}
    notify = lambda *args, **kwargs: notices.append((args, kwargs)) or True
    result = (trigger.trigger(env, NOW, lambda *_args, **_kwargs: None, notify)
              if job is trigger else check.check(env, NOW, notify))
    assert result is False
    assert len(notices) == 1
    assert notices[0][1]["dedupe_key"] == (
        "daily-report:trigger:2026-12-28" if job is trigger
        else "daily-report:delivery:2026-12-28")


def test_delivery_marker_stat_error_alerts(monkeypatch, tmp_path):
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    marker = tmp_path / "delivery-2026-12-28.marker"
    (tmp_path / "run-2026-12-28.json").write_text(json.dumps({
        "started_at": NOW.isoformat(), "ended_at": NOW.isoformat(),
        "exit_code": 0, "delivery_marker": str(marker)}))
    original = Path.lstat
    def broken_lstat(path):
        if path == marker:
            raise PermissionError("marker denied")
        return original(path)
    monkeypatch.setattr(Path, "lstat", broken_lstat)
    notices = []
    assert check.check(env, NOW, lambda *args, **kwargs: notices.append((args, kwargs)) or True) is False
    assert "unreadable" in notices[0][0][0]
    assert notices[0][1]["dedupe_key"] == "daily-report:delivery:2026-12-28"


def test_trigger_runs_configured_command_and_records_completed_run(tmp_path):
    calls = []
    env = {"ATELES_DAILY_REPORT_COMMAND": "python3 report.py",
           "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        marker = Path(kwargs["env"]["ATELES_DAILY_REPORT_DELIVERY_MARKER"])
        marker.touch()
        os.utime(marker, (NOW.timestamp(), NOW.timestamp()))
        return SimpleNamespace(returncode=0)

    trigger.trigger(env, NOW, run, lambda *_args, **_kwargs: True,
                    end_clock=lambda: NOW)
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert calls[0][0] == ["python3", "report.py"]
    assert calls[0][1]["timeout"] == trigger.TIMEOUT_SECONDS
    assert record["exit_code"] == 0
    assert record["started_at"] and record["ended_at"]
    assert Path(record["delivery_marker"]).exists()
    assert check.check(env, NOW, lambda *_args, **_kwargs: True) is True


@pytest.mark.parametrize("case, reason", [
    ("not_time", "unreadable time"), ("number", "unreadable time"),
    ("naive", "unreadable time"), ("naive_end", "unreadable time"),
    ("yesterday", "another day"),
    ("tomorrow", "another day"), ("reversed", "out of order"),
    ("future_end", "ends after the check"), ("record_link", "not a regular file"),
    ("marker_link", "not a regular file"), ("marker_folder", "not a regular file"),
    ("old_marker", "older than the run"), ("future_marker", "future"),
])
def test_delivery_rejects_evidence_outside_run(tmp_path, case, reason):
    marker = tmp_path / "delivery-2026-12-28.marker"
    record_path = tmp_path / "run-2026-12-28.json"
    record = {"started_at": NOW.isoformat(), "ended_at": NOW.isoformat(),
              "exit_code": 0, "delivery_marker": str(marker)}
    if case == "not_time":
        record["started_at"] = "not a time"
    elif case == "number":
        record["started_at"] = 42
    elif case == "naive":
        record["started_at"] = NOW.replace(tzinfo=None).isoformat()
    elif case == "naive_end":
        record["ended_at"] = NOW.replace(tzinfo=None).isoformat()
    elif case == "yesterday":
        record["started_at"] = (NOW - timedelta(days=1)).isoformat()
    elif case == "tomorrow":
        record["ended_at"] = (NOW + timedelta(days=1)).isoformat()
    elif case == "reversed":
        record["ended_at"] = (NOW - timedelta(seconds=1)).isoformat()
    elif case == "future_end":
        record["ended_at"] = (NOW + timedelta(seconds=1)).isoformat()
    record_path.write_text(json.dumps(record))
    if case == "record_link":
        target = tmp_path / "target.json"
        record_path.rename(target)
        record_path.symlink_to(target)
        marker.touch()
    elif case == "marker_link":
        target = tmp_path / "target.marker"
        target.touch()
        marker.symlink_to(target)
    elif case == "marker_folder":
        marker.mkdir()
    else:
        marker.touch()
    marker_time = NOW.timestamp()
    if case == "old_marker":
        marker_time -= 1
    elif case == "future_marker":
        marker_time += 1
    if case not in {"marker_link", "marker_folder"}:
        os.utime(marker, (marker_time, marker_time))
    notices = []
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    assert check.check(env, NOW, lambda *args, **kwargs: notices.append((args, kwargs)) or True) is False
    assert reason in notices[0][0][0]
    assert len(notices) == 1


@pytest.mark.parametrize("start, end, marker_offset", [
    (NOW, NOW, 0),
    (NOW.astimezone(timezone.utc), NOW.astimezone(timezone.utc), 0),
    (NOW - timedelta(microseconds=500000), NOW, -0.5),
    (NOW.replace(microsecond=800000), NOW.replace(microsecond=800000), 0.2),
])
def test_delivery_accepts_same_day_evidence(tmp_path, start, end, marker_offset):
    marker = tmp_path / "delivery-2026-12-28.marker"
    marker.touch()
    os.utime(marker, (NOW.timestamp() + marker_offset,) * 2)
    (tmp_path / "run-2026-12-28.json").write_text(json.dumps({
        "started_at": start.isoformat(), "ended_at": end.isoformat(),
        "exit_code": 0, "delivery_marker": str(marker)}))
    assert check.check({"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}, NOW + timedelta(seconds=1),
                       lambda *_args, **_kwargs: pytest.fail("unexpected alert")) is True


def test_delivery_uses_madrid_day_at_utc_midnight(tmp_path):
    now = datetime(2026, 12, 28, 0, 5, tzinfo=ZoneInfo("Europe/Madrid"))
    marker = tmp_path / "delivery-2026-12-28.marker"
    marker.touch()
    os.utime(marker, (now.timestamp(), now.timestamp()))
    (tmp_path / "run-2026-12-28.json").write_text(json.dumps({
        "started_at": now.astimezone(timezone.utc).isoformat(),
        "ended_at": now.isoformat(), "exit_code": 0, "delivery_marker": str(marker)}))
    assert check.check({"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}, now,
                       lambda *_args, **_kwargs: pytest.fail("unexpected alert")) is True


def test_missing_command_refuses_and_alerts(tmp_path):
    notices = []
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    assert trigger.trigger(env, NOW, lambda *_args, **_kwargs: None,
                           lambda *args, **kwargs: notices.append((args, kwargs)) or True) is False
    assert "ATELES_DAILY_REPORT_COMMAND" in notices[0][0][0]
    assert not list(tmp_path.iterdir())


def test_delivery_check_names_failure_and_dedupes_by_day(tmp_path):
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    notices = []

    def notify(*args, **kwargs):
        notices.append((args, kwargs))
        return True

    assert check.check(env, NOW, notify) is False
    assert "run record" in notices[-1][0][0]
    key = notices[-1][1]["dedupe_key"]
    marker = tmp_path / "delivery-2026-12-28.marker"
    record = {"started_at": NOW.isoformat(), "ended_at": NOW.isoformat(),
              "exit_code": 1, "delivery_marker": str(marker)}
    (tmp_path / "run-2026-12-28.json").write_text(json.dumps(record))
    assert check.check(env, NOW, notify) is False
    assert "exit code" in notices[-1][0][0]
    assert notices[-1][1]["dedupe_key"] == key
    record["exit_code"] = 0
    (tmp_path / "run-2026-12-28.json").write_text(json.dumps(record))
    assert check.check(env, NOW, notify) is False
    assert "delivery marker" in notices[-1][0][0]
    assert notices[-1][1]["dedupe_key"] == key


def test_unreadable_record_fails_closed(tmp_path):
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    (tmp_path / "run-2026-12-28.json").write_text("not json")
    notices = []
    assert check.check(env, NOW, lambda *args, **kwargs: notices.append(args) or True) is False
    assert "run record" in notices[0][0]


def test_launchd_templates_have_madrid_local_calendar_times():
    import plistlib

    for minute, name in [(0, "trigger"), (10, "delivery-check")]:
        path = TEMPLATES / f"com.ateles.daily-report-{name}.plist.template"
        data = plistlib.loads(path.read_bytes())
        assert data["StartCalendarInterval"] == {"Hour": 7, "Minute": minute}
        assert data["EnvironmentVariables"]["TZ"] == "Europe/Madrid"
        assert "{{" in path.read_text()


def test_command_limit_ends_before_delivery_check():
    import plistlib

    launchd = TEMPLATES
    trigger_plist = plistlib.loads((launchd / "com.ateles.daily-report-trigger.plist.template").read_bytes())
    check_plist = plistlib.loads((launchd / "com.ateles.daily-report-delivery-check.plist.template").read_bytes())
    start = trigger_plist["StartCalendarInterval"]
    check_start = check_plist["StartCalendarInterval"]
    interval = (check_start["Hour"] * 60 + check_start["Minute"] -
                start["Hour"] * 60 - start["Minute"]) * 60
    assert interval - trigger.TIMEOUT_SECONDS >= 60


def test_timeout_leaves_completed_failure_record(tmp_path):
    import subprocess

    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("report", trigger.TIMEOUT_SECONDS)

    assert trigger.trigger(env, NOW, timeout, lambda *_args, **_kwargs: True) is False
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert record["exit_code"] == 124
    assert record["ended_at"]


def test_repeat_run_does_not_repeat_command(tmp_path):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    calls = []
    run = lambda *_args, **_kwargs: calls.append(1) or SimpleNamespace(returncode=0)
    assert trigger.trigger(env, NOW, run, lambda *_args, **_kwargs: True) is True
    assert trigger.trigger(env, NOW, run, lambda *_args, **_kwargs: True) is False
    assert calls == [1]


def test_incomplete_record_is_not_success(tmp_path):
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    record = {"started_at": NOW.isoformat(), "ended_at": None, "exit_code": None,
              "delivery_marker": str(tmp_path / "delivery-2026-12-28.marker")}
    (tmp_path / "run-2026-12-28.json").write_text(json.dumps(record))
    notices = []
    assert check.check(env, NOW, lambda *args, **_kwargs: notices.append(args) or True) is False
    assert "run did not finish" in notices[0][0]


def test_unconfirmed_alert_fails_closed(tmp_path):
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    try:
        check.check(env, NOW, lambda *_args, **_kwargs: False)
    except RuntimeError as exc:
        assert "alert not confirmed" in str(exc)
    else:
        raise AssertionError("an unconfirmed alert must fail closed")


def test_existing_trigger_record_alerts_with_dedupe_key(tmp_path):
    (tmp_path / "run-2026-12-28.json").write_text("existing")
    notices = []
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    assert trigger.trigger(env, NOW, lambda *_args, **_kwargs: pytest.fail("command ran"),
                           lambda *args, **kwargs: notices.append((args, kwargs)) or True) is False
    assert "already exists" in notices[0][0][0]
    assert notices[0][1]["dedupe_key"] == "daily-report:trigger:2026-12-28"


def test_command_start_failure_finishes_record(tmp_path):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    def cannot_start(*_args, **_kwargs):
        raise FileNotFoundError("report")
    assert trigger.trigger(env, NOW, cannot_start, lambda *_args, **_kwargs: True) is False
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert record["exit_code"] == 127 and record["ended_at"]


def test_completion_write_failure_alerts_and_keeps_unfinished_record(monkeypatch, tmp_path):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    monkeypatch.setattr(trigger.os, "replace", lambda *_args: (_ for _ in ()).throw(OSError("denied")))
    notices = []
    assert trigger.trigger(env, NOW, lambda *_args, **_kwargs: SimpleNamespace(returncode=0),
                           lambda *args, **kwargs: notices.append((args, kwargs)) or True) is False
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert record["ended_at"] is None and record["exit_code"] is None
    assert "completion record" in notices[0][0][0]
    assert notices[0][1]["dedupe_key"] == "daily-report:trigger:2026-12-28"


@pytest.mark.parametrize("existing", ["link", "file"])
def test_completion_replaces_leftover_temporary_without_writing_through_it(tmp_path, existing):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    temporary = tmp_path / "run-2026-12-28.json.tmp"
    target = tmp_path / "other.json"
    target.write_text("untouched")
    if existing == "link":
        temporary.symlink_to(target)
    else:
        os.link(target, temporary)
    assert trigger.trigger(env, NOW, lambda *_args, **_kwargs: SimpleNamespace(returncode=0),
                           lambda *_args, **_kwargs: pytest.fail("unexpected alert"), end_clock=lambda: NOW)
    record_path = tmp_path / "run-2026-12-28.json"
    assert record_path.is_file() and not record_path.is_symlink()
    assert json.loads(record_path.read_text())["exit_code"] == 0
    assert target.read_text() == "untouched"


def test_completion_temporary_folder_alerts_and_keeps_unfinished_record(monkeypatch, tmp_path):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    temporary = tmp_path / "run-2026-12-28.json.tmp"
    temporary.mkdir()
    original_unlink = Path.unlink
    unlink_attempts = []
    def track_unlink(path, *args, **kwargs):
        if path == temporary:
            unlink_attempts.append(kwargs.get("missing_ok"))
        return original_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", track_unlink)
    notices = []
    assert trigger.trigger(env, NOW, lambda *_args, **_kwargs: SimpleNamespace(returncode=0),
                           lambda *args, **kwargs: notices.append((args, kwargs)) or True) is False
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert record["ended_at"] is None and record["exit_code"] is None
    assert len(notices) == 1
    assert "completion record could not be written" in notices[0][0][0]
    assert unlink_attempts == [True]


def test_trigger_unconfirmed_alert_raises(tmp_path):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    (tmp_path / "run-2026-12-28.json").write_text("existing")
    with pytest.raises(RuntimeError, match="alert not confirmed"):
        trigger.trigger(env, NOW, lambda *_args, **_kwargs: None,
                        lambda *_args, **_kwargs: False)


def test_other_marker_path_alerts_with_reason(tmp_path):
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    (tmp_path / "run-2026-12-28.json").write_text(json.dumps({
        "started_at": NOW.isoformat(), "ended_at": NOW.isoformat(), "exit_code": 0,
        "delivery_marker": str(tmp_path / "other.marker")}))
    notices = []
    assert check.check(env, NOW, lambda *args, **_kwargs: notices.append(args) or True) is False
    assert "invalid delivery marker path" in notices[0][0]


@pytest.mark.parametrize("ended, code, reason", [
    (None, None, "run did not finish"),
    (NOW.isoformat(), 3, "run ended with exit code 3"),
    (NOW.isoformat(), 124, "run timed out (exit code 124)"),
    (NOW.isoformat(), 127, "command did not start (exit code 127)"),
])
def test_delivery_alert_names_run_failure(tmp_path, ended, code, reason):
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    (tmp_path / "run-2026-12-28.json").write_text(json.dumps({
        "started_at": NOW.isoformat(), "ended_at": ended, "exit_code": code}))
    notices = []
    assert check.check(env, NOW, lambda *args, **_kwargs: notices.append(args) or True) is False
    assert reason in notices[0][0]


def test_delivery_deep_json_alerts(monkeypatch, tmp_path):
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    (tmp_path / "run-2026-12-28.json").write_text("{}")
    monkeypatch.setattr(check.json, "loads", lambda *_args: (_ for _ in ()).throw(RecursionError()))
    notices = []
    assert check.check(env, NOW, lambda *args, **_kwargs: notices.append(args) or True) is False
    assert "unreadable" in notices[0][0]


@pytest.mark.parametrize("job", [trigger, check])
def test_alerts_name_home_relative_record_and_log_folders(job, tmp_path):
    env = {"HOME": str(tmp_path), "ATELES_DAILY_REPORT_STATE_DIR":
           str(tmp_path / ".local/state/ateles/daily-report")}
    if job is trigger:
        env["ATELES_DAILY_REPORT_COMMAND"] = ""
    notices = []
    notify = lambda *args, **_kwargs: notices.append(args) or True
    if job is trigger:
        assert trigger.trigger(env, NOW, lambda *_args, **_kwargs: None, notify) is False
    else:
        assert check.check(env, NOW, notify) is False
    assert "~/.local/state/ateles/daily-report" in notices[0][0]
    assert "~/Library/Logs/ateles" in notices[0][0]
    assert str(tmp_path) not in notices[0][0]
