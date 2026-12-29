#!/usr/bin/env python3
"""Verify the daily report completed and its delivery marker was written."""

from __future__ import annotations

import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

MADRID = ZoneInfo("Europe/Madrid")
STATE_SETTING = "ATELES_DAILY_REPORT_STATE_DIR"


class RelativeStateFolder(ValueError):
    """The configured state folder did not expand to an absolute path."""


def _unix_ns(value: datetime) -> int:
    delta = value.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000


def check(environ, now: datetime, notify) -> bool:
    day = now.astimezone(MADRID).date().isoformat()
    state = environ.get(STATE_SETTING, "").strip()
    failure = None
    if not state:
        failure = f"run record unavailable: {STATE_SETTING} is missing"
    else:
        try:
            directory = Path(state).expanduser()
            if not directory.is_absolute():
                raise RelativeStateFolder
            directory = directory.resolve()
            record_path = directory / f"run-{day}.json"
            expected_marker = directory / f"delivery-{day}.marker"
            if not stat.S_ISREG(record_path.lstat().st_mode):
                failure = "run record is not a regular file"
            else:
                record = json.loads(record_path.read_text(encoding="utf-8"))
            if failure is not None:
                pass
            elif not isinstance(record, dict) or record.get("started_at") is None:
                failure = "run record is invalid"
            elif record.get("ended_at") is None:
                failure = "run did not finish"
            else:
                start_text, end_text = record["started_at"], record["ended_at"]
                if not isinstance(start_text, str) or not isinstance(end_text, str):
                    failure = "run record has an unreadable time"
                else:
                    try:
                        started = datetime.fromisoformat(start_text)
                        ended = datetime.fromisoformat(end_text)
                    except ValueError:
                        failure = "run record has an unreadable time"
                    else:
                        if started.utcoffset() is None or ended.utcoffset() is None:
                            failure = "run record has an unreadable time"
            if failure is not None:
                pass
            elif started.astimezone(MADRID).date().isoformat() != day or ended.astimezone(MADRID).date().isoformat() != day:
                failure = "run record is from another day"
            elif started.astimezone(timezone.utc) > ended.astimezone(timezone.utc):
                failure = "run record times are out of order"
            elif ended.astimezone(timezone.utc) > now.astimezone(timezone.utc):
                failure = "run record ends after the check"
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
            else:
                try:
                    marker_stat = expected_marker.lstat()
                except FileNotFoundError:
                    failure = "delivery marker is missing"
                else:
                    if not stat.S_ISREG(marker_stat.st_mode):
                        failure = "delivery marker is not a regular file"
                    elif marker_stat.st_mtime_ns < _unix_ns(started):
                        failure = "delivery marker is older than the run"
                    elif marker_stat.st_mtime_ns > _unix_ns(now):
                        failure = "delivery marker is from the future"
        except RelativeStateFolder:
            failure = f"run record unavailable: {STATE_SETTING} is not an absolute path"
        except (OSError, RuntimeError, ValueError, TypeError, OverflowError):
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
