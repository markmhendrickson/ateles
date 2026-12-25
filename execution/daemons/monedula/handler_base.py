"""
handler_base.py — Abstract base class for Monedula payment handlers.

Each handler encapsulates a single recurring payment obligation that is
triggered by calendar events.  Subclasses implement three methods:

  matches(events)  → list of match dicts (one per triggered event)
  preview(match)   → human-readable preview string for Telegram
  execute(match)   → executes the payment, returns a result dict

The result dict returned by execute() must include at least:
  {
    "status":   "sent" | "funding_pending" | "submission_unknown" | "failed" | "manual_required",
    "handler":  <handler name>,
    ...handler-specific fields...
  }
"""

from __future__ import annotations

import abc
import logging
import re
import unicodedata
from datetime import date
from typing import Any

log = logging.getLogger(__name__)

STATUS_FUNDING_PENDING = "funding_pending"
STATUS_SUBMISSION_UNKNOWN = "submission_unknown"


MAX_CALENDAR_ID_LENGTH = 1024
NEUTRAL_SESSION_WORDS = frozenset({
    "session", "sesion", "sessio", "class", "clase", "classe",
    "phone", "telefono", "telefon", "present", "presencial", "persona", "in-person",
})


def valid_calendar_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and len(value) <= MAX_CALENDAR_ID_LENGTH
        and not any(unicodedata.category(char) == "Cc" for char in value)
    )


def valid_configured_series_id(value: Any) -> bool:
    return value is None or value == "" or valid_calendar_id(value)


def normalize_title_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value)
    value = "".join(char for char in value if unicodedata.category(char) not in {"Cf", "Cc"})
    value = unicodedata.normalize("NFKD", value.casefold())
    return "".join(char for char in value if not unicodedata.combining(char))


def event_matches_profile(profile: Any, event: dict) -> bool:
    """Match an event's title and, when configured, its exact series identity."""
    if not isinstance(event, dict):
        return False
    series_id = getattr(profile, "calendar_recurring_event_id", "")
    if not valid_configured_series_id(series_id):
        return False
    if not title_matches_profile(profile, event):
        return False
    if not series_id:
        start = event.get("start")
        return (
            isinstance(start, dict)
            and isinstance(start.get("dateTime"), str)
            and bool(start["dateTime"])
        )
    event_id = event.get("id")
    if not valid_calendar_id(event_id):
        return False
    # Presence, not value: a present recurringEventId (even null or blank) is recurrence
    # metadata and must be a valid id equal to the series id; only a missing field means
    # the event could be the series parent itself.
    if "recurringEventId" in event:
        recurring = event["recurringEventId"]
        return valid_calendar_id(recurring) and recurring == series_id
    return event_id == series_id


def title_matches_profile(profile: Any, event: dict) -> bool:
    """Use keyword substring for a bound series, plain titles otherwise."""
    if not isinstance(event, dict):
        return False
    summary = event.get("summary")
    keywords = getattr(profile, "calendar_keywords", None)
    series_id = getattr(profile, "calendar_recurring_event_id", "")
    if (
        not isinstance(summary, str) or not isinstance(keywords, (list, tuple))
        or not keywords or not valid_configured_series_id(series_id)
        or any(not isinstance(keyword, str) or not keyword.strip() for keyword in keywords)
    ):
        return False

    if series_id:
        lowered_summary = summary.lower()
        return any(
            keyword.lower() in lowered_summary
            for keyword in keywords
        )

    if invalid_unbound_keyword_position(keywords) is not None:
        return False
    normalized_keywords = {normalize_title_text(keyword) for keyword in keywords}

    # Trim only the edges after compatibility normalization. Invisible controls
    # inside the remaining title could join words, so reject them below.
    summary = unicodedata.normalize("NFKC", summary).strip()
    if any(
        not (char.isalpha() or char.isspace() or char == "-" or unicodedata.category(char).startswith("M"))
        or unicodedata.category(char) in {"Cf", "Cc"}
        for char in summary
    ):
        return False
    title = normalize_title_text(summary)
    tokens = title.split()
    if not tokens or any(
        not token.isalpha() and token != "in-person" for token in tokens
    ):
        return False

    return bool(normalized_keywords.intersection(tokens)) and all(
        token in normalized_keywords or token in NEUTRAL_SESSION_WORDS for token in tokens
    )


def invalid_unbound_keyword_position(keywords: Any) -> int | None:
    """Return the one-based position of the first invalid plain-title keyword."""
    if not isinstance(keywords, (list, tuple)):
        return 1
    for position, keyword in enumerate(keywords, 1):
        if not isinstance(keyword, str) or not keyword or any(
            not (char.isalpha() or unicodedata.category(char).startswith("M"))
            for char in keyword
        ):
            return position
        folded = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", keyword).casefold())
        if not "".join(char for char in folded if not unicodedata.combining(char)).isalpha():
            return position
    return None


def matching_events(profile: Any, events: list[dict]) -> list[dict]:
    """Return every matching event in calendar input order."""
    return [event for event in events if event_matches_profile(profile, event)]


def valid_due_date(raw: Any) -> bool:
    """Accept only a real calendar date in the exact YYYY-MM-DD form."""
    if not isinstance(raw, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw) is None:
        return False
    try:
        date.fromisoformat(raw)
    except ValueError:
        return False
    return True


def due_date_matches(profile: Any, name: str) -> list[dict]:
    """Match a one-off due today or earlier; malformed dates never fire."""
    raw = profile.due_date
    if not valid_due_date(raw):
        log.warning(
            f"[{name}] invalid due_date {raw!r} (expected YYYY-MM-DD) — not matching"
        )
        return []
    due = date.fromisoformat(raw)

    today = date.today()
    if due > today:
        log.info(f"[{name}] due {due.isoformat()}, not yet due — skipping.")
        return []

    overdue_days = (today - due).days
    log.info(
        f"[{name}] one-off payment due {due.isoformat()}"
        + (f" ({overdue_days}d overdue)" if overdue_days else " (today)")
    )
    return [
        {
            "trigger": "due_date",
            "due_date": due.isoformat(),
            "overdue_days": overdue_days,
            "summary": profile.label,
        }
    ]


class PaymentHandler(abc.ABC):
    """Abstract base class for Monedula payment handlers."""

    # Short identifier used in Telegram replies (e.g. "yoga", "therapy").
    name: str = ""

    @abc.abstractmethod
    def matches(self, events: list[dict]) -> list[dict]:
        """
        Inspect yesterday's calendar events and return a list of match dicts
        for each event that triggers this handler.  Return an empty list if
        no payment is due.

        Each match dict may carry arbitrary data that preview() and execute()
        need (e.g. event title, date, contact details).  At minimum it should
        include {"event": <original event dict>}.
        """

    @abc.abstractmethod
    def preview(self, match: dict) -> str:
        """
        Return a short human-readable preview string that will be embedded in
        the Telegram payment-check message (no leading newline, no trailing
        newline).
        """

    @abc.abstractmethod
    def execute(self, match: dict) -> dict[str, Any]:
        """
        Execute the payment described by *match*.

        Must return a dict with at least:
          {
            "status":  "sent" | "funding_pending" | "submission_unknown" | "failed" | "manual_required",
            "handler": self.name,
          }
        Additional fields are handler-specific (e.g. txid, transfer_id, iban).
        """
