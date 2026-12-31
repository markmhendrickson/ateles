"""The recurring tasks are read completely or not at all, and what cannot be judged is named."""

from __future__ import annotations

import json
import sys
import traceback
import urllib.error
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lib.recurring_tasks import IncompleteRead, RecurringTask, day, due_soon, recurring_tasks  # noqa: E402

TODAY = date(2026, 12, 31)
STORED = "a private line"


def row(name="a", /, **fields):
    return {"entity_id": f"ent_{name}", "snapshot": {"title": name, "status": "pending", "recurrence": "weekly", **fields}}


def holds_nothing_stored(error):
    """Neither its text, nor what Python prints of it, nor a failure that is kept with it."""
    return error.__cause__ is None and error.__context__ is None and STORED not in "".join(traceback.format_exception(error)) + repr(error)


def read(answer):
    return recurring_tasks(lambda *_question: answer)


def answer(*rows):
    return {"entities": list(rows), "total": len(rows)}


def test_one_question_is_asked_and_it_only_reads():
    asked = []
    recurring_tasks(lambda *question: asked.append(question) or answer())
    assert asked == [("POST", "/entities/query", {
        "entity_type": "task", "snapshot_filters": {"recurrence": {"op": "gt", "value": ""}}, "include_snapshots": True, "limit": 500})]


def test_a_task_is_read_as_stored_and_its_title_stays_on_one_line():
    good = row(title=" Water\nthe  plants ", due_date="2027-01-01", audience="human")
    want = RecurringTask("ent_a", "Water the plants", "pending", "2027-01-01", "human")
    assert read(answer(good)) == [want]
    assert read(answer({**good, "snapshot": {"entity_id": "ent_a", "snapshot": good["snapshot"]}})) == [want]
    assert read(answer({**good, "snapshot": {**good["snapshot"], "snapshot": "a stored text"}})) == [want]


@pytest.mark.parametrize("fields, beside, audience", [
    ({}, {"audience": "human"}, "human"), ({"audience": None}, {"audience": "human"}, None),
    ({"audience": "agent"}, {"audience": "human"}, "agent"), ({}, None, None), ({}, "cut off", None), ({}, {}, None),
])
def test_an_audience_beside_the_declared_fields_counts_only_when_there_is_no_other(fields, beside, audience):
    assert read(answer({**row(**fields), "raw_fragments": beside}))[0].audience == audience


@pytest.mark.parametrize("damaged", [
    None, [], "a", {}, {"total": 0}, {"entities": []}, {"entities": None, "total": 0}, {"entities": {}, "total": 0},
    {"entities": [row()], "total": 2}, {"entities": [row()], "total": 0}, {"entities": [row()], "total": True},
    {"entities": [], "total": False}, {"entities": [row()], "total": 1.0}, {"entities": [row()], "total": "1"},
    {"entities": [], "total": 0, "error": STORED},
])
def test_an_incomplete_answer_is_an_error(damaged):
    with pytest.raises(IncompleteRead, match="complete list") as error:
        read(damaged)
    assert holds_nothing_stored(error.value)


@pytest.mark.parametrize("damaged, told", [
    *((bad, "without its fields: ent_b$") for bad in ({"entity_id": "ent_b"}, *({**row("b"), "snapshot": bad} for bad in (None, STORED, [STORED], 7)))),
    *(({**row("b"), "entity_id": bad}, "without a usable id$") for bad in (None, "", 7, STORED, "ent_", "ent_b\n", "xent_b")),
    *((bad, "without a usable id$") for bad in (None, "a", [], {}, STORED, {"snapshot": None}, {"snapshot": row("b")["snapshot"]})),
    *((row("b", **{name: bad}), "damaged recurring task: ent_b$") for name in ("title", "status", "recurrence") for bad in (None, "", " ", 7, [STORED])),
    (row("b", title=None, name=STORED), "damaged recurring task: ent_b$"), ({**row("b"), "snapshot": {}}, "damaged recurring task: ent_b$"),
    (row("b", snapshot={}), "damaged recurring task: ent_b$"), (row("a"), "twice: ent_a$"),
])
def test_one_damaged_task_beside_a_good_one_is_an_error_and_no_shorter_list(damaged, told):
    with pytest.raises(IncompleteRead, match=told) as error:
        read(answer(row("a"), damaged))
    assert holds_nothing_stored(error.value)


@pytest.mark.parametrize("failure, told", [
    (TimeoutError, "TimeoutError"), (ConnectionResetError, "ConnectionError"), (OSError, "OSError"), (urllib.error.URLError, "OSError"),
    (json.JSONDecodeError, "ValueError"), (KeyError, "another failure"), (RuntimeError, "another failure"),
    (type(STORED, (TimeoutError,), {}), "TimeoutError"), (type(STORED, (Exception,), {}), "another failure")])
def test_a_failed_read_is_not_taken_for_an_empty_list(failure, told):
    """It stays an error, which tells one of a few known kinds and holds nothing of the original failure."""
    def down(*_question):
        try:
            raise ValueError(STORED)
        except ValueError as cause:
            raise (failure(STORED, STORED, 0) if failure is json.JSONDecodeError else failure(STORED)) from cause

    with pytest.raises(IncompleteRead, match=f"could not be asked for the recurring tasks: {told}$") as error:
        recurring_tasks(down)
    assert holds_nothing_stored(error.value)
    assert read(answer()) == []


def test_a_stop_by_hand_is_not_a_failed_read():
    def stopped(*_question):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        recurring_tasks(stopped)


NO_DAY = [None, "", " ", "next week", "2027-01-01garbage", "2027-01-01 ", " 2027-01-01", "2027-01-01\n", "2027-01-01T09:00:00+01:00", "2027-01-01T",
          "20270101", "2027-W01-1", "2027-1-1", "2027-02-29", "2027-01-32", "0000-01-01", "２０２７-01-01", 20270101, 7, True, ["2027-01-01"], {"day": 1}, date(2027, 1, 1)]


@pytest.mark.parametrize("value", NO_DAY)
def test_only_a_real_day_written_in_full_is_a_day(value):
    assert day(value) is None


def test_a_day_is_read():
    assert (day("2027-01-01"), day("2028-02-29")) == (date(2027, 1, 1), date(2028, 2, 29))


def task(name="a", /, days=1, status="pending", audience="human", **fields):
    return RecurringTask(f"ent_{name}", name, status, **{"due_date": (TODAY + timedelta(days=days)).isoformat(), "audience": audience, **fields})


@pytest.mark.parametrize("days, found", [(-1, False), (0, True), (1, True), (2, True), (3, False)])
def test_a_task_is_due_soon_from_today_to_the_last_day(days, found):
    one = task(days=days)
    assert due_soon([one], TODAY, 2) == ([(TODAY + timedelta(days=days), one)] if found else [], [])


@pytest.mark.parametrize("today, due, days, found", [
    (date(9999, 12, 30), date.max, 2, True), (date.max, date.max, 0, True), (date.max, date.max, 400, True),
    (date(9999, 12, 28), date.max, 2, False), (date.max, date(9999, 12, 30), 2, False), (date.min, date.max, 10**7, True),
    (date(2028, 2, 27), date(2028, 2, 29), 2, True), (date(2027, 2, 27), date(2027, 3, 1), 2, True), (date(2027, 2, 27), date(2027, 3, 2), 2, False)])
def test_the_days_are_counted_at_the_end_of_the_calendar_and_of_a_month_too(today, due, days, found):
    one = task(due_date=due.isoformat())
    assert due_soon([one], today, days) == ([(due, one)] if found else [], [])


@pytest.mark.parametrize("value", NO_DAY)
def test_a_task_of_the_operator_without_a_readable_day_is_named_and_not_reminded(value):
    good = task("good")
    assert due_soon([task("odd", due_date=value), good], TODAY, 2) == ([(date(2027, 1, 1), good)], [("ent_odd", "due_date")])


@pytest.mark.parametrize("audience", ["", " ", "humans", "human garbage", "operator", 7, True, ["human"], {"is": "human"}])
def test_a_task_with_an_unreadable_audience_is_named_once(audience):
    assert due_soon([task("odd", audience=audience), task("both", audience=audience, due_date=None)], TODAY, 2) == (
        [], [("ent_odd", "audience"), ("ent_both", "audience")])


@pytest.mark.parametrize("audience", [None, "agent", " Agent "])
def test_a_task_of_an_agent_is_in_neither_list(audience):
    assert due_soon([task(audience=audience), task(audience=audience, due_date="soon")], TODAY, 2) == ([], [])


@pytest.mark.parametrize("status", ["done", "Completed", " superseded ", "declined", "cancelled", " Backlog "])
def test_a_finished_or_parked_task_is_in_neither_list(status):
    assert due_soon([task(status=status), task(status=status, due_date="soon"), task(status=status, audience=7)], TODAY, 2) == ([], [])


@pytest.mark.parametrize("status", ["pending", "blocked", "executing", "awaiting_approval", "in_progress", "a new state"])
def test_every_other_task_counts_as_open(status):
    assert len(due_soon([task(status=status, audience=" Human ")], TODAY, 2)[0]) == 1


def test_the_soonest_comes_first_and_then_the_title():
    tasks = [task("c", 2), task("b", 1), task("a", 2), task("d", 0)]
    assert [t.title for _, t in due_soon(iter(tasks), TODAY, 2)[0]] == ["d", "b", "a", "c"]
