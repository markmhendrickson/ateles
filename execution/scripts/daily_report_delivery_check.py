#!/usr/bin/env python3
"""Check that today's daily report ran and was delivered; alert if not.

It runs some minutes after the trigger and sees what the trigger cannot report
itself: that it never started, or did not live to finish its record.

It trusts nothing but today's record, in a folder and a file that no other user
can write. Anything short of a finished run with exit code 0 and a delivery is a
failure: no record, an unfinished, damaged or untrusted one, or times that do
not fit today.

The trigger alerts on every failed run that it finished. For those this check
sends its alert under the trigger's name for the day, so the notifier lets it
out only if the trigger's did not go out. Its own name is for the rest.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from execution.scripts.daily_report_folder import UntrustedStateFolder, state_folder  # noqa: E402
from execution.scripts.daily_report_state import RecordError, read  # noqa: E402
from execution.scripts.daily_report_trigger import DELIVERY, MADRID, send_alert  # noqa: E402


def _problem(environ, day: str, now: datetime) -> tuple[str, str] | None:
    """What is wrong with today's run and under which name to report it, or None."""
    try:
        record = read(state_folder(environ) / f"run-{day}.json")
        started = datetime.fromisoformat(record["started_at"])
        if started.astimezone(MADRID).date().isoformat() != day or started > now:
            return "the run record does not start today before this check", "delivery"
        if record["ended_at"] is None:
            return f"the run that started at {started.astimezone(MADRID):%H:%M} has not finished", "delivery"
        outcome = f"the run ended with exit code {record['exit_code']}; {DELIVERY[record['delivered']]}"
        if not started <= datetime.fromisoformat(record["ended_at"]) <= now:
            return f"{outcome}, but its end time lies before its start or after this check", "delivery"
        if record["exit_code"] != 0 or record["delivered"] is not True:
            return outcome, "trigger"
    except (UntrustedStateFolder, RecordError) as exc:
        return str(exc), "delivery"
    except OverflowError:
        return "the run record holds a time that no calendar has", "delivery"
    return None


def check(environ, now: datetime, notify) -> bool:
    day = now.astimezone(MADRID).date().isoformat()
    problem = _problem(environ, day, now)
    if problem is None:
        return True
    text, kind = problem
    message = f"Daily report check failed for {day}: {text}"
    if not send_alert(notify, day, message, environ, kind):
        print(f"No alert went out now, it was sent before or could not be delivered. {message}", file=sys.stderr)
    return False


def main() -> int:
    import lib.daemon_runtime  # noqa: F401,PLC0415
    from lib.notify import Notifier  # noqa: PLC0415

    notifier = Notifier()
    if not notifier.has_transport():
        raise RuntimeError("daily report alert transport unavailable")
    return 0 if check(os.environ, datetime.now(MADRID), notifier.send) else 1


if __name__ == "__main__":
    raise SystemExit(main())
