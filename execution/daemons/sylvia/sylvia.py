#!/usr/bin/env python3
"""
Sylvia — reminders for recurring tasks
Named after Sylvia (warblers) — tireless, methodical, foraging daily without missing a cycle.

Runs once daily via launchd StartCalendarInterval. It reads the tasks that carry
a `recurrence` rule and reminds the operator of those of theirs that are due soon.
It sends nothing unless SYLVIA_SEND_REMINDERS is 1: a reminder holds task titles,
and the operator decides whether they may go out.

It writes nothing: not to Neotoma, not to a calendar. A finished recurring task
stays finished. The next one is a new task, made when the current one is
completed (docs/foundation/work_model.md, "A recurring task is one live instance,
and its completion creates the next"), so moving the date of the old one here
would make a second live task.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

# ---------------------------------------------------------------------------
# Bootstrap: load env from ~/.config/neotoma/.env before anything else.
# (launchd does not source shell profiles)
# ---------------------------------------------------------------------------

_NEOTOMA_ENV_FILE = Path.home() / ".config" / "neotoma" / ".env"
if _NEOTOMA_ENV_FILE.exists():
    for _line in _NEOTOMA_ENV_FILE.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

# ---------------------------------------------------------------------------
# lib/notify integration
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from execution.scripts.metrics import neotoma_io
from lib.daemon_runtime.logging_setup import configure_daemon_logging
from lib.recurring_tasks import RecurringTask, due_soon, recurring_tasks

try:
    from lib.notify import Notifier

    _notifier: Notifier | None = Notifier.from_neotoma()
except Exception:
    _notifier = None


def _notify(message: str, priority: str = "info") -> None:
    if _notifier is None:
        return
    try:
        from lib.notify import Priority

        p = getattr(Priority, priority.upper(), Priority.INFO)
        _notifier.send(message, priority=p, handler="sylvia")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Constants / paths
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
LOG_DIR = Path.home() / "Library" / "Logs" / "ateles"
LOG_FILE = LOG_DIR / "sylvia.log"
STATE_FILE = Path(__file__).parent / ".sylvia_last_run"

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_TOPIC_SYLVIA = os.environ.get("TELEGRAM_TOPIC_SYLVIA", "") or os.environ.get(
    "TELEGRAM_TOPIC_TASKS", ""
)

# Off unless it is exactly 1. Off means that nothing goes to Telegram, a failure alert included.
SEND_REMINDERS = os.environ.get("SYLVIA_SEND_REMINDERS", "") == "1"

# How many days ahead to check for upcoming due dates when sending reminders.
REMINDER_LOOKAHEAD_DAYS = int(os.environ.get("SYLVIA_REMINDER_LOOKAHEAD_DAYS", "2"))

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOG_DIR.mkdir(parents=True, exist_ok=True)


# Rotating + repeat-suppressing (lib/daemon_runtime/logging_setup.py):
# unbounded retry logging filled a 926 GB disk on 2026-08-18.
log = configure_daemon_logging("sylvia", also_stdout=True)

# ---------------------------------------------------------------------------
# Idempotency guard
# ---------------------------------------------------------------------------


def _already_ran_today() -> bool:
    if STATE_FILE.exists():
        return STATE_FILE.read_text().strip() == date.today().isoformat()
    return False


def _mark_ran_today() -> None:
    STATE_FILE.write_text(date.today().isoformat())


# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------


def _telegram_send(text: str) -> bool:
    """
    Send a message and say whether it went out.

    As plain text: a title can hold signs that Telegram would take for markup,
    and it refuses a message whose markup does not add up.

    With one program and one try: a program that fails or runs out of time can
    have sent the message already, and a second one would send it again.
    """
    if not SEND_REMINDERS:
        log.info("Nothing sent to Telegram: SYLVIA_SEND_REMINDERS is not 1")
        return False
    node = shutil.which("node")
    send_script = PROJECT_ROOT / "execution" / "lib" / "telegram" / "send.mjs"
    telegram_cmd = shutil.which("telegram-send")
    if node and send_script.exists() and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        topic = ["--topic", TELEGRAM_TOPIC_SYLVIA] if TELEGRAM_TOPIC_SYLVIA else []
        command = [node, str(send_script), "--plain", "--text", text, *topic]
    elif telegram_cmd:
        command = [telegram_cmd, text]
    else:
        log.warning("No program is set up to send Telegram messages")
        return False

    try:
        code = subprocess.run(command, timeout=15, capture_output=True, env=os.environ).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        code = type(exc).__name__  # its text would hold the whole message
    if code != 0:
        log.warning(f"Telegram message not confirmed by {Path(command[0]).name}: {code}")
    return code == 0


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------


def collect_reminders(tasks: list[RecurringTask]) -> list[str]:
    """One line for each open task of the operator that is due soon. The ones that cannot be judged go to the log."""
    today = date.today()
    soon, unclear = due_soon(tasks, today, REMINDER_LOOKAHEAD_DAYS)
    for task_id, field in unclear:
        log.warning(f"No reminder possible without a readable {field}: {task_id}")
    when = {0: "today", 1: "tomorrow"}
    return [
        f"📌 {task.title} due {when.get((due - today).days, f'in {(due - today).days} days ({due})')}"
        for due, task in soon
    ]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    from lib.daemon_runtime.checkout_identity import enforce_deploy_checkout

    enforce_deploy_checkout(
        "sylvia",
        Path(__file__).resolve(),
        why="Its reminders go to the operator.",
        plist_label="com.ateles.sylvia",
    )

    log.info("Sylvia starting.")

    if _already_ran_today():
        log.info("Already ran today — exiting.")
        return

    # A read or a message that fails ends the run, and the day does not count as done.
    tasks = recurring_tasks(neotoma_io.request)
    log.info(f"Neotoma: {len(tasks)} tasks with recurrence")
    reminders = collect_reminders(tasks)
    if reminders and not SEND_REMINDERS:
        # The day does not count as done, so a start after switching it on still reminds.
        log.info(f"{len(reminders)} reminder(s) due, none sent: SYLVIA_SEND_REMINDERS is not 1")
        return
    if reminders:
        msg = "\n".join(
            ["🗓️ Sylvia — upcoming tasks requiring your attention:", ""] + reminders
        )
        if not _telegram_send(msg):
            raise RuntimeError(f"{len(reminders)} reminder(s) not confirmed as sent")
        log.info(f"Sent {len(reminders)} reminder(s) via Telegram")
    else:
        log.info("No human-audience reminders to send today")

    _mark_ran_today()
    log.info("Sylvia run complete.")


def run() -> int:
    """One start of the daemon. Returns its exit code; a failed run sends an alert."""
    _notify("sylvia started", priority="info")
    try:
        main()
    except Exception as exc:
        log.exception(f"Sylvia fatal error: {exc}")
        _notify(f"sylvia fatal error: {exc}", priority="blocker")
        _telegram_send(f"🔴 Sylvia fatal error: {exc}")
        return 1
    _notify("sylvia run complete", priority="info")
    return 0


if __name__ == "__main__":
    sys.exit(run())
