"""The date rules of a recurring task: when is its next instance due?

Design: docs/foundation/work_model.md, "A recurring task is one live instance,
and its completion creates the next". The next due date is a point on the
schedule after the finished instance's due date. The day of completion never
moves the schedule. This module only computes; it reads and writes nothing.

A rule (`task.recurrence`) is one line:

    daily | weekly | monthly | yearly | annual
    every 3 months, 4w                 a number of days, weeks, months or years
    weekly on friday                   a fixed day of the week (weekly only)
    monthly on day 31                  a fixed day; a shorter month uses its last
    ... until 2027-06-30               no instance is due after this day
    ... skip missed                    leaves out points that have already passed

Any other text is refused. A guess could make a wrong date look right.
"""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WORDS = {"daily": "d", "weekly": "w", "monthly": "m", "yearly": "y", "annual": "y"}
_RULE = re.compile(
    rf"(?:(?P<word>{'|'.join(_WORDS)})"
    r"|every (?:(?P<count>[0-9]{1,3}) )?(?P<unit>day|week|month|year)s?"
    r"|(?P<short_count>[0-9]{1,3})(?P<short_unit>[dwmy]))"
    rf"(?:(?: on)? (?P<weekday>{'|'.join(WEEKDAYS)})| on day (?P<day>[0-9]{{1,2}}))?"
    r"(?: until (?P<until>[0-9]{4}-[0-9]{2}-[0-9]{2}))?"
    r"(?P<skip> skip missed)?"
)


class RecurrenceError(ValueError):
    """The rule, or its next date, is not certain. Nothing may be created from it."""


@dataclass(frozen=True)
class Rule:
    every: int  # days if unit is "day", else months
    unit: str  # "day" or "month"
    weekday: int | None = None  # 0 is Monday
    day: int | None = None
    until: date | None = None
    skip_missed: bool = False


def parse_rule(text: object) -> Rule:
    """The rule in this text, or RecurrenceError."""
    match = _RULE.fullmatch(" ".join(text.lower().split())) if isinstance(text, str) else None
    if match is None:
        raise RecurrenceError("the recurrence rule is not one of the known forms")
    count = int(match["count"] or match["short_count"] or 1)
    unit = _WORDS.get(match["word"]) or (match["unit"] or match["short_unit"])[0]
    weekday = WEEKDAYS.index(match["weekday"]) if match["weekday"] else None
    day = int(match["day"]) if match["day"] else None
    if count == 0:
        raise RecurrenceError("the recurrence rule repeats after nothing")
    if weekday is not None and (unit, count) != ("w", 1):
        raise RecurrenceError("only a weekly rule can name a day of the week")
    if day is not None and (unit not in "my" or not 1 <= day <= 31):
        raise RecurrenceError("only a rule in months or years can name a day, from 1 to 31")
    try:
        until = date.fromisoformat(match["until"]) if match["until"] else None
    except ValueError:
        raise RecurrenceError("the last day of the recurrence rule is not a real day") from None
    every, unit = {"d": (count, "day"), "w": (7 * count, "day"), "m": (count, "month"), "y": (12 * count, "month")}[unit]
    return Rule(every, unit, weekday, day, until, bool(match["skip"]))


def _in_month(year: int, month: int, day: int) -> date:
    """This day of the month, or the last day of a shorter month."""
    return date(year, month, min(day, monthrange(year, month)[1]))


def _point(rule: Rule, due: date, number: int) -> date:
    """The first, second, ... point on the schedule after `due`."""
    if rule.unit == "day":
        first = rule.every if rule.weekday is None else (rule.weekday - due.weekday() - 1) % 7 + 1
        return due + timedelta(days=first + rule.every * (number - 1))
    # A task that was brought forward is still due on its day in the same month.
    if rule.day and _in_month(due.year, due.month, rule.day) > due:
        number -= 1
    years, month = divmod(due.month - 1 + rule.every * number, 12)
    return _in_month(due.year + years, month + 1, rule.day or due.day)


def next_due(recurrence: object, due: date, closed: date) -> date | None:
    """
    The due date of the instance after one that was due on `due` and closed on `closed`.

    None means that the rule has ended and no instance follows. The date can lie
    in the past: a missed point is still owed, unless the rule says "skip missed".
    """
    rule = parse_rule(recurrence)
    if type(due) is not date or type(closed) is not date:
        raise RecurrenceError("the due date and the closing day must be days")
    if rule.unit == "month" and rule.day is None and due.day > 28 and (rule.every % 12 or due.month == 2):
        raise RecurrenceError(f"not every month has a day {due.day}: the rule must say 'on day {due.day}'")
    last, number = rule.until or date.max, 1
    try:
        point = _point(rule, due, number)
        while rule.skip_missed and point <= min(closed, last):
            number += 1
            point = _point(rule, due, number)
    except (OverflowError, ValueError):
        if rule.until:  # what lies beyond the calendar also lies beyond the rule's last day
            return None
        raise RecurrenceError("the next date is beyond the calendar") from None
    return point if point <= last else None
