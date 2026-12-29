"""Named calendar approval route; payment remains in the normal daemon tick."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime
from typing import Any

import consent_email
import payment_approval
import payment_journal
from handler_base import title_matches_profile, valid_calendar_id


class OffSeriesError(RuntimeError):
    """The named event cannot safely be offered for approval."""


def _calendar_event(event_id: str, calendar_id: str | None = None) -> tuple[dict, str]:
    import monedula

    if not valid_calendar_id(event_id):
        raise OffSeriesError("invalid calendar event id")
    gws = shutil.which("gws")
    if not gws:
        raise OffSeriesError("calendar read failed: gws is unavailable")
    if calendar_id is None:
        calendars = monedula._gws_pages(gws, ["calendar", "calendarList", "list"], {})
        if calendars is None:
            raise OffSeriesError("calendar list read failed")
        ids = [str(c["id"]) for c in calendars
               if c.get("id") and c.get("accessRole") != "freeBusyReader"]
        if not ids:
            ids = ["primary"]
    else:
        ids = [calendar_id]
    found: list[tuple[dict, str]] = []
    for cal_id in ids:
        try:
            result = subprocess.run(
                [gws, "calendar", "events", "get", "--params",
                 json.dumps({"calendarId": cal_id, "eventId": event_id})],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OffSeriesError(f"calendar read failed: {type(exc).__name__}") from exc
        if result.returncode:
            errors = []
            for output in (result.stdout, result.stderr):
                try:
                    payload = json.loads(output)
                except (TypeError, ValueError):
                    continue
                if isinstance(payload, dict) and "error" in payload:
                    errors.append(payload["error"])
            if (len(errors) == 1 and isinstance(errors[0], dict)
                    and type(errors[0].get("code")) is int
                    and errors[0]["code"] == 404
                    and errors[0].get("status") == "NOT_FOUND"):
                continue
            raise OffSeriesError("calendar event read failed")
        try:
            event = json.loads(result.stdout)
        except ValueError as exc:
            raise OffSeriesError("calendar event read returned invalid JSON") from exc
        if not isinstance(event, dict) or event.get("id") != event_id:
            raise OffSeriesError("calendar event read returned the wrong event")
        found.append((event, cal_id))
    if not found:
        raise OffSeriesError("calendar event not found")
    if len(found) != 1:
        raise OffSeriesError("calendar event id is ambiguous across calendars")
    return found[0]


def _validated_event(handler: Any, event: dict) -> tuple[str, float]:
    import monedula

    if event.get("status") != "confirmed":
        raise OffSeriesError("calendar event status is not confirmed")
    if not title_matches_profile(handler.profile, event):
        raise OffSeriesError("calendar event does not match profile keywords")
    start = event.get("start")
    if not isinstance(start, dict):
        raise OffSeriesError("calendar event has no valid start")
    raw = start.get("dateTime") or start.get("date")
    try:
        started = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if started.tzinfo is None:
            from zoneinfo import ZoneInfo
            started = started.replace(tzinfo=ZoneInfo(monedula.MADRID_TZ))
    except (TypeError, ValueError) as exc:
        raise OffSeriesError("calendar event has no valid start") from exc
    now = monedula._now()
    if started > now:
        raise OffSeriesError("calendar event has not started")
    ended = monedula._event_end(event)
    if ended is None or ended > now:
        raise OffSeriesError("calendar event has not ended")
    session_date = consent_email.event_session_date({"event": event})
    if not session_date:
        raise OffSeriesError("calendar event has no session date")
    return session_date, ended.timestamp()


def raise_named_approval(profile_id: str, event_id: str) -> tuple[str, str]:
    """Raise one record and retain its event in the existing session journal."""
    from handlers import load_handlers
    import monedula

    if monedula._resolve_consent_channel()[0] != payment_approval.CHANNEL:
        raise OffSeriesError("signed payment approval channel is required")

    handlers = [h for h in load_handlers([]) if h.profile.entity_id == profile_id]
    if len(handlers) != 1 or not handlers[0].profile.calendar_keywords:
        raise OffSeriesError("active calendar payment profile not found")
    handler = handlers[0]
    if handler.profile.payment_type == "wise" and handler.profile.wise_reference:
        raise OffSeriesError("profile specifies a payment reference; this route permits no memo")
    event, calendar_id = _calendar_event(event_id)
    session_date, ended_at = _validated_event(handler, event)
    match = {"event": event, "summary": event.get("summary", ""),
             "_off_series_approval": True}
    items = consent_email.build_pending_items([(handler, [match])], session_date)
    if len(items) != 1:
        raise OffSeriesError("calendar event could not form an approval")
    item = items[0]
    payee = payment_approval.payee_display_name(handler)
    if not payee:
        raise OffSeriesError("profile payee is unresolved")
    path = consent_email.journal_path()
    with payment_journal.single_writer(path):
        blocked = payment_approval.blocking_same_payee_day(handler.name, session_date)
        if blocked:
            raise OffSeriesError(f"approval {blocked} already blocks this payee and date")
        # A paid session remains paid even if somebody later edits its
        # approval status. The existing journal is the effect record.
        from zoneinfo import ZoneInfo
        for prior_key, prior in payment_journal.load(path)["sessions"].items():
            if (not prior_key.startswith(f"{handler.name}:")
                    or not isinstance(prior, dict)
                    or prior.get("state") != payment_journal.SESSION_SETTLED):
                continue
            ended = prior.get("ended_at")
            if not isinstance(ended, (int, float)) or isinstance(ended, bool):
                raise OffSeriesError("settled session has an unknown date")
            try:
                prior_date = datetime.fromtimestamp(
                    ended, ZoneInfo(monedula.MADRID_TZ)
                ).date()
            except (OverflowError, OSError, ValueError) as exc:
                raise OffSeriesError("settled session has an unknown date") from exc
            if prior_date.isoformat() == session_date:
                raise OffSeriesError(f"paid session {prior_key} already blocks this date")
        key = payment_journal.session_key(handler.name, event_id)
        payment_journal.note_off_series(path, key, calendar_id, ended_at=ended_at)
        payment_approval.raise_request(item)
        entity = payment_approval.find_entity(item.obligation)
        if entity is None:
            raise payment_approval.ApprovalError("approval id did not read back")
        return entity["entity_id"], payment_approval.STATUS_AWAITING


def append_pending(triggered: list[tuple], handlers: list, *, calendar_ok: bool) -> None:
    """Give the normal consent/payment loop only journalled, live named events."""
    if not calendar_ok:
        return
    import monedula
    if monedula._resolve_consent_channel()[0] != payment_approval.CHANNEL:
        return  # this route requires the signed payment_approval answer
    data = payment_journal.load(consent_email.journal_path())
    by_name = {h.name: h for h in handlers}
    for key, entry in payment_journal.pending_sessions(data).items():
        calendar_id = entry.get("off_series_calendar_id")
        if calendar_id is None:
            continue
        if not valid_calendar_id(calendar_id) or ":" not in key:
            raise OffSeriesError("off-series journal entry is malformed")
        handler_name, event_id = key.split(":", 1)
        handler = by_name.get(handler_name)
        if handler is None:
            continue
        try:
            event, _ = _calendar_event(event_id, calendar_id)
            session_date, _ = _validated_event(handler, event)
        except OffSeriesError:
            continue  # cancelled, missing, or unreadable: never pay
        match = {"event": event, "summary": event.get("summary", ""),
                 "_off_series_approval": True}
        items = consent_email.build_pending_items([(handler, [match])], session_date)
        if len(items) != 1:
            continue
        record = payment_approval.find_record(items[0].obligation)
        if record is None or record.get("status") not in {
                payment_approval.STATUS_AWAITING, payment_approval.STATUS_APPROVED,
                payment_approval.STATUS_REJECTED}:
            continue
        for existing_handler, matches in triggered:
            if existing_handler.name == handler_name:
                if not any(consent_email.event_id_of(m) == event_id for m in matches):
                    matches.append(match)
                break
        else:
            triggered.append((handler, [match]))
