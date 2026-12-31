#!/usr/bin/env python3
"""
Sylvia — reminders for recurring tasks
Named after Sylvia (warblers) — tireless, methodical, foraging daily without missing a cycle.

Runs once daily via launchd StartCalendarInterval. It reads the tasks that carry
a `recurrence` rule and reminds the operator of those of theirs that are due soon.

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
from datetime import date, timedelta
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
from lib.daemon_runtime.task_lifecycle import is_backlog, is_terminal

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

# The most tasks that Neotoma returns with their fields in one answer.
MAX_TASKS = 500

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
    """
    commands = []
    node = shutil.which("node")
    send_script = PROJECT_ROOT / "execution" / "lib" / "telegram" / "send.mjs"
    if node and send_script.exists():
        topic = ["--topic", TELEGRAM_TOPIC_SYLVIA] if TELEGRAM_TOPIC_SYLVIA else []
        commands.append([node, str(send_script), "--plain", "--text", text, *topic])
    telegram_cmd = shutil.which("telegram-send")
    if telegram_cmd:
        commands.append([telegram_cmd, text])

    for command in commands:
        try:
            code = subprocess.run(command, timeout=15, capture_output=True, env=os.environ).returncode
        except (OSError, subprocess.SubprocessError) as exc:
            code = type(exc).__name__  # its text would hold the whole message
        if code == 0:
            return True
        log.warning(f"Telegram message not sent by {Path(command[0]).name}: {code}")
    return False


# ---------------------------------------------------------------------------
# Neotoma reads
# ---------------------------------------------------------------------------


def _task_fields(task: dict) -> dict:
    """
    Flatten a task entity's fields across the shapes the Neotoma API returns.

    The list endpoint nests computed fields directly under `snapshot` and puts
    non-schema fields (e.g. `audience`) under `raw_fragments`. The MCP/store
    response nests them one level deeper under `snapshot.snapshot`. We merge all
    of these so callers see a single flat dict regardless of source shape.
    """
    snap = task.get("snapshot")
    if isinstance(snap, dict):
        # MCP shape: snapshot.snapshot holds the fields; list shape: snapshot does.
        inner = snap.get("snapshot") if isinstance(snap.get("snapshot"), dict) else None
        fields = dict(inner) if inner else {
            k: v
            for k, v in snap.items()
            if k not in ("entity_id", "entity_type", "schema_version", "computed_at",
                         "observation_count", "last_observation_at", "provenance",
                         "user_id", "canonical_name")
        }
    else:
        fields = dict(task.get("fields") or task)

    raw = task.get("raw_fragments")
    if isinstance(raw, dict):
        inner_raw = raw.get("snapshot") if isinstance(raw.get("snapshot"), dict) else raw
        for k, v in inner_raw.items():
            fields.setdefault(k, v)
    return fields


def _is_whole(task: object) -> bool:
    """
    Whether this record holds what every recurring task has.

    A due date or an audience is not part of that: many tasks rightly have none.
    """
    if not isinstance(task, dict):
        return False
    fields = _task_fields(task)
    needed = (task.get("entity_id"), fields.get("title"), fields.get("status"), fields.get("recurrence"))
    return all(isinstance(value, str) and value.strip() for value in needed)


def fetch_recurring_tasks() -> list[dict]:
    """
    Return all Neotoma tasks with a recurrence, or raise.

    One request: a filtered list has no cursor, and reading it by offset can lose
    a row when another session writes in between. An answer that does not hold as
    many different tasks as Neotoma counts, or holds a damaged one, is an error,
    never a shorter list.
    """
    answer = neotoma_io.request("POST", "/entities/query", {
        "entity_type": "task",
        "snapshot_filters": {"recurrence": {"op": "gt", "value": ""}},
        "include_snapshots": True,
        "limit": MAX_TASKS,
    })
    tasks, total = (answer.get("entities"), answer.get("total")) if isinstance(answer, dict) and "error" not in answer else (None, None)
    if (
        not isinstance(tasks, list)
        or not all(_is_whole(task) for task in tasks)
        or type(total) is not int  # in Python, true is equal to 1
        or total != len(tasks)
        or len({task["entity_id"] for task in tasks}) != len(tasks)
    ):
        raise RuntimeError("Neotoma did not return the complete list of recurring tasks")
    log.info(f"Neotoma: {len(tasks)} tasks with recurrence")
    return tasks


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------


def collect_reminders(tasks: list[dict]) -> list[str]:
    """One line for each open task of the operator that is due soon."""
    today = date.today()
    lookahead = today + timedelta(days=REMINDER_LOOKAHEAD_DAYS)
    reminders: list[str] = []

    for task in tasks:
        fields = _task_fields(task)
        title = str(fields.get("title"))
        due_str = str(fields.get("due_date") or "")[:10]
        status = str(fields.get("status") or "")
        audience = str(fields.get("audience") or "agent").lower()

        # Finished tasks are left as they are; backlog tasks are parked by planning.
        if is_terminal(status) or is_backlog(status) or audience != "human":
            continue
        try:
            due_date = date.fromisoformat(due_str)
        except ValueError:
            log.warning(f"No reminder possible without a readable due date: {task.get('entity_id')}")
            continue
        if today <= due_date <= lookahead:
            days_left = (due_date - today).days
            when = (
                "today"
                if days_left == 0
                else "tomorrow"
                if days_left == 1
                else f"in {days_left} days ({due_str})"
            )
            reminders.append(f"📌 {title} due {when}")

    return reminders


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
    reminders = collect_reminders(fetch_recurring_tasks())
    if reminders:
        msg = "\n".join(
            ["🗓️ Sylvia — upcoming tasks requiring your attention:", ""] + reminders
        )
        if not _telegram_send(msg):
            raise RuntimeError(f"{len(reminders)} reminder(s) could not be sent")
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
