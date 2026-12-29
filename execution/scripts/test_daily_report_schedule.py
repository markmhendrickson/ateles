"""Daily report schedule contract, with no live launchd or notifier."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from execution.scripts import daily_report_delivery_check as check
from execution.scripts import daily_report_trigger as trigger

NOW = datetime(2026, 12, 28, 7, 0, tzinfo=ZoneInfo("Europe/Madrid"))


def test_trigger_runs_configured_command_and_records_completed_run(tmp_path):
    calls = []
    env = {"ATELES_DAILY_REPORT_COMMAND": "python3 report.py",
           "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        Path(kwargs["env"]["ATELES_DAILY_REPORT_DELIVERY_MARKER"]).touch()
        return SimpleNamespace(returncode=0)

    trigger.trigger(env, NOW, run, lambda *_args, **_kwargs: True)
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert calls[0][0] == ["python3", "report.py"]
    assert calls[0][1]["timeout"] == trigger.TIMEOUT_SECONDS
    assert record["exit_code"] == 0
    assert record["started_at"] and record["ended_at"]
    assert Path(record["delivery_marker"]).exists()
    assert check.check(env, NOW, lambda *_args, **_kwargs: True) is True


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
        path = Path("deploy/launchd") / f"com.ateles.daily-report-{name}.plist.template"
        data = plistlib.loads(path.read_bytes())
        assert data["StartCalendarInterval"] == {"Hour": 7, "Minute": minute}
        assert data["EnvironmentVariables"]["TZ"] == "Europe/Madrid"
        assert "{{" in path.read_text()


def test_command_limit_ends_before_delivery_check():
    import plistlib

    launchd = Path("deploy/launchd")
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
    assert "exit code" in notices[0][0]


def test_unconfirmed_alert_fails_closed(tmp_path):
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    try:
        check.check(env, NOW, lambda *_args, **_kwargs: False)
    except RuntimeError as exc:
        assert "alert not confirmed" in str(exc)
    else:
        raise AssertionError("an unconfirmed alert must fail closed")
