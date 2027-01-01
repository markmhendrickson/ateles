"""Sylvia only reads and reminds: no task and no calendar event is written, whatever the tasks look like."""

from __future__ import annotations

import runpy
import subprocess
import sys
import threading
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
POPEN = subprocess.Popen


def done():
    return sylvia.STATE_FILE.exists() and sylvia.STATE_FILE.read_text().strip() == TODAY.isoformat()


def _task(task, status="pending", days=1, **fields):
    due = (TODAY + timedelta(days=days)).isoformat()
    return {"entity_id": "ent_" + task.lower().replace(" ", "_"),
            "snapshot": {"title": task, "status": status, "due_date": due,
                         "recurrence": "weekly", "audience": "human", **fields}}


def test_a_reminder_says_when_the_task_is_due_and_the_soonest_comes_first():
    tasks = recurring_tasks(Neotoma([_task("Third", days=2), _task("First", days=0), _task("Second", days=1), _task("Far", days=3)]))
    assert sylvia.collect_reminders(tasks, TODAY) == [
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
    monkeypatch.setattr(sylvia, "_telegram_send", lambda text, starting=lambda: None: starting() or sent.append(text) or True)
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
    assert sent == [] and done()


@pytest.mark.parametrize("answer", [None, {"entities": [], "total": 1}, {"entities": [{}], "total": 1}, {"entities": [_task("a"), _task("a")], "total": 2}])
def test_an_incomplete_or_damaged_answer_is_a_failed_run_and_not_nothing_due(run, answer):
    neotoma, sent = run
    neotoma.answer = lambda: answer
    with pytest.raises(IncompleteRead):
        sylvia.main()
    assert sent == [] and not done()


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
    assert sent == [] and not done()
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
    assert not done()


def alerts(sent):
    return [text for text in sent if text.startswith("🔴 Sylvia: ")]


def test_a_reminder_that_is_not_confirmed_is_not_sent_again_and_the_alert_says_what_to_do(run, monkeypatch):
    neotoma, sent = run

    def unconfirmed(text, starting=lambda: None):
        starting()
        sent.append(text)
        return "🔴" in text

    monkeypatch.setattr(sylvia, "_telegram_send", unconfirmed)
    assert [sylvia.run(), sylvia.run()] == [1, 0]
    reminder, alert = sent
    assert "open due tomorrow" in reminder and "may have arrived or not" in alert and "delete last_run beside sylvia.py and start Sylvia" in alert
    sylvia.STATE_FILE.unlink()  # what the alert says
    sylvia.run()
    assert "open due tomorrow" in sent[2]


@pytest.mark.parametrize("later", [0, 1])
def test_while_telegram_is_down_the_doubt_stays_and_every_start_tries_to_tell_it(run, calendar, monkeypatch, later):
    """Also on a later day, and no reminder goes out before the operator knows. Then that day gets its own."""
    neotoma, sent = run
    works = sylvia._telegram_send

    def down(text, starting=lambda: None):
        starting()
        sent.append(text)
        return False

    monkeypatch.setattr(sylvia, "_telegram_send", down)
    assert sylvia.run() == 1
    calendar.append(TODAY + timedelta(days=later))
    assert sylvia.run() == 1
    assert len(sent) == 3 and len(alerts(sent)) == 2 and sylvia.STATE_FILE.read_text() == f"{TODAY} sending"
    monkeypatch.setattr(sylvia, "_telegram_send", works)
    assert [sylvia.run(), sylvia.run()] == ([0, 0] if later else [1, 0])
    assert len(alerts(sent)) == 3 and len(sent) == 4 + later and sylvia.STATE_FILE.read_text() == calendar[-1].isoformat()
    assert all("may have arrived or not" in alert for alert in alerts(sent))
    assert (f"The reminder of {TODAY:%A, %B} {TODAY.day}, {TODAY.year} may" in alerts(sent)[-1]) is bool(later)


def test_without_a_program_to_send_nothing_went_out_and_the_next_start_tries_again(run, monkeypatch):
    neotoma, sent = run
    works = sylvia._telegram_send
    monkeypatch.setattr(sylvia, "_telegram_send", SENDER)
    monkeypatch.setattr(sylvia.shutil, "which", lambda name: None)
    assert sylvia.run() == 1
    assert "no program is set up" in neotoma.notices[-1][1] and not done()
    monkeypatch.setattr(sylvia, "_telegram_send", works)
    assert sylvia.run() == 0 and len(sent) == 1 and done()


class Killed(BaseException):
    """Ends the run like a kill: the daemon catches no such thing, and the system takes the lock back."""


@pytest.mark.parametrize("when, arrived", [("before the message", 0), ("after the message", 1)])
def test_a_start_after_a_kill_while_sending_says_so_and_does_not_send_again(run, monkeypatch, when, arrived):
    neotoma, sent = run
    works = sylvia._telegram_send

    def killed(text, starting=lambda: None):
        starting()
        sent.extend([text] * arrived)
        raise Killed

    monkeypatch.setattr(sylvia, "_telegram_send", killed)
    with pytest.raises(Killed):
        sylvia.run()
    monkeypatch.setattr(sylvia, "_telegram_send", works)
    assert [sylvia.run(), sylvia.run()] == [1, 0]
    (alert,) = alerts(sent)
    assert len(sent) == arrived + 1 and "may have arrived or not" in alert and "start Sylvia" in alert and done()


@pytest.mark.parametrize("nth, old, reminders", [(1, "", 0), (2, f"{TODAY} sending", 1)])
@pytest.mark.parametrize("error", [OSError("disk full"), Killed()], ids=["fails", "killed"])
def test_when_the_day_cannot_be_recorded(run, monkeypatch, nth, old, reminders, error):
    """The first record comes before the message, the second after it. Neither leaves half a line, and no reminder goes out twice."""
    neotoma, sent = run
    replace, calls = sylvia.os.replace, []

    def fails(*names):
        calls.append(names)
        if len(calls) == nth:
            raise error
        replace(*names)

    monkeypatch.setattr(sylvia.os, "replace", fails)
    if isinstance(error, Killed):
        with pytest.raises(Killed):
            sylvia.run()
    else:
        assert sylvia.run() == 1
        (alert,) = alerts(sent)
        assert ("Today's reminder was sent, but the day could not be recorded (OSError)" in alert) is bool(reminders)
    assert (sylvia.STATE_FILE.read_text() if sylvia.STATE_FILE.exists() else "") == old and len(sent) - len(alerts(sent)) == reminders
    while not done():
        sylvia.run()
    assert len(sent) - len(alerts(sent)) == 1 and sylvia.run() == 0


def test_when_nothing_was_due_and_the_day_cannot_be_recorded(run, monkeypatch):
    neotoma, sent = run
    neotoma.tasks = []
    monkeypatch.setattr(sylvia.os, "replace", lambda *_names: (_ for _ in ()).throw(PermissionError("private")))
    assert sylvia.run() == 1
    assert len(sent) == 1 and "Nothing was due, but the day could not be recorded (PermissionError)" in sent[0]


@pytest.mark.parametrize("pause_at", ["the read", "the message", "the record"])
def test_two_starts_at_the_same_time_send_one_reminder(run, monkeypatch, pause_at):
    """The first one waits after it has looked at the state. The second one starts, ends, and the first goes on."""
    neotoma, sent = run
    here, go_on = threading.Event(), threading.Event()
    answer, send, replace = neotoma.answer, sylvia._telegram_send, sylvia.os.replace

    def pausing(works, name):
        def paused(*args, **kwargs):
            if name == pause_at and threading.current_thread() is first:
                here.set()
                assert go_on.wait(20)
            return works(*args, **kwargs)
        return paused

    neotoma.answer = pausing(answer, "the read")
    monkeypatch.setattr(sylvia, "_telegram_send", pausing(send, "the message"))
    monkeypatch.setattr(sylvia.os, "replace", pausing(replace, "the record"))
    first = threading.Thread(target=sylvia.run)
    first.start()
    try:
        assert here.wait(20)
        asked = len(neotoma.asked)
        assert sylvia.run() == 0
        assert sent == [] and len(neotoma.asked) == asked, "the second start did something"
    finally:
        go_on.set()
        first.join(20)
    assert len(sent) == 1 and "open due tomorrow" in sent[0] and done()
    assert sylvia.run() == 0 and len(sent) == 1


def test_a_process_that_is_killed_leaves_no_lock(run, tmp_path):
    """A real second process holds the lock. It is refused to this one as long as that runs, and given when it is killed."""
    code = "import fcntl, os, sys, time; f = os.open(sys.argv[1], os.O_RDONLY); fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)"
    other = POPEN([sys.executable, "-c", code, str(sylvia.STATE_FILE.parent)], stdout=-1, text=True)
    try:
        assert other.stdout.readline() == "held\n"
        assert sylvia.run() == 0 and run[1] == [] and not done()
    finally:
        other.kill()
        other.wait()
        other.stdout.close()
    assert sylvia.run() == 0 and len(run[1]) == 1


@pytest.fixture
def calendar(monkeypatch):
    """The days that Sylvia sees. The last one is today."""
    days = [TODAY]

    class Calendar(date):
        @classmethod
        def today(cls):
            return days[-1]

    monkeypatch.setattr(sylvia, "date", Calendar)
    return days


def test_a_run_over_midnight_belongs_to_the_day_on_which_it_began(run, calendar):
    """Otherwise the next day would count as done, and its reminder would never come."""
    neotoma, sent = run
    answer = neotoma.answer
    neotoma.answer = lambda: calendar.append(TODAY + timedelta(days=1)) or answer()
    assert sylvia.run() == 0
    assert "open due tomorrow" in sent[0] and sylvia.STATE_FILE.read_text() == TODAY.isoformat()
    assert sylvia.run() == 0 and "open due today" in sent[1]


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("later", [0, 1, 9])
@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("kill_at", range(1, 7))
def test_a_run_that_is_killed_anywhere_sends_no_second_reminder_and_loses_no_doubt(run, calendar, monkeypatch, kill_at, after, later, confirmed):
    """Killed at each thing it does, before or after that took effect. The next start is on the same day, the next one, or after a gap."""
    neotoma, sent = run
    steps, state = [], sylvia.STATE_FILE

    def step(does):
        def counted(*args, **kwargs):
            steps.append(1)
            if len(steps) == kill_at and not after:
                raise Killed
            result = does(*args, **kwargs)
            if len(steps) == kill_at:
                raise Killed
            return result
        return counted

    def send(text, starting=lambda: None):
        starting()
        step(sent.append)(text)
        return confirmed or "🔴" in text or len(steps) > kill_at

    monkeypatch.setattr(sylvia, "_telegram_send", send)
    monkeypatch.setattr(sylvia.neotoma_io, "request", step(neotoma))
    monkeypatch.setattr(sylvia.os, "replace", step(sylvia.os.replace))
    works = 4 if confirmed else 5  # read, mark, send, (alert,) record
    if kill_at > works:
        assert sylvia.run() == (not confirmed) and len(steps) == works
        return
    with pytest.raises(Killed):
        sylvia.run()
    doubt = state.exists() and state.read_text() == f"{TODAY} sending"
    told = len(alerts(sent))
    calendar.append(TODAY + timedelta(days=later))
    sylvia.run()
    of_that_day = [text for text in sent if "open due tomorrow" in text]
    assert len(of_that_day) <= 1 and "sending" not in state.read_text()
    new = alerts(sent)[told:]
    assert [f"The reminder of {TODAY:%A, %B}" in text for text in new if "may have arrived or not" in text][:1] == ([bool(later)] if doubt else [])
    before = len(sent)
    assert sylvia.run() == 0 and len(sent) == before


@pytest.mark.parametrize("state, late", [("2026-01-01", 0), ("2026-01-01\n", 0), ("2026-01-01 sending", 1), (None, 0)])
def test_an_earlier_day_or_no_file_does_not_hold_today_back(run, state, late):
    if state:
        sylvia.STATE_FILE.write_text(state)
    assert sylvia.run() == 0 and done()
    assert len(alerts(run[1])) == late and "open due tomorrow" in run[1][-1] and len(run[1]) == 1 + late
    assert all("The reminder of Thursday, January 1, 2026 may have arrived or not, and none went out after it" in text for text in alerts(run[1]))


DAMAGED = ["", " ", "garbage", "2026-01-0", "2026-13-01", "2026-01-01 sent", "2026-01-01 sendin", "x2026-01-01", "2026-01-01\n2026-01-02", "٢٠٢٦-٠١-٠١",
           TODAY.isoformat()[:9], f"{TODAY} sending sending", str(TODAY + timedelta(days=1)), f"{TODAY + timedelta(days=1)} sending", b"\xff\xfe"]


@pytest.mark.parametrize("state", DAMAGED)
def test_a_state_that_says_nothing_is_a_failed_run_without_a_reminder(run, state):
    """It may stand for a reminder that went out today. The file stays as it is, so every start says so until a person has looked."""
    neotoma, sent = run
    raw = state if isinstance(state, bytes) else state.encode()
    sylvia.STATE_FILE.write_bytes(raw)
    assert [sylvia.run(), sylvia.run()] == [1, 1]
    assert sent == alerts(sent) and len(sent) == 2 and neotoma.asked == [] and sylvia.STATE_FILE.read_bytes() == raw
    assert "not known whether today's reminder went out" in sent[0] and "delete that file and start Sylvia" in sent[0] and f"write {TODAY} into" in sent[0]
    sylvia.STATE_FILE.write_text(TODAY.isoformat())
    assert sylvia.run() == 0 and len(sent) == 2
    sylvia.STATE_FILE.unlink()
    assert sylvia.run() == 0 and "open due tomorrow" in sent[2]


def test_a_state_that_cannot_be_read_is_a_failed_run_without_a_reminder(run):
    sylvia.STATE_FILE.mkdir()
    assert sylvia.run() == 1
    (alert,) = run[1]
    assert "not known whether today's reminder went out" in alert


def test_switched_off_a_doubt_is_in_the_log_and_the_notifier_once(run, switched_off):
    neotoma, sent = run
    sylvia.STATE_FILE.write_text(f"{TODAY} sending")
    assert [sylvia.run(), sylvia.run()] == [1, 0]
    assert sent == [] and len([line for line in switched_off if "Today's reminder may have arrived or not" in str(line)]) == 1
    assert [priority for priority, _ in neotoma.notices] == ["info", "blocker", "info", "info"] and done()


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
    for level in ("info", "warning", "error", "exception"):
        monkeypatch.setattr(sylvia.log, level, lines.append)
    return lines


def test_switched_off_it_counts_what_is_due_and_sends_nothing(run, switched_off, monkeypatch):
    neotoma, sent = run
    assert sylvia.run() == 0
    assert sent == [] and "1 reminder(s) due, none sent: SYLVIA_SEND_REMINDERS is not 1" in switched_off
    assert not any("open" in line for line in switched_off), "a title is in the log"
    assert not done()
    monkeypatch.setattr(sylvia, "SEND_REMINDERS", True)
    monkeypatch.setattr(sylvia, "_telegram_send", lambda text, starting: starting() or sent.append(text) or True)
    assert sylvia.run() == 0
    assert len(sent) == 1 and done()


def test_switched_off_with_nothing_due_is_a_finished_day(run, switched_off):
    run[0].tasks = []
    assert sylvia.run() == 0 and done()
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
    started, lines, recorded = [], [], []

    def program(command, **_options):
        assert recorded == [True], "the record has to come first, and once"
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
    assert sylvia._telegram_send(TEXT, lambda: recorded.append(True)) is sent
    assert len(recorded) == len(started)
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
