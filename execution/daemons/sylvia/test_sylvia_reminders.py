"""Sylvia only reads and reminds: no task and no calendar event is written, whatever the tasks look like."""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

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


@pytest.mark.parametrize("task, named", [
    (_task("odd", due_date="next week"), True), (_task("none", due_date=None), True),
    (_task("good"), False), (_task("ended", "done", due_date=None), False), (_task("agent", audience="agent", due_date=None), False),
])
def test_an_open_task_of_the_operator_without_a_readable_date_is_in_the_log(monkeypatch, task, named):
    lines = []
    monkeypatch.setattr(sylvia.log, "warning", lines.append)
    sylvia.collect_reminders([task])
    assert [task["entity_id"] in line for line in lines] == [True] * named


class Neotoma:
    """Answers the one question that Sylvia asks, and keeps every request."""

    def __init__(self, tasks):
        self.tasks, self.asked = tasks, []
        self.answer = lambda: {"entities": self.tasks, "total": len(self.tasks)}

    def __call__(self, method, path, body=None, **_options):
        self.asked.append((method, path, body))
        return self.answer()


@pytest.fixture
def run(monkeypatch, tmp_path):
    """The whole daemon on these tasks, without a network, a message or another program."""
    # Finished tasks whose date has passed are the ones that were reopened before.
    neotoma = Neotoma([_task("finished", "done", -7), _task("finished today", "completed", 0),
                       _task("open", days=1), _task("open and late", days=-3)])
    sent = []

    def no_program(*command, **_kwargs):
        raise AssertionError(f"Sylvia started a program: {command}")

    monkeypatch.setattr(sylvia.subprocess, "run", no_program)
    monkeypatch.setattr(sylvia.neotoma_io, "request", neotoma)
    monkeypatch.setattr(sylvia, "_telegram_send", sent.append)
    monkeypatch.setattr(sylvia, "STATE_FILE", tmp_path / "last_run")
    monkeypatch.setattr(checkout_identity, "enforce_deploy_checkout", lambda *_a, **_k: None)
    return neotoma, sent


def test_a_whole_run_reads_once_and_writes_nothing(run):
    neotoma, sent = run
    sylvia.main()
    assert neotoma.asked == [("POST", "/entities/query", {
        "entity_type": "task", "snapshot_filters": {"recurrence": {"op": "gt", "value": ""}},
        "include_snapshots": True, "limit": 500})]
    assert len(sent) == 1
    assert "*open* due tomorrow" in sent[0]
    assert "finished" not in sent[0]


def test_an_audience_beside_the_declared_fields_counts(run):
    neotoma, sent = run
    task = _task("beside")
    del task["snapshot"]["audience"]
    neotoma.tasks = [{**task, "raw_fragments": {"audience": "human"}}]
    sylvia.main()
    assert "*beside* due tomorrow" in sent[0]


def test_a_second_run_on_the_same_day_does_nothing(run):
    neotoma, sent = run
    sylvia.main()
    sylvia.main()
    assert (len(neotoma.asked), len(sent)) == (1, 1)


def test_nothing_due_is_a_good_run_without_a_message(run):
    neotoma, sent = run
    neotoma.tasks = []
    sylvia.main()
    assert sent == [] and sylvia._already_ran_today()


@pytest.mark.parametrize("answer", [
    None, [], {}, {"total": 0}, {"entities": None, "total": 0}, {"entities": []}, {"entities": [_task("a")], "total": 2},
    {"entities": [_task("a")], "total": 0}, {"entities": ["a"], "total": 1}, {"entities": [], "total": 0, "error": "down"},
])
def test_an_incomplete_answer_is_a_failed_run_and_not_nothing_due(run, answer):
    neotoma, sent = run
    neotoma.answer = lambda: answer
    with pytest.raises(RuntimeError, match="complete list of recurring tasks"):
        sylvia.main()
    assert sent == [] and not sylvia._already_ran_today()


def _without(*names):
    task = _task("damaged")
    return {**task, "snapshot": {k: v for k, v in task["snapshot"].items() if k not in names}}


@pytest.mark.parametrize("task", [
    {}, {"entity_id": "ent_damaged"}, {**_task("damaged"), "entity_id": None}, {**_task("damaged"), "snapshot": {}},
    {**_task("damaged"), "snapshot": None}, {**_task("damaged"), "snapshot": "cut off"}, _without("title"), _without("status"),
    _without("recurrence"), _task("damaged", " "), _task("damaged", recurrence=["weekly"]), _task("open"),
])
def test_malformed_recurring_entity_fails_run(run, task):
    """Also next to a good task, and the last one is the good task a second time."""
    neotoma, sent = run
    neotoma.tasks = [_task("open"), task]
    with pytest.raises(RuntimeError, match="complete list of recurring tasks"):
        sylvia.main()
    assert sent == [] and not sylvia._already_ran_today()


def test_a_task_without_a_date_or_an_audience_is_not_damaged(run):
    neotoma, sent = run
    neotoma.tasks = [{**_without("due_date", "audience"), "entity_id": "ent_bare"}, _task("open")]
    sylvia.main()
    assert len(sent) == 1 and "*open* due tomorrow" in sent[0]


def test_after_a_failed_read_the_next_start_tries_again(run):
    neotoma, sent = run
    good = neotoma.answer

    def down():
        raise OSError("no connection")

    neotoma.answer = down
    with pytest.raises(OSError):
        sylvia.main()
    assert sent == [] and not sylvia._already_ran_today()
    neotoma.answer = good
    sylvia.main()
    assert len(sent) == 1
