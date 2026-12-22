"""Behavioral tests for the scheduled disk watcher using synthetic paths only."""

from __future__ import annotations

import importlib.util
import plistlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).with_name("disk_watch.py")


def load_watch():
    spec = importlib.util.spec_from_file_location("disk_watch", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def watch(tmp_path, monkeypatch):
    dw = load_watch()
    monkeypatch.setattr(dw, "LOG_FILE", tmp_path / "disk-watch.csv")
    monkeypatch.setattr(
        dw,
        "WORK_DIRS",
        (
            tmp_path / "work",
            tmp_path / "repos",
            tmp_path / "codex",
            tmp_path / "claude",
        ),
    )
    monkeypatch.setattr(dw, "DATA_VOLUME", tmp_path)
    monkeypatch.setattr(
        dw.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=20 * 1024**3, used=80 * 1024**3),
    )
    dw._real_directory_sizes = dw.directory_sizes
    monkeypatch.setattr(
        dw,
        "directory_sizes",
        lambda: [("work", "4.0 GB"), ("repos", "3.0 GB"), ("codex", "2.0 GB")],
    )
    messages = []
    monkeypatch.setattr(
        dw, "send_alert", lambda message: messages.append(message) or True
    )
    return dw, messages


def test_below_30_alerts_once_then_suppresses_for_12_hours(watch):
    dw, messages = watch
    dw.run(now=100_000)
    dw.run(now=100_000 + 11 * 3600)
    assert len(messages) == 1
    assert "20.0 GB" in messages[0]
    dw.run(now=100_000 + 12 * 3600)
    assert len(messages) == 2


def test_below_15_uses_card_needed_fallback(watch, monkeypatch):
    dw, messages = watch
    monkeypatch.setattr(
        dw.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=14 * 1024**3, used=86 * 1024**3),
    )
    dw.run(now=100_000)
    assert len(messages) == 1
    assert "CARD NEEDED" in messages[0]


def test_crossing_card_threshold_alerts_even_after_warning(watch, monkeypatch):
    dw, messages = watch
    dw.run(now=100_000)
    monkeypatch.setattr(
        dw.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=14 * 1024**3, used=86 * 1024**3),
    )
    dw.run(now=100_001)
    assert len(messages) == 2
    assert "CARD NEEDED" in messages[1]


def test_at_or_above_30_is_quiet(watch, monkeypatch):
    dw, messages = watch
    monkeypatch.setattr(
        dw.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=30 * 1024**3, used=70 * 1024**3),
    )
    dw.run(now=100_000)
    assert messages == []


def test_failed_disk_read_alerts(watch, monkeypatch):
    dw, messages = watch

    def fail(_path):
        raise OSError("read failed")

    monkeypatch.setattr(dw.shutil, "disk_usage", fail)
    dw.run(now=100_000)
    assert len(messages) == 1
    assert "unknown" in messages[0]


def test_missing_data_volume_sends_direct_unknown_notice(watch, monkeypatch, tmp_path):
    dw, messages = watch
    monkeypatch.setattr(dw, "DATA_VOLUME", tmp_path / "missing")

    def unexpected_read(_path):
        pytest.fail("disk usage must not fall back to another volume")

    monkeypatch.setattr(dw.shutil, "disk_usage", unexpected_read)
    with pytest.raises(ValueError, match="data volume unavailable"):
        dw.run(now=100_000)
    assert len(messages) == 1
    assert "status unknown" in messages[0]


def test_explicit_root_data_volume_can_be_measured(watch, monkeypatch):
    dw, messages = watch
    monkeypatch.setattr(dw, "DATA_VOLUME", Path("/unavailable-data-volume"))
    monkeypatch.setenv("ATELES_DISK_WATCH_DATA_VOLUME", "/")
    measured = []

    def disk_usage(path):
        measured.append(path)
        return SimpleNamespace(free=20 * dw.GIB, used=80 * dw.GIB)

    monkeypatch.setattr(dw.shutil, "disk_usage", disk_usage)
    dw.run(now=100_000)
    assert measured == [Path("/")]
    assert "20.0 GB" in messages[0]


@pytest.mark.parametrize("configured_volume", ["", "relative-volume"])
def test_invalid_configured_volume_sends_unknown_notice(
    watch, monkeypatch, configured_volume
):
    dw, messages = watch
    monkeypatch.setenv("ATELES_DISK_WATCH_DATA_VOLUME", configured_volume)
    with pytest.raises(ValueError, match="data volume unavailable"):
        dw.run(now=100_000)
    assert messages == [
        "Disk watch could not evaluate or record free space; status unknown."
    ]


@pytest.mark.parametrize(
    ("first_free_gib", "first_error", "second_free_gib", "second_error", "expected"),
    [
        (20, True, 20, False, "20.0 GB"),
        (20, True, 14, False, "CARD NEEDED"),
        (20, False, 20, True, "unknown"),
        (14, False, 20, False, "20.0 GB"),
    ],
)
def test_receipts_do_not_suppress_other_alert_kinds(
    watch,
    monkeypatch,
    first_free_gib,
    first_error,
    second_free_gib,
    second_error,
    expected,
):
    dw, messages = watch

    def read(free_gib, error):
        if error:
            raise OSError("read failed")
        return SimpleNamespace(free=free_gib * dw.GIB, used=80 * dw.GIB)

    monkeypatch.setattr(
        dw.shutil, "disk_usage", lambda _path: read(first_free_gib, first_error)
    )
    dw.run(now=100_000)
    monkeypatch.setattr(
        dw.shutil, "disk_usage", lambda _path: read(second_free_gib, second_error)
    )
    dw.run(now=100_001)
    assert len(messages) == 2
    assert expected in messages[1]


def test_future_receipt_does_not_suppress_current_warning(watch):
    dw, messages = watch
    dw.run(now=100_000 + 13 * 3600)
    dw.run(now=100_000)
    assert len(messages) == 2
    assert "20.0 GB" in messages[1]


def test_du_timeout_reports_unknown(watch, monkeypatch, tmp_path):
    dw, messages = watch
    for folder in dw.WORK_DIRS:
        folder.mkdir()

    def du(_args, **_kwargs):
        raise subprocess.TimeoutExpired("du", 60)

    monkeypatch.setattr(dw.subprocess, "run", du)
    monkeypatch.setattr(dw, "WORK_DIRS", (tmp_path / "work",))
    monkeypatch.setattr(dw, "directory_sizes", dw._real_directory_sizes)
    dw.run(now=100_000)
    assert "unknown" in messages[0]


def test_log_line_written_each_run(watch):
    dw, _ = watch
    dw.run(now=100_000)
    dw.run(now=100_001)
    lines = dw.LOG_FILE.read_text().splitlines()
    assert len(lines) == 2
    assert all("20.0,80.0" in line for line in lines)


def test_failed_delivery_retries_and_keeps_growth_log(watch, monkeypatch):
    dw, messages = watch
    monkeypatch.setattr(
        dw, "send_alert", lambda message: messages.append(message) or False
    )
    dw.run(now=100_000)
    dw.run(now=100_001)
    assert len(messages) == 2
    assert len(dw.LOG_FILE.read_text().splitlines()) == 2


def test_launchd_template_runs_every_30_minutes():
    template = SCRIPT.with_name("com.ateles.disk-watch.plist.template").read_text()
    document = template.replace("{{HOME}}", "/tmp/synthetic-home").replace(
        "{{CHECKOUT}}", "/tmp/synthetic-checkout"
    )
    plist = plistlib.loads(document.encode())
    assert plist["StartInterval"] == 1800
    assert plist["ProgramArguments"][1].endswith("/execution/scripts/disk_watch.py")


def test_log_write_failure_alerts_directly(watch, tmp_path, monkeypatch):
    dw, messages = watch
    blocked = tmp_path / "blocked"
    blocked.write_text("file, not directory")
    monkeypatch.setattr(dw, "LOG_FILE", blocked / "disk-watch.csv")
    with pytest.raises(OSError):
        dw.run(now=100_000)
    assert len(messages) == 1
    assert "status unknown" in messages[0]


def test_invalid_threshold_alerts_directly(watch, monkeypatch):
    dw, messages = watch
    monkeypatch.setenv("ATELES_DISK_WATCH_ALERT_GB", "invalid")
    with pytest.raises(ValueError):
        dw.run(now=100_000)
    assert len(messages) == 1
    assert "status unknown" in messages[0]
