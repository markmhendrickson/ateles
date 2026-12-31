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

import json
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

NEOTOMA_BEARER_TOKEN = os.environ.get("NEOTOMA_BEARER_TOKEN", "")
NEOTOMA_BASE_URL = os.environ.get(
    "NEOTOMA_BASE_URL", "https://neotoma.markmhendrickson.com"
)
NEOTOMA_CMD = shutil.which("neotoma") or "neotoma"
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_TOPIC_SYLVIA = os.environ.get("TELEGRAM_TOPIC_SYLVIA", "") or os.environ.get(
    "TELEGRAM_TOPIC_TASKS", ""
)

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


def _telegram_send(text: str) -> None:
    node = shutil.which("node")
    send_script = PROJECT_ROOT / "execution" / "lib" / "telegram" / "send.mjs"
    if node and send_script.exists():
        try:
            args = [node, str(send_script), "--text", text]
            if TELEGRAM_TOPIC_SYLVIA:
                args += ["--thread-id", TELEGRAM_TOPIC_SYLVIA]
            subprocess.run(args, timeout=15, capture_output=True, env=os.environ)
            return
        except Exception as exc:
            log.warning(f"send.mjs failed: {exc}, trying fallback")

    telegram_cmd = shutil.which("telegram-send")
    if telegram_cmd:
        try:
            subprocess.run(
                [telegram_cmd, text], timeout=15, capture_output=True, env=os.environ
            )
        except Exception as exc:
            log.warning(f"telegram-send fallback failed: {exc}")


# ---------------------------------------------------------------------------
# Neotoma reads (via local neotoma CLI, production env)
# ---------------------------------------------------------------------------


def _neotoma_cli(*args: str) -> dict | list:
    """Run a reading neotoma CLI command and return parsed JSON output."""
    cmd = [NEOTOMA_CMD, "--offline", "--json"] + list(args)
    env = {**os.environ, "NEOTOMA_ENV": "production"}
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    output = result.stdout.strip()
    if result.returncode != 0:
        raise RuntimeError(
            f"neotoma CLI failed ({result.returncode}): {result.stderr.strip()[:300]}"
        )
    parsed = json.loads(output)
    if isinstance(parsed, dict) and parsed.get("error"):
        raise RuntimeError(f"neotoma CLI error: {parsed['error']}")
    return parsed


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


def _list_tasks_page(limit: int, offset: int) -> list[dict]:
    data = _neotoma_cli(
        "entities",
        "list",
        "--entity-type",
        "task",
        "--limit",
        str(limit),
        "--offset",
        str(offset),
    )
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get("entities") or data.get("items") or data.get("data") or []
    return []


def fetch_recurring_tasks() -> list[dict]:
    """
    Return all Neotoma tasks with a recurrence field set.

    There is no server-side field filter for `recurrence`, and the default
    task ordering buries the (few) recurring tasks among ~18k one-off tasks,
    so we page through the full task list once per daily run. A hard page cap
    bounds the work; if it is ever hit we log loudly rather than silently
    truncating coverage.
    """
    PAGE = 500
    MAX_PAGES = 80  # 40k tasks ceiling — well above current ~18k
    recurring: list[dict] = []
    scanned = 0
    try:
        for page in range(MAX_PAGES):
            items = _list_tasks_page(PAGE, page * PAGE)
            if not items:
                break
            scanned += len(items)
            recurring.extend(t for t in items if _task_fields(t).get("recurrence"))
            if len(items) < PAGE:
                break
        else:
            log.warning(
                f"fetch_recurring_tasks hit MAX_PAGES={MAX_PAGES} cap; "
                "some tasks may not have been scanned — raise the cap."
            )
        log.info(
            f"Neotoma: {scanned} tasks scanned, {len(recurring)} with recurrence"
        )
        return recurring
    except Exception as exc:
        log.warning(f"Neotoma task fetch failed after {scanned} scanned: {exc}")
        return recurring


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
        title = str(fields.get("title") or fields.get("name") or "(unnamed)")
        due_str = str(fields.get("due_date") or "")[:10]
        status = str(fields.get("status") or "")
        audience = str(fields.get("audience") or "agent").lower()

        # Finished tasks are left as they are; backlog tasks are parked by planning.
        if is_terminal(status) or is_backlog(status) or audience != "human":
            continue
        try:
            due_date = date.fromisoformat(due_str)
        except ValueError:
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
            reminders.append(f"📌 *{title}* due {when}")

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
    _mark_ran_today()

    reminders = collect_reminders(fetch_recurring_tasks())

    if reminders:
        msg = "\n".join(
            ["🗓️ *Sylvia* — upcoming tasks requiring your attention:", ""] + reminders
        )
        _telegram_send(msg)
        log.info(f"Sent {len(reminders)} reminder(s) via Telegram")
    else:
        log.info("No human-audience reminders to send today")

    log.info("Sylvia run complete.")


if __name__ == "__main__":
    _notify("sylvia started", priority="info")
    try:
        main()
        _notify("sylvia run complete", priority="info")
    except Exception as exc:
        log.exception(f"Sylvia fatal error: {exc}")
        _notify(f"sylvia fatal error: {exc}", priority="blocker")
        try:
            _telegram_send(f"🔴 Sylvia fatal error: {exc}")
        except Exception:
            pass
        sys.exit(1)
