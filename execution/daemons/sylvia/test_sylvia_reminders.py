"""Sylvia only reads and reminds: no task and no calendar event is written, whatever the tasks look like."""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import sylvia  # noqa: E402
from lib.daemon_runtime import checkout_identity  # noqa: E402

TODAY = date.today()


def _task(name, status="pending", days=1, **fields):
    due = (TODAY + timedelta(days=days)).isoformat()
    return {"entity_id": f"ent_{name}",
            "snapshot": {"title": name, "status": status, "due_date": due,
                         "recurrence": "weekly", "audience": "human", **fields}}


@pytest.mark.parametrize("days, when", [(0, "today"), (1, "tomorrow"), (2, "in 2 days")])
def test_open_task_of_the_operator_is_reminded(days, when):
    (line,) = sylvia.collect_reminders([_task("Water the plants", days=days)])
    assert line.startswith(f"📌 *Water the plants* due {when}")


@pytest.mark.parametrize("task", [
    _task("late", days=-1), _task("far", days=30), _task("no date", due_date=None),
    _task("odd date", due_date="next week"), _task("an agent's", audience="agent"),
    _task("no audience", audience=None), _task("parked", " Backlog "),
    *(_task("ended", status) for status in ("done", "Completed", "superseded", "declined")),
])
def test_no_reminder(task):
    assert sylvia.collect_reminders([task]) == []


@pytest.fixture
def commands(monkeypatch, tmp_path):
    """Run the whole daemon on these tasks; every command that it starts is kept."""
    started, sent = [], []
    # Finished tasks whose date has passed are the ones that were reopened before.
    tasks = [_task("finished", "done", -7), _task("finished today", "completed", 0),
             _task("open", days=1), _task("open and late", days=-3)]

    def run(command, **_kwargs):
        started.append(command)
        page = tasks if command[command.index("--offset") + 1] == "0" else []
        return SimpleNamespace(returncode=0, stdout=json.dumps({"entities": page}), stderr="")

    monkeypatch.setattr(sylvia.subprocess, "run", run)
    monkeypatch.setattr(sylvia, "_telegram_send", sent.append)
    monkeypatch.setattr(sylvia, "STATE_FILE", tmp_path / "last_run")
    monkeypatch.setattr(checkout_identity, "enforce_deploy_checkout", lambda *_a, **_k: None)
    return started, sent


def test_a_whole_run_reads_tasks_and_writes_nothing(commands):
    started, sent = commands
    sylvia.main()
    assert started
    for command in started:
        assert command[1:7] == ["--offline", "--json", "entities", "list", "--entity-type", "task"], command
    assert len(sent) == 1
    assert "*open* due tomorrow" in sent[0]
    assert "finished" not in sent[0]


def test_a_second_run_on_the_same_day_does_nothing(commands):
    started, sent = commands
    sylvia.main()
    first = len(started)
    sylvia.main()
    assert (len(started), len(sent)) == (first, 1)
