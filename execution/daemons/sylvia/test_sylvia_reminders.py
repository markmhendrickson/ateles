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
from lib.recurring_tasks import IncompleteRead, recurring_tasks  # noqa: E402

TODAY = date.today()


def _task(task, status="pending", days=1, **fields):
    due = (TODAY + timedelta(days=days)).isoformat()
    return {"entity_id": "ent_" + task.lower().replace(" ", "_"),
            "snapshot": {"title": task, "status": status, "due_date": due,
                         "recurrence": "weekly", "audience": "human", **fields}}


def test_a_reminder_says_when_the_task_is_due_and_the_soonest_comes_first():
    tasks = recurring_tasks(Neotoma([_task("Third", days=2), _task("First", days=0), _task("Second", days=1), _task("Far", days=3)]))
    assert sylvia.collect_reminders(tasks) == [
        "📌 First due today", "📌 Second due tomorrow", f"📌 Third due in 2 days ({TODAY + timedelta(days=2)})"]


class Neotoma:
    """Answers the one question that Sylvia asks, and keeps every request."""

    def __init__(self, tasks):
        self.tasks, self.asked, self.notices = tasks, [], []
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
    sent, notices = [], neotoma.notices

    def no_program(*command, **_kwargs):
        raise AssertionError(f"Sylvia started a program: {command}")

    monkeypatch.setattr(sylvia.subprocess, "run", no_program)
    monkeypatch.setattr(sylvia.neotoma_io, "request", neotoma)
    monkeypatch.setattr(sylvia, "_telegram_send", lambda text: sent.append(text) or True)
    monkeypatch.setattr(sylvia, "_notify", lambda message, priority: notices.append((priority, message)))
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
    assert "open due tomorrow" in sent[0]
    assert "finished" not in sent[0]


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


@pytest.mark.parametrize("answer", [None, {"entities": [], "total": 1}, {"entities": [{}], "total": 1}, {"entities": [_task("a"), _task("a")], "total": 2}])
def test_an_incomplete_or_damaged_answer_is_a_failed_run_and_not_nothing_due(run, answer):
    neotoma, sent = run
    neotoma.answer = lambda: answer
    with pytest.raises(IncompleteRead):
        sylvia.main()
    assert sent == [] and not sylvia._already_ran_today()


def test_a_task_that_cannot_be_judged_is_in_the_log_and_holds_nothing_back(run, monkeypatch):
    neotoma, sent = run
    lines = []
    monkeypatch.setattr(sylvia.log, "warning", lines.append)
    neotoma.tasks = [_task("odd", due_date=f"{TODAY}garbage"), _task("whose", audience="humans"), _task("open")]
    assert sylvia.run() == 0
    (message,) = sent
    assert "open due tomorrow" in message and "odd" not in message and "whose" not in message
    assert lines == ["No reminder possible without a readable due_date: ent_odd", "No reminder possible without a readable audience: ent_whose"]


def test_after_a_failed_read_the_next_start_tries_again(run):
    neotoma, sent = run
    good = neotoma.answer

    def down():
        raise OSError("no connection")

    neotoma.answer = down
    with pytest.raises(IncompleteRead):
        sylvia.main()
    assert sent == [] and not sylvia._already_ran_today()
    neotoma.answer = good
    sylvia.main()
    assert len(sent) == 1


def test_a_good_run_ends_with_exit_code_0_and_no_alert(run):
    neotoma, sent = run
    assert sylvia.run() == 0
    assert len(sent) == 1 and neotoma.notices == [("info", "sylvia started"), ("info", "sylvia run complete")]


def test_a_failed_read_ends_with_an_alert_and_exit_code_1(run):
    neotoma, sent = run
    neotoma.answer = lambda: {"entities": [{}], "total": 1}
    assert sylvia.run() == 1
    (alert,) = sent
    assert "fatal error" in alert and "without a usable id" in alert
    assert [priority for priority, _ in neotoma.notices] == ["info", "blocker"]
    assert not sylvia._already_ran_today()


@pytest.mark.parametrize("failure", ["says so", "raises"])
def test_failed_send_does_not_consume_daily_run(run, monkeypatch, failure):
    neotoma, sent = run
    works = sylvia._telegram_send

    def fails_for_reminders(text):
        if "fatal error" in text:
            return works(text)
        if failure == "raises":
            raise OSError("no connection")
        return False

    monkeypatch.setattr(sylvia, "_telegram_send", fails_for_reminders)
    assert sylvia.run() == 1
    assert len(sent) == 1 and "fatal error" in sent[0] and not sylvia._already_ran_today()
    monkeypatch.setattr(sylvia, "_telegram_send", works)
    assert sylvia.run() == 0
    assert len(sent) == 2 and "open due tomorrow" in sent[1] and sylvia._already_ran_today()


TEXT = "📌 call_back *the plumber due tomorrow"


@pytest.mark.parametrize("found, results, used, sent", [
    (["node", "telegram-send"], {"node": 0}, ["node"], True),
    (["node", "telegram-send"], {"node": 1, "telegram-send": 0}, ["node", "telegram-send"], True),
    (["node", "telegram-send"], {"node": sylvia.subprocess.TimeoutExpired(TEXT, 15), "telegram-send": 0}, ["node", "telegram-send"], True),
    (["node", "telegram-send"], {"node": 1, "telegram-send": OSError(TEXT)}, ["node", "telegram-send"], False),
    (["node"], {"node": 1}, ["node"], False), (["telegram-send"], {"telegram-send": 0}, ["telegram-send"], True), ([], {}, [], False),
])
def test_a_message_counts_as_sent_only_when_a_program_says_so(monkeypatch, found, results, used, sent):
    started, lines = [], []

    def program(command, **_options):
        started.append(command)
        result = results[command[0]]
        if isinstance(result, Exception):
            raise result
        return sylvia.subprocess.CompletedProcess(command, result)

    monkeypatch.setattr(sylvia.shutil, "which", lambda name: name if name in found else None)
    monkeypatch.setattr(sylvia.subprocess, "run", program)
    monkeypatch.setattr(sylvia.log, "warning", lines.append)
    assert sylvia._telegram_send(TEXT) is sent
    assert [command[0] for command in started] == used
    assert all(TEXT in command and ("--plain" in command) == (command[0] == "node") for command in started)
    assert len(lines) == len(used) - sent and not any(TEXT in line for line in lines)


@pytest.mark.parametrize("topic, words", [("", []), ("12", ["--topic", "12"])])
def test_a_topic_goes_to_the_sender_under_the_name_it_knows(monkeypatch, topic, words):
    started = []
    monkeypatch.setattr(sylvia, "TELEGRAM_TOPIC_SYLVIA", topic)
    monkeypatch.setattr(sylvia.shutil, "which", lambda name: name if name == "node" else None)
    monkeypatch.setattr(sylvia.subprocess, "run", lambda command, **_options: started.append(command) or sylvia.subprocess.CompletedProcess(command, 0))
    assert sylvia._telegram_send("text")
    assert started[0][5:] == words and "'--topic'" in (sylvia.PROJECT_ROOT / "execution/lib/telegram/send.mjs").read_text()
