"""Sylvia only reads and reminds: no task and no calendar event is written, whatever the tasks look like."""

from __future__ import annotations

import runpy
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
SENDER = sylvia._telegram_send  # the real one; most tests replace it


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
    monkeypatch.setattr(sylvia, "SEND_REMINDERS", True)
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


@pytest.mark.parametrize("value, sends", [("1", True), (None, False), ("", False), ("0", False), ("true", False), ("1 ", False), ("11", False)])
def test_it_sends_only_when_the_setting_is_exactly_1(monkeypatch, value, sends):
    (monkeypatch.delenv("SYLVIA_SEND_REMINDERS", raising=False) if value is None else monkeypatch.setenv("SYLVIA_SEND_REMINDERS", value))
    monkeypatch.setattr(Path, "exists", lambda self: False)  # no settings file of this machine
    assert runpy.run_path(sylvia.__file__, run_name="sylvia_again")["SEND_REMINDERS"] is sends


@pytest.fixture
def switched_off(run, monkeypatch):
    """The whole daemon with its own sender, switched off. A program that is started fails the test."""
    monkeypatch.setattr(sylvia, "_telegram_send", SENDER)
    monkeypatch.setattr(sylvia, "SEND_REMINDERS", False)
    monkeypatch.setattr(sylvia.shutil, "which", lambda name: name)
    lines = []
    for level in ("info", "warning", "exception"):
        monkeypatch.setattr(sylvia.log, level, lines.append)
    return lines


def test_switched_off_it_counts_what_is_due_and_sends_nothing(run, switched_off, monkeypatch):
    neotoma, sent = run
    assert sylvia.run() == 0
    assert sent == [] and "1 reminder(s) due, none sent: SYLVIA_SEND_REMINDERS is not 1" in switched_off
    assert not any("open" in line for line in switched_off), "a title is in the log"
    assert not sylvia._already_ran_today()
    monkeypatch.setattr(sylvia, "SEND_REMINDERS", True)
    monkeypatch.setattr(sylvia, "_telegram_send", lambda text: sent.append(text) or True)
    assert sylvia.run() == 0
    assert len(sent) == 1 and sylvia._already_ran_today()


def test_switched_off_with_nothing_due_is_a_finished_day(run, switched_off):
    run[0].tasks = []
    assert sylvia.run() == 0 and sylvia._already_ran_today()
    assert SENDER("text") is False and not any("none sent" in line for line in switched_off)


def test_switched_off_a_failed_read_still_fails_and_sends_no_alert(run, switched_off):
    neotoma, sent = run
    neotoma.answer = lambda: {"entities": [{}], "total": 1}
    assert sylvia.run() == 1
    assert sent == [] and "Nothing sent to Telegram: SYLVIA_SEND_REMINDERS is not 1" in switched_off
    assert [priority for priority, _ in neotoma.notices] == ["info", "blocker"]


TEXT = "📌 call_back *the plumber due tomorrow"


BOTH, SETTINGS = ["node", "telegram-send"], ("token", "chat")


@pytest.mark.parametrize("found, settings, result, used, sent", [
    (BOTH, SETTINGS, 0, "node", True), (["node"], SETTINGS, 0, "node", True), (["telegram-send"], SETTINGS, 0, "telegram-send", True),
    *((BOTH, lacking, 0, "telegram-send", True) for lacking in (("", ""), ("token", ""), ("", "chat"))),
    # A program that failed can have sent it, so there is no second one.
    *((BOTH, settings, bad, used, False) for settings, used in ((SETTINGS, "node"), (("", ""), "telegram-send"))
      for bad in (1, sylvia.subprocess.TimeoutExpired(TEXT, 15), OSError(TEXT))),
    (["node"], ("", ""), 0, None, False), ([], SETTINGS, 0, None, False),
])
def test_a_message_goes_out_once_and_counts_only_when_the_program_says_so(monkeypatch, found, settings, result, used, sent):
    started, lines = [], []

    def program(command, **_options):
        started.append(command)
        if isinstance(result, Exception):
            raise result
        return sylvia.subprocess.CompletedProcess(command, result)

    monkeypatch.setattr(sylvia, "SEND_REMINDERS", True)
    monkeypatch.setattr(sylvia, "TELEGRAM_BOT_TOKEN", settings[0])
    monkeypatch.setattr(sylvia, "TELEGRAM_CHAT_ID", settings[1])
    monkeypatch.setattr(sylvia.shutil, "which", lambda name: name if name in found else None)
    monkeypatch.setattr(sylvia.subprocess, "run", program)
    monkeypatch.setattr(sylvia.log, "warning", lines.append)
    assert sylvia._telegram_send(TEXT) is sent
    assert [command[0] for command in started] == ([used] if used else [])
    assert all(TEXT in command and ("--plain" in command) == (command[0] == "node") for command in started)
    assert len(lines) == (not sent) and not any(TEXT in line for line in lines)


@pytest.mark.parametrize("topic, words", [("", []), ("12", ["--topic", "12"])])
def test_a_topic_goes_to_the_sender_under_the_name_it_knows(monkeypatch, topic, words):
    started = []
    for name, value in (("SEND_REMINDERS", True), ("TELEGRAM_BOT_TOKEN", "token"), ("TELEGRAM_CHAT_ID", "chat"), ("TELEGRAM_TOPIC_SYLVIA", topic)):
        monkeypatch.setattr(sylvia, name, value)
    monkeypatch.setattr(sylvia.shutil, "which", lambda name: name if name == "node" else None)
    monkeypatch.setattr(sylvia.subprocess, "run", lambda command, **_options: started.append(command) or sylvia.subprocess.CompletedProcess(command, 0))
    assert sylvia._telegram_send("text")
    assert started[0][5:] == words and "'--topic'" in (sylvia.PROJECT_ROOT / "execution/lib/telegram/send.mjs").read_text()
