#!/usr/bin/env python3
"""Run the configured daily report command and persist its outcome."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

MADRID = ZoneInfo("Europe/Madrid")
COMMAND_SETTING = "ATELES_DAILY_REPORT_COMMAND"
STATE_SETTING = "ATELES_DAILY_REPORT_STATE_DIR"
TIMEOUT_SECONDS = 480


def _alert(notify, day: str, message: str) -> None:
    if notify(message, priority="critical", handler="daily-report",
              dedupe_key=f"daily-report:trigger:{day}", retryable=True) is not True:
        raise RuntimeError(f"daily report alert not confirmed: {message}")


def trigger(environ, now: datetime, run_command, notify) -> bool:
    """Reserve today's run before invoking the command; an incomplete run stays visible."""
    day = now.astimezone(MADRID).date().isoformat()
    command = environ.get(COMMAND_SETTING, "").strip()
    if not command:
        _alert(notify, day, f"Daily report refused: {COMMAND_SETTING} is missing")
        return False
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        _alert(notify, day, f"Daily report refused: {COMMAND_SETTING} is invalid: {exc}")
        return False
    if not argv:
        _alert(notify, day, f"Daily report refused: {COMMAND_SETTING} is empty")
        return False
    state = environ.get(STATE_SETTING, "").strip()
    if not state:
        _alert(notify, day, f"Daily report refused: {STATE_SETTING} is missing")
        return False
    directory = Path(state).expanduser().resolve()
    marker = directory / f"delivery-{day}.marker"
    record_path = directory / f"run-{day}.json"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        record = {"started_at": now.astimezone(MADRID).isoformat(),
                  "ended_at": None, "exit_code": None,
                  "delivery_marker": str(marker)}
        with record_path.open("x", encoding="utf-8") as handle:
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        _alert(notify, day, "Daily report refused: today's run record already exists")
        return False
    except OSError as exc:
        _alert(notify, day, f"Daily report run record could not be written: {exc}")
        return False

    process_env = dict(environ)
    process_env["ATELES_DAILY_REPORT_DELIVERY_MARKER"] = str(marker)
    try:
        result = run_command(argv, env=process_env, timeout=TIMEOUT_SECONDS, check=False)
        exit_code = result.returncode
    except subprocess.TimeoutExpired:
        exit_code = 124
    except OSError:
        exit_code = 127
    record["ended_at"] = datetime.now(MADRID).isoformat()
    record["exit_code"] = exit_code
    temporary = record_path.with_suffix(".json.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, record_path)
    except OSError as exc:
        _alert(notify, day, f"Daily report completion record could not be written: {exc}")
        return False
    return exit_code == 0


def main() -> int:
    repo = Path(__file__).resolve().parents[2]
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    import lib.daemon_runtime  # noqa: F401,PLC0415
    from lib.notify import Notifier  # noqa: PLC0415

    notifier = Notifier()
    if not notifier.has_transport():
        raise RuntimeError("daily report alert transport unavailable")
    return 0 if trigger(os.environ, datetime.now(MADRID), subprocess.run, notifier.send) else 1


if __name__ == "__main__":
    raise SystemExit(main())
