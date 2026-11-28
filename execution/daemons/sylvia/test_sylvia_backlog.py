"""Sylvia writes no calendar event and sends no reminder for a backlog task."""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import sylvia  # noqa: E402


def _task(entity_id, status, due):
    return {"entity_id": entity_id,
            "snapshot": {"title": f"Synthetic {entity_id}", "status": status,
                         "due_date": due, "recurrence": "weekly",
                         "audience": "human"}}


def _process(tasks):
    calendar: list = []
    corrections: list = []
    with (
        patch.object(sylvia, "create_calendar_event",
                     lambda title, due: calendar.append(title)),
        patch.object(sylvia, "_neotoma_correct",
                     lambda *a, **k: corrections.append(a)),
    ):
        reminders = sylvia.process_recurring_tasks(tasks, [])
    return calendar, reminders, corrections


def test_recurring_backlog_task_gets_no_calendar_event_or_reminder():
    due = (date.today() + timedelta(days=1)).isoformat()
    calendar, reminders, corrections = _process(
        [_task("ent_b", " Backlog ", due), _task("ent_p", "pending", due)])
    assert calendar == ["Synthetic ent_p"]
    assert reminders == ["📌 *Synthetic ent_p* due tomorrow"]
    assert corrections == []


def test_backlog_task_still_matches_its_calendar_event_on_import():
    """Skipping a parked task must not make its event look unmatched."""
    due = (date.today() + timedelta(days=1)).isoformat()
    event = {"summary": "Synthetic ent_b", "start": {"date": due}}
    created: list = []
    with patch.object(sylvia, "_neotoma_create_task", created.append):
        assert sylvia.import_calendar_tasks([event], [_task("ent_b", "backlog", due)]) == 0
    assert created == []
