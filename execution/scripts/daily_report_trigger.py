#!/usr/bin/env python3
"""Run the configured daily report command and persist its outcome.

Delivery contract: a run counts as delivered when its own marker file is there
at the one moment this script looks, right after the command has returned and
before the end time is taken. The marker's path is new for each run and is given
to that run's command only, so a marker found there was written for this run. A
process that the command left behind may still write it before that look; it
belongs to the same run, and that is accepted. Nothing written later counts.

The record's `delivered` is true (marker there), false (looked, no marker file)
or null (unknown: not looked yet, or the marker could not be inspected).

Every run that does not end with exit code 0 and a delivery alerts, after its
record is written, and makes this script end with an error.
"""

from __future__ import annotations

import os
import secrets
import shlex
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from execution.scripts.daily_report_folder import STATE_SETTING, UntrustedStateFolder, state_folder  # noqa: E402
from execution.scripts.daily_report_state import finish, reserve  # noqa: E402

MADRID = ZoneInfo("Europe/Madrid")
COMMAND_SETTING = "ATELES_DAILY_REPORT_COMMAND"
TIMEOUT_SECONDS = 480
DELIVERY = {True: "the delivery marker is there", False: "no delivery marker was found",
            None: "delivery is unknown, the marker could not be inspected"}


def _delivered(marker: Path) -> bool | None:
    try:
        return stat.S_ISREG(marker.lstat().st_mode)
    except FileNotFoundError:
        return False
    except OSError:
        return None


def send_alert(notify, day: str, message: str, environ, kind: str = "trigger") -> bool:
    """Whether the alert went out now. One of a kind goes out per day; the notifier holds back a repeat."""
    state = environ.get(STATE_SETTING, "").strip()
    home = environ.get("HOME", os.environ.get("HOME", ""))
    if home and state.startswith(home + os.sep):
        state = "~" + state[len(home):]
    message += (f". Run records: {state or '~/.local/state/ateles/daily-report'}; "
                "logs: ~/Library/Logs/ateles")
    return notify(message, priority="critical", handler="daily-report",
                  dedupe_key=f"daily-report:{kind}:{day}", retryable=True) is True


def _alert(notify, day: str, message: str, environ) -> None:
    if not send_alert(notify, day, message, environ):
        raise RuntimeError(f"daily report alert not confirmed: {message}")


def trigger(environ, now: datetime, run_command, notify, end_clock=None) -> bool:
    """Reserve today's run before invoking the command; an incomplete run stays visible."""
    day = now.astimezone(MADRID).date().isoformat()
    command = environ.get(COMMAND_SETTING, "").strip()
    if not command:
        _alert(notify, day, f"Daily report refused: {COMMAND_SETTING} is missing", environ)
        return False
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        _alert(notify, day, f"Daily report refused: {COMMAND_SETTING} is invalid: {exc}", environ)
        return False
    if not argv:
        _alert(notify, day, f"Daily report refused: {COMMAND_SETTING} is empty", environ)
        return False
    try:
        directory = state_folder(environ, create=True)
        # A path of its own for each run: a marker found there was written for this run.
        marker = directory / f"delivery-{day}-{secrets.token_hex(8)}.marker"
        record_path = directory / f"run-{day}.json"
        reserved = reserve(record_path, now.astimezone(MADRID).isoformat(), str(marker))
    except UntrustedStateFolder as exc:
        _alert(notify, day, f"Daily report refused: {exc}", environ)
        return False
    except FileExistsError:
        _alert(notify, day, "Daily report refused: today's run record already exists", environ)
        return False
    except (OSError, RuntimeError, ValueError):
        _alert(notify, day, "Daily report run record could not be written or located", environ)
        return False

    process_env = dict(environ)
    process_env["ATELES_DAILY_REPORT_DELIVERY_MARKER"] = str(marker)
    try:
        result = run_command(argv, env=process_env, timeout=TIMEOUT_SECONDS, check=False)
        exit_code = result.returncode
        ending = f"the command ended with exit code {exit_code}"
    except subprocess.TimeoutExpired:
        exit_code = 124
        ending = f"the command was stopped after {TIMEOUT_SECONDS} seconds"
    except (OSError, ValueError):
        exit_code = 127
        ending = "the command did not start"
    # The one look of the delivery contract (see the head of this file).
    delivered = _delivered(marker)
    ended_at = (end_clock() if end_clock else datetime.now(MADRID)).isoformat()
    try:
        finish(record_path, reserved, ended_at=ended_at, exit_code=exit_code, delivered=delivered)
    except (OSError, RuntimeError, ValueError):
        _alert(notify, day, "Daily report completion record could not be written", environ)
        return False
    if exit_code == 0 and delivered is True:
        return True
    _alert(notify, day, f"Daily report failed: {ending}; {DELIVERY[delivered]}", environ)
    return False


def main() -> int:
    import lib.daemon_runtime  # noqa: F401,PLC0415
    from lib.notify import Notifier  # noqa: PLC0415

    notifier = Notifier()
    if not notifier.has_transport():
        raise RuntimeError("daily report alert transport unavailable")
    return 0 if trigger(os.environ, datetime.now(MADRID), subprocess.run, notifier.send) else 1


if __name__ == "__main__":
    raise SystemExit(main())
