"""Daily report installer exercises a fake HOME and fake launchctl only."""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LABELS = ["com.ateles.daily-report-trigger", "com.ateles.daily-report-delivery-check"]
OLD = b"previous installed file\n"

LAUNCHCTL = """#!/usr/bin/env bash
echo "$1 $2" >> "$STUB_DIR/calls"
case "$1" in
  list) cat "$STUB_DIR/loaded"; exit 0 ;;
  unload) sed -i "/$(basename "$2" .plist)$/d" "$STUB_DIR/loaded"; exit 0 ;;
  load)
    label="$(basename "$2" .plist)"
    printf -- '-\\t0\\t%s\\n' "$label" >> "$STUB_DIR/loaded"
    exit 0 ;;
esac
exit 1
"""


@pytest.fixture
def fixture(tmp_path):
    scripts = tmp_path / "execution/scripts"
    daemons = tmp_path / "execution/daemons"
    templates = tmp_path / "deploy/launchd"
    scripts.mkdir(parents=True)
    (daemons / "daily-report").mkdir(parents=True)
    templates.mkdir(parents=True)
    shutil.copy(ROOT / "execution/scripts/install_report_schedule.sh", scripts)
    (scripts / "render_daemon_plist.py").symlink_to(
        ROOT / "execution/scripts/render_daemon_plist.py"
    )
    shutil.copy(ROOT / "execution/daemons/daily-report/install.sh", daemons / "daily-report/install.sh")
    shutil.copy(ROOT / "execution/daemons/_install_plist.sh", daemons / "_install_plist.sh")
    for label in LABELS:
        shutil.copy(ROOT / "deploy/launchd" / f"{label}.plist.template", templates)

    home = tmp_path / "home"
    installed = home / "Library/LaunchAgents"
    installed.mkdir(parents=True)
    for label in LABELS:
        (installed / f"{label}.plist").write_bytes(OLD)
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "launchctl").write_text(LAUNCHCTL)
    (stub / "launchctl").chmod(0o755)
    (stub / "loaded").write_text("")
    zone = tmp_path / "localtime"
    zone.symlink_to("/usr/share/zoneinfo/Europe/Madrid")
    return scripts, templates, home, installed, stub, zone


def run_install(fixture, command="echo report", zone=None):
    scripts, _, home, _, stub, default_zone = fixture
    env = os.environ.copy()
    env.update(HOME=str(home), STUB_DIR=str(stub),
               PATH=f"{stub}:/usr/bin:/bin:{Path(os.sys.executable).parent}")
    if command is None:
        env.pop("ATELES_DAILY_REPORT_COMMAND", None)
    else:
        env["ATELES_DAILY_REPORT_COMMAND"] = command
    return subprocess.run(
        ["bash", str(scripts / "install_report_schedule.sh"),
         "--test-localtime", str(zone or default_zone)],
        env=env, capture_output=True, text=True, timeout=30,
    )


def calls(fixture):
    log = fixture[4] / "calls"
    return log.read_text().splitlines() if log.exists() else []


def assert_unchanged(fixture):
    assert all((fixture[3] / f"{label}.plist").read_bytes() == OLD for label in LABELS)
    assert not calls(fixture)


def test_both_jobs_load(fixture):
    result = run_install(fixture)
    assert result.returncode == 0, result.stderr
    assert [line for line in calls(fixture) if line.startswith("load ")] == [
        f"load {fixture[3] / (label + '.plist')}" for label in LABELS
    ]
    for label in LABELS:
        data = plistlib.loads((fixture[3] / f"{label}.plist").read_bytes())
        assert data["Label"] == label


def test_missing_command_refuses_without_changes(fixture):
    result = run_install(fixture, command=None)
    assert result.returncode != 0
    assert "ATELES_DAILY_REPORT_COMMAND" in result.stderr
    assert_unchanged(fixture)


@pytest.mark.parametrize("zone_target", [
    "/usr/share/zoneinfo/Etc/UTC", "/missing/zoneinfo/Europe/Madrid", None,
])
def test_other_or_unreadable_zone_refuses_without_changes(fixture, zone_target):
    zone = fixture[5]
    zone.unlink()
    if zone_target is not None:
        zone.symlink_to(zone_target)
    result = run_install(fixture)
    assert result.returncode != 0
    assert "found:" in result.stderr
    if zone_target == "/usr/share/zoneinfo/Etc/UTC":
        assert "Etc/UTC" in result.stderr
    else:
        assert "unreadable" in result.stderr
    assert_unchanged(fixture)


def test_refused_second_template_leaves_both_installed_files(fixture):
    path = fixture[1] / f"{LABELS[1]}.plist.template"
    path.write_text(path.read_text().replace("<key>TZ</key>", "<key>UNDECLARED</key>"))
    result = run_install(fixture)
    assert result.returncode != 0
    assert "Refused delivery-check template" in result.stderr
    assert_unchanged(fixture)


def test_command_xml_characters_arrive_unchanged(fixture):
    command = "echo 'a & < b' \"quoted\""
    result = run_install(fixture, command=command)
    assert result.returncode == 0, result.stderr
    data = plistlib.loads((fixture[3] / f"{LABELS[0]}.plist").read_bytes())
    assert data["EnvironmentVariables"]["ATELES_DAILY_REPORT_COMMAND"] == command
