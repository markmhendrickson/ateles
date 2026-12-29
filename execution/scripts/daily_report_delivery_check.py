#!/usr/bin/env python3
"""Verify the daily report completed and its delivery marker was written."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

MADRID = ZoneInfo("Europe/Madrid")
STATE_SETTING = "ATELES_DAILY_REPORT_STATE_DIR"


def check(environ, now: datetime, notify) -> bool:
    day = now.astimezone(MADRID).date().isoformat()
    state = environ.get(STATE_SETTING, "").strip()
    failure = None
    if not state:
        failure = f"run record unavailable: {STATE_SETTING} is missing"
    else:
        try:
            directory = Path(state).expanduser().resolve()
            record_path = directory / f"run-{day}.json"
            expected_marker = directory / f"delivery-{day}.marker"
            record = json.loads(record_path.read_text(encoding="utf-8"))
            if not isinstance(record, dict) or not record.get("started_at"):
                failure = "run record is invalid"
            elif not record.get("ended_at"):
                failure = "run did not finish"
            elif type(record.get("exit_code")) is not int:
                failure = "run record has an invalid exit code"
            elif record["exit_code"] == 124:
                failure = "run timed out (exit code 124)"
            elif record["exit_code"] == 127:
                failure = "command did not start (exit code 127)"
            elif record["exit_code"] != 0:
                failure = f"run ended with exit code {record['exit_code']}"
            elif record.get("delivery_marker") != str(expected_marker):
                failure = "run record has an invalid delivery marker path"
            elif not expected_marker.is_file():
                failure = "delivery marker is missing"
        except (OSError, RuntimeError, ValueError, UnicodeError):
            failure = "run record is missing or unreadable"
    if failure is None:
        return True
    home = environ.get("HOME", os.environ.get("HOME", ""))
    if home and state.startswith(home + os.sep):
        state = "~" + state[len(home):]
    message = (f"Daily report delivery check failed for {day}: {failure}. "
               f"Run records: {state or '~/.local/state/ateles/daily-report'}; "
               "logs: ~/Library/Logs/ateles")
    if notify(message, priority="critical", handler="daily-report",
              dedupe_key=f"daily-report:delivery:{day}", retryable=True) is not True:
        raise RuntimeError(f"daily report alert not confirmed: {message}")
    return False


def main() -> int:
    repo = Path(__file__).resolve().parents[2]
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    import lib.daemon_runtime  # noqa: F401,PLC0415
    from lib.notify import Notifier  # noqa: PLC0415

    notifier = Notifier()
    if not notifier.has_transport():
        raise RuntimeError("daily report alert transport unavailable")
    return 0 if check(os.environ, datetime.now(MADRID), notifier.send) else 1


if __name__ == "__main__":
    raise SystemExit(main())
