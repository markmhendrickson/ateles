"""The date rules of recurring tasks."""
from datetime import date, datetime, timedelta

import pytest

from lib import recurrence
from lib.recurrence import RecurrenceError, next_due, parse_rule


def day(text):
    return date.fromisoformat(text)


def following(rule, due, closed=None):
    point = next_due(rule, day(due), day(closed or due))
    return point and point.isoformat()


@pytest.mark.parametrize("rule, due, expected", [
    ("daily", "2026-12-31", "2027-01-01"), ("weekly", "2026-12-31", "2027-01-07"), ("monthly", "2026-12-28", "2027-01-28"),
    ("yearly", "2027-04-01", "2028-04-01"), ("annual", "2027-06-30", "2028-06-30"), ("annual", "2026-12-31", "2027-12-31"),
    ("4w", "2027-01-11", "2027-02-08"), ("10d", "2027-02-25", "2027-03-07"), ("3m", "2026-11-15", "2027-02-15"), ("2y", "2027-01-05", "2029-01-05"),
    ("every day", "2028-02-28", "2028-02-29"), ("every 3 months", "2026-10-01", "2027-01-01"), ("every 1 week", "2027-01-01", "2027-01-08"),
    ("every 13 months", "2026-12-05", "2028-01-05"), ("  Every  2 Weeks ", "2027-01-01", "2027-01-15"), ("every year", "2027-02-28", "2028-02-28"),
    ("every 100 days", "2027-01-01", "2027-04-11"), ("4y", "2028-02-29", None),
])
def test_the_next_point_of_each_form(rule, due, expected):
    if expected is None:
        with pytest.raises(RecurrenceError, match="on day 29"):
            following(rule, due)
    else:
        assert following(rule, due) == expected


@pytest.mark.parametrize("due, expected", [
    ("2027-01-07", "2027-01-08"), ("2027-01-08", "2027-01-15"), ("2027-01-09", "2027-01-15"), ("2027-01-14", "2027-01-15"),
])
@pytest.mark.parametrize("rule", ["weekly on friday", "weekly Friday", "every week on friday", "1w friday"])
def test_a_fixed_day_of_the_week_survives_a_postponed_task(rule, due, expected):
    assert following(rule, due) == expected


@pytest.mark.parametrize("rule, due, expected", [
    ("monthly on day 31", "2027-01-31", "2027-02-28"), ("monthly on day 31", "2027-02-28", "2027-03-31"), ("monthly on day 31", "2028-01-31", "2028-02-29"),
    ("monthly on day 31", "2027-04-30", "2027-05-31"), ("monthly on day 10", "2027-01-08", "2027-01-10"), ("monthly on day 10", "2027-01-12", "2027-02-10"),
    ("monthly on day 1", "2026-12-01", "2027-01-01"), ("every 3 months on day 31", "2026-11-30", "2027-02-28"),
    ("every 3 months on day 31", "2027-02-28", "2027-05-31"), ("every 3 months on day 31", "2026-11-10", "2026-11-30"), ("yearly on day 29", "2028-02-29", "2029-02-28"), ("yearly on day 29", "2027-02-28", "2028-02-29"),
    ("yearly on day 29", "2027-02-27", "2027-02-28"), ("every 12 months on day 29", "2027-02-27", "2027-02-28"), ("2y on day 15", "2027-01-10", "2027-01-15"),
    ("2y on day 15", "2027-01-15", "2029-01-15"), ("2y on day 15", "2027-01-20", "2029-01-15"),
])
def test_a_fixed_day_of_the_month_does_not_drift_in_short_months(rule, due, expected):
    assert following(rule, due) == expected


def test_a_monthly_series_keeps_its_day_through_a_leap_year():
    due, seen = day("2027-12-31"), []
    for _ in range(12):
        due = next_due("monthly on day 31", due, due)
        seen.append(due.day)
    assert seen == [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]


@pytest.mark.parametrize("rule, due", [("monthly", "2027-01-31"), ("monthly", "2027-03-29"), ("every 3 months", "2027-08-30"), ("yearly", "2028-02-29")])
def test_a_day_that_some_months_lack_needs_a_fixed_day(rule, due):
    with pytest.raises(RecurrenceError, match=f"on day {day(due).day}'"):
        following(rule, due)


@pytest.mark.parametrize("closed", ["2027-01-01", "2027-01-08", "2027-01-12", "2027-03-01"])
def test_the_day_of_completion_does_not_move_the_schedule(closed):
    assert following("weekly", "2027-01-08", closed) == "2027-01-15"


@pytest.mark.parametrize("rule, closed, expected", [
    ("weekly skip missed", "2027-01-08", "2027-01-15"), ("weekly skip missed", "2027-01-14", "2027-01-15"), ("weekly skip missed", "2027-01-15", "2027-01-22"),
    ("weekly skip missed", "2027-03-01", "2027-03-05"), ("weekly skip missed", "2026-12-20", "2027-01-15"),
    ("weekly on monday skip missed", "2027-01-20", "2027-01-25"), ("monthly on day 31 skip missed", "2027-03-02", "2027-03-31"),
    ("monthly on day 31 skip missed", "2027-02-28", "2027-03-31"), ("daily until 2027-01-10 skip missed", "2027-01-10", None),
])
def test_skip_missed_takes_the_first_point_after_the_closing_day(rule, closed, expected):
    assert following(rule, "2027-01-08", closed) == expected


@pytest.mark.parametrize("until, expected", [("2027-01-14", None), ("2027-01-15", "2027-01-15"), ("2026-01-01", None)])
def test_a_rule_can_end(until, expected):
    assert following(f"weekly until {until}", "2027-01-08") == expected


@pytest.mark.parametrize("rule, due, closed, expected", [
    ("daily until 9999-12-31 skip missed", "9999-12-30", "9999-12-31", None), ("daily until 9999-12-31 skip missed", "9999-12-30", "9999-12-30", "9999-12-31"),
    ("daily until 2027-01-10 skip missed", "2027-01-08", "9999-12-31", None), ("weekly until 9999-12-31", "9999-12-31", "9999-12-31", None),
    ("yearly on day 31 until 2030-01-01", "9999-12-31", "9999-12-31", None),
])
def test_a_rule_that_ends_returns_none_at_the_end_of_the_calendar_too(rule, due, closed, expected):
    assert following(rule, due, closed) == expected


def test_the_search_stops_at_the_last_day_of_the_rule(monkeypatch):
    """Not only at the closing day, which can be thousands of years later."""
    points = []
    real = recurrence._point
    monkeypatch.setattr(recurrence, "_point", lambda *args: points.append(args[2]) or real(*args))
    assert following("daily until 2027-01-10 skip missed", "2027-01-08", "9999-12-31") is None
    assert points == [1, 2, 3]


@pytest.mark.parametrize("rule", [
    None, "", " ", 7, ["weekly"], "monthly, last week", "each visit", "biweekly", "every weekday", "weekly on fri", "weekly on friday and monday",
    "daily on friday", "2w on friday", "2w on monday", "monthly on friday", "every 2 weeks friday", "weekly on day 3", "daily on day 3", "monthly on day 0", "monthly on day 32",
    "0d", "every 0 weeks", "-1w", "1.5w", "1000d", "٣d", "weekly until 2027-02-30", "weekly until soon", "weekly until 2027-01-01T00:00", "weekly skip",
    "skip missed", "weekly skip missed until 2027-01-01", "weekly;daily", "FREQ=WEEKLY",
])
def test_a_text_that_is_no_rule_is_refused(rule):
    with pytest.raises(RecurrenceError):
        parse_rule(rule)
    with pytest.raises(RecurrenceError):
        next_due(rule, day("2027-01-08"), day("2027-01-08"))


@pytest.mark.parametrize("due, closed", [
    (None, day("2027-01-08")), ("2027-01-08", day("2027-01-08")), (datetime(2027, 1, 8), day("2027-01-08")),
    (day("2027-01-08"), None), (day("2027-01-08"), datetime(2027, 1, 8)),
])
def test_a_date_that_is_no_day_is_refused(due, closed):
    with pytest.raises(RecurrenceError, match="must be days"):
        next_due("weekly", due, closed)


@pytest.mark.parametrize("rule", ["daily", "yearly", "monthly on day 31", "daily skip missed"])
def test_a_date_beyond_the_calendar_is_refused(rule):
    with pytest.raises(RecurrenceError, match="beyond the calendar"):
        next_due(rule, date.max, date.max)


@pytest.mark.parametrize("rule", [
    "daily", "9d", "weekly", "3w", "weekly on sunday", "monthly on day 30", "every 5 months on day 31", "yearly on day 29", "2y on day 7", "weekly on tuesday skip missed",
])
def test_every_next_point_is_later_and_none_is_left_out(rule):
    due, parts = day("2026-01-05"), parse_rule(rule)
    # A task that was moved away from its fixed day of the month can wait up to a month longer once.
    longest = parts.every if parts.unit == "day" else 31 * (parts.every + bool(parts.day))
    for step in range(900):
        start = due + timedelta(days=step)
        point = next_due(rule, start, start)
        assert start < point <= start + timedelta(days=longest)
        if parts.weekday is not None:
            assert point.weekday() == parts.weekday
