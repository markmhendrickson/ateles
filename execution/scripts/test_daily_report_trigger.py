"""Daily report trigger, with no live notifier."""

import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from execution.scripts import daily_report_trigger as trigger

NOW = datetime(2026, 12, 28, 7, 0, tzinfo=ZoneInfo("Europe/Madrid"))


def _delivers(_argv, *, env, **_kwargs):
    Path(env["ATELES_DAILY_REPORT_DELIVERY_MARKER"]).touch()
    return SimpleNamespace(returncode=0)


def test_trigger_runs_configured_command_and_records_completed_run(tmp_path):
    calls = []
    env = {"ATELES_DAILY_REPORT_COMMAND": "python3 report.py",
           "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        marker = Path(kwargs["env"]["ATELES_DAILY_REPORT_DELIVERY_MARKER"])
        marker.touch()
        return SimpleNamespace(returncode=0)

    trigger.trigger(env, NOW, run, lambda *_args, **_kwargs: True,
                    end_clock=lambda: NOW)
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert calls[0][0] == ["python3", "report.py"]
    assert calls[0][1]["timeout"] == trigger.TIMEOUT_SECONDS
    assert record["exit_code"] == 0
    assert record["delivered"] is True
    assert record["started_at"] and record["ended_at"]
    assert Path(record["delivery_marker"]).exists()


@pytest.mark.parametrize("marker_kind, accepted", [
    ("file", True), ("missing", False), ("link", False), ("folder", False),
])
def test_marker_kind_decides_delivery(tmp_path, marker_kind, accepted):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}

    def run(_argv, *, env, **_kwargs):
        marker = Path(env["ATELES_DAILY_REPORT_DELIVERY_MARKER"])
        if marker_kind == "file":
            marker.touch()
        elif marker_kind == "link":
            target = tmp_path / "target.marker"
            target.touch()
            marker.symlink_to(target)
        elif marker_kind == "folder":
            marker.mkdir()
        return SimpleNamespace(returncode=0)

    notices = []
    assert trigger.trigger(env, NOW, run, lambda *args, **_kwargs: notices.append(args[0]) or True,
                           end_clock=lambda: NOW) is accepted
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert record["delivered"] is accepted
    assert len(notices) == (0 if accepted else 1)
    assert accepted or "ended with exit code 0; no delivery marker was found" in notices[0]


@pytest.mark.parametrize("when", ["after_return", "during_end_clock"])
def test_marker_written_after_the_look_is_not_delivery(tmp_path, when):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    markers = []

    def run(_argv, *, env, **_kwargs):
        markers.append(Path(env["ATELES_DAILY_REPORT_DELIVERY_MARKER"]))
        return SimpleNamespace(returncode=0)

    def end_clock():
        if when == "during_end_clock":
            markers[0].touch()
        return NOW

    assert trigger.trigger(env, NOW, run, lambda *_args, **_kwargs: True, end_clock=end_clock) is False
    if when == "after_return":
        markers[0].touch()
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert record["delivered"] is False


def test_preexisting_daily_marker_is_not_delivery(tmp_path):
    (tmp_path / "delivery-2026-12-28.marker").touch()
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    received = []

    def run(_argv, *, env, **_kwargs):
        received.append(env["ATELES_DAILY_REPORT_DELIVERY_MARKER"])
        return SimpleNamespace(returncode=0)

    assert trigger.trigger(env, NOW, run, lambda *_args, **_kwargs: True, end_clock=lambda: NOW) is False
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert record["delivery_marker"] == received[0]
    assert received[0] != str(tmp_path / "delivery-2026-12-28.marker")
    assert record["delivered"] is False


@pytest.mark.parametrize("code", [0, 3])
def test_marker_that_cannot_be_inspected_is_unknown_and_alerts(monkeypatch, tmp_path, code):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    original_lstat = Path.lstat
    marker_path = []

    def broken_lstat(path):
        if marker_path and path == marker_path[0]:
            raise PermissionError("marker denied")
        return original_lstat(path)

    def run(_argv, *, env, **_kwargs):
        marker_path.append(Path(env["ATELES_DAILY_REPORT_DELIVERY_MARKER"]))
        marker_path[0].touch()
        return SimpleNamespace(returncode=code)

    notices = []
    monkeypatch.setattr(Path, "lstat", broken_lstat)
    assert trigger.trigger(env, NOW, run, lambda *args, **kwargs: notices.append((args[0], kwargs)) or True,
                           end_clock=lambda: NOW) is False
    record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
    assert record["delivered"] is None and record["exit_code"] == code and record["ended_at"]
    assert len(notices) == 1 and "delivery is unknown" in notices[0][0]
    assert notices[0][1]["dedupe_key"] == "daily-report:trigger:2026-12-28"


def test_each_run_gets_its_own_marker_path(tmp_path):
    paths = []

    def run(_argv, *, env, **_kwargs):
        marker = Path(env["ATELES_DAILY_REPORT_DELIVERY_MARKER"])
        paths.append(str(marker))
        initial = json.loads((marker.parent / f"run-{marker.name[9:19]}.json").read_text())
        assert initial["delivery_marker"] == str(marker)
        assert initial["delivered"] is None
        return _delivers(_argv, env=env)

    for day, folder in [(NOW, tmp_path / "first"),
                        (NOW + timedelta(days=1), tmp_path / "first"),
                        (NOW, tmp_path / "second"),
                        (NOW, tmp_path / "third")]:
        env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(folder)}
        assert trigger.trigger(env, day, run, lambda *_args, **_kwargs: True, end_clock=lambda: day)
        record = json.loads((folder / f"run-{day.date().isoformat()}.json").read_text())
        assert record["delivery_marker"] == paths[-1]
        assert Path(paths[-1]).name.startswith(f"delivery-{day.date().isoformat()}-")
    assert len(set(paths)) == len(paths)


@pytest.mark.parametrize("marker", [True, False])
@pytest.mark.parametrize("failure, code, text", [
    ("exit", 3, "the command ended with exit code 3"),
    ("timeout", 124, "the command was stopped after 480 seconds"),
    ("start", 127, "the command did not start"),
    ("argument", 127, "the command did not start"),
])
def test_failed_command_keeps_its_exit_code_and_alerts_once(tmp_path, failure, code, text, marker):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}

    def run(_argv, *, env, **_kwargs):
        if marker:
            Path(env["ATELES_DAILY_REPORT_DELIVERY_MARKER"]).touch()
        if failure == "argument":
            raise ValueError("embedded null byte")
        if failure == "timeout":
            raise subprocess.TimeoutExpired("report", trigger.TIMEOUT_SECONDS)
        if failure == "start":
            raise OSError("cannot start")
        return SimpleNamespace(returncode=3)

    notices = []

    def notify(message, **kwargs):
        record = json.loads((tmp_path / "run-2026-12-28.json").read_text())
        assert record["delivered"] is marker and record["exit_code"] == code and record["ended_at"]
        notices.append((message, kwargs["dedupe_key"]))
        return True

    assert trigger.trigger(env, NOW, run, notify, end_clock=lambda: NOW) is False
    delivery = "the delivery marker is there" if marker else "no delivery marker was found"
    assert len(notices) == 1 and f"Daily report failed: {text}; {delivery}." in notices[0][0]
    assert notices[0][1] == "daily-report:trigger:2026-12-28"


def test_missing_command_refuses_and_alerts(tmp_path):
    notices = []
    env = {"ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    assert trigger.trigger(env, NOW, lambda *_args, **_kwargs: None,
                           lambda *args, **kwargs: notices.append((args, kwargs)) or True) is False
    assert "ATELES_DAILY_REPORT_COMMAND" in notices[0][0][0]
    assert not list(tmp_path.iterdir())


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
    run = lambda *args, **kwargs: calls.append(1) or _delivers(*args, **kwargs)
    assert trigger.trigger(env, NOW, run, lambda *_args, **_kwargs: True) is True
    assert trigger.trigger(env, NOW, run, lambda *_args, **_kwargs: True) is False
    assert calls == [1]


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
    assert trigger.trigger(env, NOW, _delivers,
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


def test_unconfirmed_alert_on_failed_run_raises_and_keeps_the_record(tmp_path):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    with pytest.raises(RuntimeError, match="alert not confirmed"):
        trigger.trigger(env, NOW, lambda *_args, **_kwargs: SimpleNamespace(returncode=3),
                        lambda *_args, **_kwargs: False, end_clock=lambda: NOW)
    assert json.loads((tmp_path / "run-2026-12-28.json").read_text())["exit_code"] == 3


@pytest.mark.parametrize("state", ["state", "./state", "../state"])
def test_relative_state_folder_refused_before_io(state, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    notices, calls = [], []
    env = {"ATELES_DAILY_REPORT_STATE_DIR": state, "ATELES_DAILY_REPORT_COMMAND": "report"}
    assert trigger.trigger(env, NOW, lambda *_args, **_kwargs: calls.append(1),
                           lambda *args, **kwargs: notices.append((args[0], kwargs)) or True) is False
    assert calls == [] and len(notices) == 1
    assert "ATELES_DAILY_REPORT_STATE_DIR is not an absolute path" in notices[0][0]
    assert notices[0][1]["dedupe_key"] == "daily-report:trigger:2026-12-28"
    assert list(tmp_path.iterdir()) == []


def test_home_state_folder_expands_to_absolute(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    env = {"ATELES_DAILY_REPORT_STATE_DIR": "~/state", "ATELES_DAILY_REPORT_COMMAND": "report"}
    assert trigger.trigger(env, NOW, _delivers,
                           lambda *_args, **_kwargs: pytest.fail("unexpected alert"), end_clock=lambda: NOW) is True
    assert (tmp_path / "state/run-2026-12-28.json").is_file()


def test_alert_names_home_relative_record_and_log_folders(tmp_path):
    env = {"HOME": str(tmp_path), "ATELES_DAILY_REPORT_COMMAND": "",
           "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path / ".local/state/ateles/daily-report")}
    notices = []
    assert trigger.trigger(env, NOW, lambda *_args, **_kwargs: None,
                           lambda *args, **_kwargs: notices.append(args[0]) or True) is False
    assert "~/.local/state/ateles/daily-report" in notices[0] and "~/Library/Logs/ateles" in notices[0]
    assert str(tmp_path) not in notices[0]


def _refused(env):
    notices, calls = [], []
    assert trigger.trigger(env, NOW, lambda *_args, **_kwargs: calls.append(1),
                           lambda *args, **kwargs: notices.append((args[0], kwargs)) or True) is False
    assert calls == [] and len(notices) == 1
    assert notices[0][1]["dedupe_key"] == "daily-report:trigger:2026-12-28"
    return notices[0][0]


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o770, 0o777, 0o1777, 0o701])
def test_folder_open_to_others_is_refused(tmp_path, mode):
    folder = tmp_path / "state"
    folder.mkdir()
    folder.chmod(mode)
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(folder)}
    assert "is not private" in _refused(env)
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("mode, accepted", [(0o777, False), (0o775, False), (0o1777, True), (0o755, True)])
def test_folder_above_that_others_can_change_is_refused(tmp_path, mode, accepted):
    above = tmp_path / "above"
    above.mkdir()
    above.chmod(mode)
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(above / "state")}
    if accepted:
        assert trigger.trigger(env, NOW, _delivers,
                               lambda *_args, **_kwargs: pytest.fail("unexpected alert"), end_clock=lambda: NOW)
        assert (above / "state").stat().st_mode & 0o777 == 0o700
    else:
        assert "lies in a folder that another user can change" in _refused(env)
        assert not list(above.glob("state/*"))


@pytest.mark.parametrize("whose", ["folder", "above"])
def test_folder_of_another_user_is_refused(tmp_path, monkeypatch, whose):
    folder = tmp_path / "above/state"
    folder.mkdir(parents=True)
    folder.chmod(0o700)
    foreign = folder if whose == "folder" else folder.parent
    original = Path.stat

    def stat_of_another_user(path, **kwargs):
        info = original(path, **kwargs)
        if path == foreign.resolve():
            return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1)
        return info

    monkeypatch.setattr(Path, "stat", stat_of_another_user)
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(folder)}
    assert ("is not private" if whose == "folder" else "another user can change") in _refused(env)
    assert list(folder.iterdir()) == []


def test_link_is_judged_by_the_folder_it_leads_to(tmp_path):
    target = tmp_path / "shared"
    target.mkdir()
    target.chmod(0o777)
    link = tmp_path / "state"
    link.symlink_to(target)
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(link)}
    assert "is not private" in _refused(env)
    assert list(target.iterdir()) == []


def test_file_in_place_of_the_folder_is_refused_with_its_own_reason(tmp_path):
    place = tmp_path / "state"
    place.write_text("untouched")
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(place)}
    assert "ATELES_DAILY_REPORT_STATE_DIR is not a folder" in _refused(env)
    assert place.read_text() == "untouched"


@pytest.mark.parametrize("state", ["", "   "])
def test_missing_state_folder_is_refused(state):
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": state}
    assert "ATELES_DAILY_REPORT_STATE_DIR is missing" in _refused(env)


@pytest.mark.parametrize("error", [OSError, RuntimeError, ValueError])
def test_state_folder_that_cannot_be_read_alerts(error, monkeypatch, tmp_path):
    def broken(_environ, create=False):
        raise error("bad state")
    monkeypatch.setattr(trigger, "state_folder", broken)
    env = {"ATELES_DAILY_REPORT_COMMAND": "report", "ATELES_DAILY_REPORT_STATE_DIR": str(tmp_path)}
    assert "could not be written or located" in _refused(env)
