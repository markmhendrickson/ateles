#!/usr/bin/env python3
"""
Monedula — Daily Payments Daemon
Named after Corvus monedula (jackdaw — moneta = money).

Runs once per day via launchd StartCalendarInterval.
Checks Google Calendar for yesterday's sessions that trigger payment obligations,
sends a Telegram preview, waits for operator approval, executes payments, and
sends a Telegram confirmation.

Usage:
  python3 monedula.py
  python3 monedula.py raise-off-series <profile-id> <event-id>
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import types
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

# Cloudflare fronts the hosted Neotoma instance and blocks urllib's default
# User-Agent with a 1010 "browser signature" 403. Any explicit UA passes.
NEOTOMA_USER_AGENT = "ateles-neotoma-sync/1.0"

# ---------------------------------------------------------------------------
# Bootstrap: load env from ~/.config/neotoma/.env before anything else.
# (launchd does not source shell profiles)
# ---------------------------------------------------------------------------

_NEOTOMA_ENV_FILE = Path.home() / ".config" / "neotoma" / ".env"
if _NEOTOMA_ENV_FILE.exists():
    for _line in _NEOTOMA_ENV_FILE.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

# ---------------------------------------------------------------------------
# lib/notify integration (path bootstrap required before import)
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from lib.daemon_runtime.logging_setup import configure_daemon_logging  # noqa: E402
from lib.daemon_runtime.task_lifecycle import is_backlog  # noqa: E402
from handlers.wise_transfer import WiseTransferHandler  # noqa: E402
from handler_base import STATUS_FUNDING_PENDING, STATUS_SUBMISSION_UNKNOWN  # noqa: E402

# The notifier is built lazily and RETRIED on every use while it is missing.
# It used to be built once at import with the failure swallowed, so a Neotoma
# or import failure at daemon start left it None and every later alert (payment
# approval raised / stale / held / rejected) was dropped until a restart.
_notifier: Any = None

# Set when an alert of WARN priority or above could not be handed to a working
# transport this process. Read by the entrypoint to turn a run that could not
# alert into a non-zero exit, and persisted as a streak in the gate-health file.
_notify_undeliverable = False


def _payment_journal_alert(detail: str) -> str:
    """Use fixed alert text; journal errors may contain private path details."""
    from payment_journal import MISSING_AFTER_FIRST_USE, NOT_INITIALIZED

    if detail == NOT_INITIALIZED:
        return (
            "monedula: payment journal not initialized "
            "(payment_journal_unreadable). No payment will execute. "
            "Reconcile against the chain and wallet, then initialize the journal."
        )

    if detail == MISSING_AFTER_FIRST_USE:
        return (
            "monedula: payment journal missing after first use "
            "(payment_journal_unreadable). No payment will execute. "
            "Reconcile against the chain and wallet before restoring the journal."
        )
    return (
        "monedula: payment journal could not be read or written "
        "(payment_journal_unreadable). No further payment will execute "
        "until it is readable. Inspect the journal before anything is paid."
    )


def _payment_journal_alert_key(detail: str) -> str:
    from payment_journal import MISSING_AFTER_FIRST_USE, NOT_INITIALIZED

    return (
        "monedula:payment_journal_missing"
        if detail in (MISSING_AFTER_FIRST_USE, NOT_INITIALIZED)
        else _CONSENT_CHANNEL_DEDUPE_KEY
    )


def _payment_terms_current(item: Any, label: str) -> bool:
    """Require the live handler to match the obligation shown for consent."""
    from consent_email import obligation_key

    current = obligation_key(item.handler, item.payment_date, item.match_id)
    if current == item.obligation:
        return True
    log.warning(
        f"consent_terms_changed {label} — approval does not cover the "
        "current payment terms; holding and re-requesting."
    )
    _notify(
        f"monedula: approval no longer covers {item.handler_name} "
        f"session {item.payment_date} [{str(item.obligation)[:12]}]: "
        "the payee, amount, or currency changed after you approved it. Nothing "
        "was paid; a fresh request is raised on the current terms.",
        priority="blocker",
        dedupe_key=f"monedula:payment_terms_changed:{item.obligation}",
        email_eligible=True,
    )
    return False


def _payment_preflight_safe(handler: Any, match: Any, label: str) -> bool:
    """Run the handler's live safety preflight before recording intent."""
    preflight = getattr(handler, "preflight", None)
    if not callable(preflight):
        return True
    try:
        preflight(match)
    except Exception as exc:
        log.error(f"payment_preflight_failed {label}: {exc}")
        _notify(
            f"monedula: payment held for {handler.name} — preflight "
            "failed (see the daemon log). No transfer was attempted; "
            "fix the payee and it retries.",
            priority="blocker",
            dedupe_key=f"monedula:preflight:{handler.name}",
            email_eligible=True,
        )
        return False
    return True


def _get_notifier() -> Any:
    """Return the Notifier, building it now if a prior attempt failed."""
    global _notifier
    if _notifier is not None:
        return _notifier
    try:
        from lib.notify import Notifier  # noqa: E402

        _notifier = Notifier.from_neotoma()
    except Exception as exc:  # noqa: BLE001 — retried on the next call
        log.error(
            f"operator notifier could not be built ({type(exc).__name__}); "
            "will retry on the next alert"
        )
        _notifier = None
    return _notifier


def _mark_notify_undeliverable(priority: str) -> None:
    global _notify_undeliverable
    if priority.lower() == "info":
        return False  # INFO is dropped by the Notifier by design; nothing was lost
    _notify_undeliverable = True


def _notify(
    message: str,
    priority: str = "info",
    dedupe_key: str | None = None,
    email_eligible: bool = True,
) -> bool:
    """Send via lib/notify. A failure to deliver is logged at ERROR, never silent.

    ``dedupe_key``, when given, is forwarded to Notifier.send() so a
    repeating, still-open condition notifies once instead of on every tick
    (ateles#1127). See ``_clear_notify_dedupe`` to release a key once the
    condition resolves.

    ``email_eligible=False`` keeps the alert on Telegram/Apprise but out of
    the operator's inbox, for a notification he cannot act on from the
    message body alone (ateles#1127) — the underlying condition still has a
    durable Neotoma record via the escalation entity this daemon files
    separately.

    Failures log only a length and hash of the message (it can carry payee-
    identifying profile labels), never its text.
    """
    notifier = _get_notifier()
    if notifier is None:
        _mark_notify_undeliverable(priority)
        log.error(
            "operator alert could not be delivered (no notifier available): "
            f"{_alert_ref(message)}"
        )
        return False
    try:
        from lib.notify import Priority

        has_transport = getattr(notifier, "has_transport", None)
        if callable(has_transport) and not has_transport(
            email_eligible=email_eligible
        ):
            _mark_notify_undeliverable(priority)
            log.error(
                "operator alert could not be delivered (notifier has no working "
                f"transport): {_alert_ref(message)}"
            )
            return False
        p = getattr(Priority, priority.upper(), Priority.INFO)
        was_open = False
        if dedupe_key:
            is_open = getattr(notifier, "is_dedupe_open", None)
            was_open = bool(is_open(dedupe_key)) if callable(is_open) else False
        delivered = notifier.send(
            message,
            priority=p,
            handler="monedula",
            dedupe_key=dedupe_key,
            email_eligible=email_eligible,
        )
        # send() returns False for a real delivery failure as well as for a
        # deduped repeat, a silence-window hold and a dropped INFO. BLOCKER and
        # CRITICAL are never held or dropped, so False there is a failure
        # unless this call was a suppressed repeat of an already-reported key.
        if (
            delivered is False
            and priority.lower() in ("blocker", "critical")
            and not was_open
        ):
            _mark_notify_undeliverable(priority)
            log.error(
                "operator alert was not delivered by the notifier: "
                f"{_alert_ref(message)}"
            )
        return bool(delivered or was_open)
    except Exception as exc:
        _mark_notify_undeliverable(priority)
        log.error(
            f"operator alert could not be delivered ({type(exc).__name__}): "
            f"{_alert_ref(message)}"
        )
        return False


# The lowest priority the Notifier actually delivers is WARN: INFO is dropped
# there unconditionally (lib/notify/notifier.py, _send_locked), so the "payment
# sent" confirmation is sent as WARN, not INFO.
_OUTCOME_CATEGORIES = {"sent", STATUS_FUNDING_PENDING, STATUS_SUBMISSION_UNKNOWN,
                       "manual_required", "failed",
                       "not_submitted", "funding_rejected", "funds_refunded", "cancelled"}


def _outcome_alert(item: Any, result: Any) -> tuple[str, str]:
    """(priority, body) telling the operator what became of an approved payment.

    Fixed fields only: handler, session date, amount, currency, the obligation's
    short id and one fixed outcome category (sent / manual_required / failed /
    unreported). The result's free-text ``error`` and any payee detail stay in
    the daemon log; third-party error text is unbounded and cannot be scrubbed
    reliably, so none of it is copied into an alert. Only ``sent`` reads as paid.
    """
    from consent_email import CURRENCY

    status = (
        str(result.get("status") or "").strip().lower()
        if isinstance(result, dict)
        else ""
    )
    category = status if status in _OUTCOME_CATEGORIES else "unreported"
    who = (
        f"{item.handler_name} session {item.payment_date} "
        f"{item.amount_eur} {CURRENCY} [{str(item.obligation)[:12]}]"
    )
    if category == "sent":
        return "warn", f"monedula: payment SENT for {who}."
    if category == STATUS_FUNDING_PENDING:
        return (
            "blocker",
            f"monedula: payment submitted; not confirmed; do not pay again for {who}. "
            "The existing Wise transfer will be checked on later ticks.",
        )
    if category == STATUS_SUBMISSION_UNKNOWN:
        return (
            "blocker",
            f"monedula: Wise submission outcome unknown for {who}; do not pay again. "
            "Check Wise Activity by date, amount and reference. Monedula cannot "
            "check automatically without a transfer ID.",
        )
    if category == "not_submitted":
        import payment_journal
        return ("blocker", f"monedula: payment not submitted for {who}; no payment was made. "
                + payment_journal.REPLACEMENT_HOLD_MESSAGE)
    if category in ("funds_refunded", "cancelled"):
        import payment_journal
        outcome = "funds were returned" if category == "funds_refunded" else "transfer was cancelled"
        return ("blocker", f"monedula: Wise {outcome} for {who}. "
                + payment_journal.REPLACEMENT_HOLD_MESSAGE)
    if category == "funding_rejected":
        return ("blocker", f"monedula: Wise rejected funding for {who}. "
                "The transfer exists; Monedula will check it. Do not pay again.")
    if category == "manual_required":
        return (
            "blocker",
            f"monedula: payment NOT made for {who}: manual payment required. "
            "Nothing was sent; pay it by hand using the payee details in the "
            "payment profile (not repeated here). It will not be retried "
            "automatically. Details are in the daemon log.",
        )
    return (
        "blocker",
        f"monedula: payment did NOT complete for {who} (outcome: {category}). "
        "Check the rail before paying by hand; it will not be retried "
        "automatically. Details are in the daemon log.",
    )


def _clear_notify_dedupe(dedupe_key: str) -> None:
    """Release a dedupe key once its condition has resolved. Never raises."""
    notifier = _get_notifier()
    if notifier is None:
        return
    try:
        notifier.clear_dedupe(dedupe_key)
    except Exception:
        pass


def _notify_series_mismatches(handler: Any, events: list[dict], fallback_date: str) -> None:
    """Report keyword hits outside a configured series once per profile/day."""
    from consent_email import event_session_date
    from handler_base import event_matches_profile, title_matches_profile

    profile = getattr(handler, "profile", None)
    series_id = getattr(profile, "calendar_recurring_event_id", "")
    if not series_id:
        _notify_unmatched_titles(handler, events)
        return
    counts: dict[str, int] = {}
    for event in events:
        if title_matches_profile(profile, event) and not event_matches_profile(profile, event):
            event_date = (
                event_session_date({"event": event})
                or event_session_date({"event": {"start": event.get("end")}})
                or fallback_date
            )
            counts[event_date] = counts.get(event_date, 0) + 1
    profile_key = hashlib.sha256(
        f"{handler.name}|{series_id}".encode()
    ).hexdigest()[:16]
    for event_date, count in counts.items():
        _notify(
            f"monedula: no payment approval was raised for {count} event(s) "
            f"on {event_date} whose title matches {profile.label} but are not in "
            "its configured calendar series; if one should be paid, check "
            "the profile's series id.",
            priority="warn",
            dedupe_key=f"monedula:series_mismatch:{profile_key}:{event_date}",
        )


def _notify_unmatched_titles(handler: Any, events: list[dict]) -> None:
    """Record and report timed keyword hits rejected by the plain-title rule."""
    import payment_journal
    from consent_email import journal_path
    from handler_base import (
        invalid_unbound_keyword_position, normalize_title_text, title_matches_profile,
        valid_calendar_id,
    )

    profile = handler.profile
    keywords = profile.calendar_keywords
    if invalid_unbound_keyword_position(keywords) is not None:
        return
    for event in events:
        if not isinstance(event, dict):
            continue
        start = event.get("start")
        summary = event.get("summary")
        event_id = event.get("id")
        if (not isinstance(start, dict) or not isinstance(start.get("dateTime"), str)
                or not start["dateTime"] or not isinstance(summary, str)
                or not valid_calendar_id(event_id)):
            continue
        normalized_summary = normalize_title_text(summary)
        if not any(normalize_title_text(keyword) in normalized_summary for keyword in keywords):
            continue
        if title_matches_profile(profile, event):
            continue
        if payment_journal.note_unmatched_title(journal_path(), event_id):
            delivered = _notify(
                f"monedula: event {event_id} was not matched: the title is not in the plain "
                "form required for automatic matching (for example, extra words, punctuation, "
                "or characters that cannot be seen). Edit the event title to the plain form, "
                "or approve this payment manually.",
                priority="warn",
                dedupe_key=f"monedula:unmatched_title:{event_id}",
            )
            if delivered:
                payment_journal.mark_unmatched_title_notified(journal_path(), event_id)


def _notify_invalid_plain_keywords(strandings: list) -> None:
    """Report each invalid unbound profile once during this tick."""
    from strandings import REASON_BAD_PLAIN_KEYWORD

    seen = set()
    for stranded in strandings:
        if stranded.reason != REASON_BAD_PLAIN_KEYWORD or stranded.entity_id in seen:
            continue
        seen.add(stranded.entity_id)
        _notify(
            f"monedula: payment profile {stranded.entity_id} has invalid calendar keyword "
            f"{stranded.detail} Use one single-word keyword per entry for an unbound profile.",
            priority="warn",
        )


# Stable dedupe key for the consent-channel-timeout alert (ateles#1127). Must
# NOT vary per tick — no timestamp, no streak count, no pending-handler list —
# or it defeats the dedupe the same way a changing message would. Scoped to
# "monedula" + the condition name; the streak/handlers/detail still appear in
# the message body and in the escalation entity, just not in the key.
_CONSENT_CHANNEL_DEDUPE_KEY = "monedula:consent_channel_failed"

# Same shape, different condition: a calendar-fetch outage also re-evaluates
# on every ~15-minute tick with no dedupe today. Not observed to have fired
# in the 2026-09-13..09-20 email audit, but the retry loop is identical in
# structure to the consent-channel case, so it gets the same key discipline
# rather than being left to reproduce the failure later (ateles#1127).
_CALENDAR_FETCH_DEDUPE_KEY = "monedula:calendar_fetch_failed"


# Activity-log channel (CyphorhinusBot observation feed).
try:
    from lib.activity import ActivityLogger  # noqa: E402

    _activity: "ActivityLogger | None" = ActivityLogger(agent="monedula")
except Exception:
    _activity = None


# ---------------------------------------------------------------------------
# Constants / paths
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent  # ateles repo root
LOG_DIR = Path.home() / "Library" / "Logs" / "ateles"
LOG_FILE = LOG_DIR / "monedula.log"
STATE_FILE = Path(__file__).parent / ".monedula_last_run"

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_ALLOWED_USER_ID = os.environ.get("TELEGRAM_ALLOWED_USER_ID", "")
# Telegram update offset. A module constant rather than an inline path so tests
# can isolate it: two tests reusing an update_id would otherwise consume each
# other's message, and an empty poll reads as "no reply" — the same outcome a
# working guard produces, which would let stale state pass for a passing test.
TG_OFFSET_FILE = Path(__file__).parent / ".monedula_tg_offset"
# TELEGRAM_TOPIC_MONEDULA is the thread ID for Monedula notifications.
# Legacy alias: TELEGRAM_TOPIC_PAYMENTS is also accepted for backwards compatibility.
TELEGRAM_TOPIC_MONEDULA = os.environ.get(
    "TELEGRAM_TOPIC_MONEDULA", ""
) or os.environ.get("TELEGRAM_TOPIC_PAYMENTS", "")
NEOTOMA_BEARER_TOKEN = os.environ.get("NEOTOMA_BEARER_TOKEN", "")
NEOTOMA_BASE_URL = os.environ.get("NEOTOMA_BASE_URL", "")

# N consecutive polls with zero approvals (channel failures, not declines) that
# trip the dead-gate alarm (ateles#554). A daily schedule means N=3 is ~3 days
# of a channel that cannot deliver a reply at all — long enough that a single
# transient blip does not page, short enough that it cannot go unnoticed for
# the ten weeks the real incident ran.
MONEDULA_DEAD_GATE_THRESHOLD = int(os.environ.get("MONEDULA_DEAD_GATE_THRESHOLD", "3"))
GATE_HEALTH_FILE = Path(__file__).parent / ".monedula_gate_health"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOG_DIR.mkdir(parents=True, exist_ok=True)


# Rotating + repeat-suppressing (lib/daemon_runtime/logging_setup.py):
# unbounded retry logging filled a 926 GB disk on 2026-08-18.
log = configure_daemon_logging("monedula", also_stdout=True)

# ---------------------------------------------------------------------------
# Idempotency guard
# ---------------------------------------------------------------------------


def _require_base_url() -> str:
    """Return NEOTOMA_BASE_URL, or raise with a directly actionable message.

    Deliberately has NO localhost default: local hosting was retired
    2026-08-04, so a fallback would point every write at a dead port and fail
    silently rather than loudly.
    """
    if not NEOTOMA_BASE_URL:
        raise RuntimeError(
            'NEOTOMA_BASE_URL is not set. It must point at the Neotoma instance (e.g. https://neotoma.markmhendrickson.com). Local hosting was retired 2026-08-04 and http://localhost:9180 no longer serves anything, so there is deliberately no default: a silent fallback would send writes at a dead port. Under launchd the plist supplies this; for an ad-hoc run, export it or source ~/.config/neotoma/.env first.'
        )
    return NEOTOMA_BASE_URL.rstrip("/")


def _check_already_ran_today() -> bool:
    """Return True if this daemon already ran today (idempotency guard)."""
    if STATE_FILE.exists():
        contents = STATE_FILE.read_text().strip()
        if contents == date.today().isoformat():
            return True
    return False


def _mark_ran_today() -> None:
    STATE_FILE.write_text(date.today().isoformat())


def _clear_run_state() -> None:
    if STATE_FILE.exists():
        STATE_FILE.unlink()


# ---------------------------------------------------------------------------
# Calendar: fetch yesterday's events
# ---------------------------------------------------------------------------


def _yesterday() -> date:
    return date.today() - timedelta(days=1)


MADRID_TZ = "Europe/Madrid"

# Sessions that ended within this many hours are evaluated on every tick.
DEFAULT_SESSION_WINDOW_HOURS = 24.0
# A still-pending session widens the lookback so it can be rebuilt from the
# calendar; never further back than this.
MAX_LOOKBACK_HOURS = 14 * 24.0


def _now():
    """Current time, timezone-aware. Patched in tests."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _session_window_hours() -> float:
    raw = (os.environ.get("MONEDULA_SESSION_WINDOW_HOURS") or "").strip()
    if raw:
        try:
            value = float(raw)
            if 0 < value <= MAX_LOOKBACK_HOURS:
                return value
        except ValueError:
            pass
        log.warning(
            f"MONEDULA_SESSION_WINDOW_HOURS={raw!r} invalid — using "
            f"{DEFAULT_SESSION_WINDOW_HOURS}"
        )
    return DEFAULT_SESSION_WINDOW_HOURS


def _event_end(event: dict):
    """Aware end time of an event, or None when it carries none.

    An all-day event ends at the start of the (exclusive) end date in Madrid.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    end = event.get("end")
    if not isinstance(end, dict):
        return None
    try:
        if end.get("dateTime"):
            dt = datetime.fromisoformat(str(end["dateTime"]).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo(MADRID_TZ))
            return dt
        if end.get("date"):
            return datetime.fromisoformat(str(end["date"])[:10]).replace(
                tzinfo=ZoneInfo(MADRID_TZ)
            )
    except ValueError:
        return None
    return None


def _pending_lookback_hours(now) -> float:
    """Hours back to the oldest still-pending session, so it stays visible."""
    try:
        import payment_journal
        from consent_email import journal_path

        data = payment_journal.load(journal_path())
    except Exception:
        return 0.0
    oldest = None
    for entry in payment_journal.pending_sessions(data).values():
        ended = entry.get("ended_at")
        if isinstance(ended, (int, float)) and (oldest is None or ended < oldest):
            oldest = ended
    if oldest is None:
        return 0.0
    return max(0.0, (now.timestamp() - oldest) / 3600.0 + 1.0)


def _gws_json(gws: str, args: list[str], params: dict) -> dict | None:
    """One gws call. None on any failure (never an empty result)."""
    try:
        result = subprocess.run(
            [gws, *args, "--params", json.dumps(params)],
            capture_output=True,
            text=True,
            timeout=30,
            env=os.environ,
        )
        if result.returncode != 0:
            log.error(f"gws {' '.join(args)} failed: {result.stderr.strip()[:300]}")
            return None
        data = json.loads(result.stdout)
        if not isinstance(data, dict):
            log.error(f"gws {' '.join(args)} returned unexpected shape")
            return None
        return data
    except json.JSONDecodeError as exc:
        log.error(f"Failed to parse gws output: {exc}")
        return None
    except Exception as exc:
        log.error(f"Calendar fetch error: {exc}")
        return None


def _gws_pages(gws: str, args: list[str], params: dict) -> list[dict] | None:
    """All items across pages; None if any page fails."""
    items: list[dict] = []
    page = ""
    for _ in range(50):
        page_params = dict(params)
        if page:
            page_params["pageToken"] = page
        data = _gws_json(gws, args, page_params)
        if data is None:
            return None
        items.extend(i for i in (data.get("items") or []) if isinstance(i, dict))
        page = data.get("nextPageToken") or ""
        if not page:
            return items
    log.error(f"gws {' '.join(args)}: too many pages")
    return None


def fetch_recent_events(lookback_hours: float | None = None) -> list[dict] | None:
    """Events, from EVERY calendar on the list, that have already ended within
    the lookback window (Europe/Madrid).

    agent_policy ent_191732791f866fd8262b27cd: read ``calendarList list`` then
    ``events list`` per calendar id, never just ``primary``.

    Returns None on FAILURE, which is distinct from [] meaning "no sessions".
    A failure reading ANY one calendar fails the whole fetch: a calendar that
    could not be read must not look like a calendar with no sessions. Callers
    must not treat a failed fetch as an empty day (the 2026-07-30 therapy
    session went unnotified and unpaid that way). Events are de-duplicated by
    id across calendars.
    """
    import shutil
    from datetime import timedelta as _td
    from zoneinfo import ZoneInfo

    gws = shutil.which("gws")
    if not gws:
        log.error("gws CLI not found in PATH — cannot check calendar")
        return None

    now = _now()
    hours = lookback_hours if lookback_hours is not None else _session_window_hours()
    hours = min(max(hours, _pending_lookback_hours(now)), MAX_LOOKBACK_HOURS)
    start = now - _td(hours=hours)
    madrid = ZoneInfo(MADRID_TZ)

    calendars = _gws_pages(gws, ["calendar", "calendarList", "list"], {})
    if calendars is None:
        return None
    ids = [
        str(c["id"])
        for c in calendars
        if c.get("id") and c.get("accessRole") != "freeBusyReader"
    ]
    if not ids:
        ids = ["primary"]

    seen: set[str] = set()
    out: list[dict] = []
    for cal_id in ids:
        params = {
            "calendarId": cal_id,
            "singleEvents": True,
            "orderBy": "startTime",
            "timeMin": start.astimezone(madrid).isoformat(),
            "timeMax": now.astimezone(madrid).isoformat(),
            "timeZone": MADRID_TZ,
        }
        items = _gws_pages(gws, ["calendar", "events", "list"], params)
        if items is None:
            log.error(
                "Calendar read FAILED for one calendar — failing the whole fetch "
                "rather than treating it as having no sessions."
            )
            return None
        for item in items:
            if item.get("status") == "cancelled":
                continue
            ended = _event_end(item)
            if ended is not None and not (start <= ended <= now):
                continue  # not yet ended, or ended before the window
            eid = str(item.get("id") or "")
            if eid:
                if eid in seen:
                    continue
                seen.add(eid)
            out.append(item)
    log.info(
        f"Fetched {len(out)} ended calendar event(s) from {len(ids)} calendar(s) "
        f"over the last {hours:.1f}h"
    )
    return out


def fetch_yesterday_events() -> list[dict] | None:
    """Historical name, kept because the tick calls it: returns the ended
    sessions in the rolling window (see :func:`fetch_recent_events`), not
    calendar-yesterday. None on failure, [] for a genuinely empty window."""
    return fetch_recent_events()


# ---------------------------------------------------------------------------
# Neotoma: fetch due payment tasks
# ---------------------------------------------------------------------------


def _fetch_entity_by_id(entity_id: str) -> dict | None:
    """Fetch a single entity (with snapshot) by ID from Neotoma. None on error."""
    base_url = _require_base_url()
    is_loopback = "localhost" in base_url or "127.0.0.1" in base_url
    try:
        url = f"{base_url}/entities/{entity_id}"
        headers = {"Accept": "application/json"}
        if NEOTOMA_BEARER_TOKEN and not is_loopback:
            headers["Authorization"] = f"Bearer {NEOTOMA_BEARER_TOKEN}"
        req = urllib.request.Request(url, headers=headers)
        req.add_header("User-Agent", NEOTOMA_USER_AGENT)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        log.warning(f"Neotoma entity fetch failed for {entity_id}: {exc}")
        return None


def fetch_due_payment_tasks(handlers: list | None = None) -> list[dict]:
    """
    Return the payment tasks that are due today or overdue, scoped STRICTLY to
    the tasks explicitly linked to active payment profiles via
    `profile.neotoma_task_id`.

    This is deliberately NOT a keyword/domain scan of the whole task corpus —
    that produced false positives (any finance-domain or BTC-mentioning task).
    Only tasks a payment profile actually points at are payment tasks.

    Returns a list of task dicts (each the raw entity with a 'snapshot').
    Falls back to empty list on any error or if no handlers/links exist.
    """
    if not NEOTOMA_BASE_URL:
        log.warning("NEOTOMA_BASE_URL not set — skipping task scan")
        return []

    if not handlers:
        log.info("No payment handlers — skipping linked-task scan.")
        return []

    today = date.today().isoformat()

    # Collect the canonical task IDs declared by active payment profiles.
    task_ids: list[str] = []
    for h in handlers:
        tid = getattr(getattr(h, "profile", None), "neotoma_task_id", "") or ""
        tid = tid.strip()
        if tid and tid not in task_ids:
            task_ids.append(tid)

    if not task_ids:
        log.info("No payment profiles declare a neotoma_task_id — no linked tasks.")
        return []

    def _fields(task: dict) -> dict:
        return task.get("snapshot") or task.get("fields") or task

    due_tasks: list[dict] = []
    for tid in task_ids:
        entity = _fetch_entity_by_id(tid)
        if not entity:
            continue
        fields = _fields(entity)
        # A task planning parked in the backlog is kept but reminds nobody.
        if is_backlog(fields.get("status")):
            continue
        due = str(fields.get("due_date") or "")
        if due and due[:10] <= today:
            due_tasks.append(entity)

    log.info(
        f"Neotoma linked-task scan: {len(task_ids)} profile task(s) checked, "
        f"{len(due_tasks)} due today or overdue"
    )
    for t in due_tasks:
        fields = _fields(t)
        log.debug(
            f"  Task: {fields.get('title') or fields.get('name')!r} due={fields.get('due_date')!r}"
        )

    return due_tasks


def _task_to_preview_item(task: dict) -> dict:
    """
    Convert a Neotoma task entity into a generic preview item dict
    compatible with the preview builder.
    """
    fields = task.get("snapshot") or task.get("fields") or task
    name = str(fields.get("title") or fields.get("name") or "(unnamed task)")
    due = str(fields.get("due_date") or "")
    description = str(fields.get("description") or "")
    entity_id = task.get("entity_id") or task.get("id") or ""
    return {
        "source": "task",
        "name": name,
        "due_date": due,
        "description": description,
        "entity_id": entity_id,
    }


# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TelegramPreview:
    message_id: int
    sent_at: int


def telegram_send(text: str) -> TelegramPreview | None:
    """
    Send a Telegram message via the shared Node.js send.mjs helper,
    falling back to telegram-send CLI. Only a verified Telegram response
    supplies a receipt; the CLI fallback cannot authorize an approval poll.
    """
    import shutil

    node = shutil.which("node")
    send_script = PROJECT_ROOT / "execution" / "lib" / "telegram" / "send.mjs"
    if node and send_script.exists():
        try:
            args = [node, str(send_script), "--text", text, "--json"]
            if TELEGRAM_TOPIC_MONEDULA:
                args += ["--topic", TELEGRAM_TOPIC_MONEDULA]
            completed = subprocess.run(
                args, timeout=15, capture_output=True, env=os.environ, check=True
            )
            response = json.loads(completed.stdout)
            result = response.get("result") if response.get("ok") is True else None
            result = result if isinstance(result, dict) else {}
            message_id = result.get("message_id")
            sent_at = result.get("date")
            if (type(message_id) is int and message_id > 0
                    and type(sent_at) is int and sent_at > 0
                    and str((result.get("chat") or {}).get("id")) == TELEGRAM_CHAT_ID):
                return TelegramPreview(message_id, sent_at)
            log.error("Telegram send receipt is incomplete; approval will be held")
            return None
        except Exception as exc:
            log.warning(f"send.mjs failed ({type(exc).__name__}); trying fallback")

    telegram_cmd = shutil.which("telegram-send")
    if telegram_cmd:
        try:
            subprocess.run(
                [telegram_cmd, text], timeout=15, capture_output=True, env=os.environ
            )
        except Exception as exc:
            log.warning(f"telegram-send fallback failed: {exc}")
    return None


def telegram_long_poll_once(timeout_sec: int = 120) -> str | None:
    """
    Long-poll Telegram getUpdates for one incoming message from the allowed user
    in the correct chat.

    Returns the message text (stripped) if a matching message arrives within
    timeout_sec, or None on timeout.

    Uses a file-based offset tracker to avoid reprocessing old messages.
    """
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set — cannot poll")
        return None

    offset_file = TG_OFFSET_FILE
    offset = 0
    if offset_file.exists():
        try:
            offset = int(offset_file.read_text().strip())
        except ValueError:
            offset = 0

    deadline = time.monotonic() + timeout_sec
    allowed_user_id = (
        int(TELEGRAM_ALLOWED_USER_ID) if TELEGRAM_ALLOWED_USER_ID else None
    )
    chat_id = int(TELEGRAM_CHAT_ID)

    log.info(f"Polling Telegram for reply (timeout={timeout_sec}s, offset={offset})...")

    while time.monotonic() < deadline:
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            break

        poll_timeout = min(remaining, 30)  # max 30s per request
        url = (
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
            f"?offset={offset}&timeout={poll_timeout}&allowed_updates=message"
        )

        try:
            with urllib.request.urlopen(url, timeout=poll_timeout + 5) as resp:
                data = json.loads(resp.read())
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            log.warning(f"Telegram getUpdates request failed: {exc} — retrying")
            time.sleep(2)
            continue
        except json.JSONDecodeError as exc:
            log.warning(f"Telegram getUpdates JSON parse error: {exc}")
            time.sleep(2)
            continue

        updates = data.get("result") or []
        for update in updates:
            update_id = update.get("update_id", 0)
            offset = max(offset, update_id + 1)
            offset_file.write_text(str(offset))

            msg = update.get("message") or {}
            from_user = msg.get("from") or {}
            msg_chat = msg.get("chat") or {}
            user_id = from_user.get("id")
            msg_chat_id = msg_chat.get("id")

            # Filter to correct chat and allowed user
            if msg_chat_id != chat_id:
                continue
            if allowed_user_id and user_id != allowed_user_id:
                continue

            text = (msg.get("text") or "").strip()
            if text:
                log.info(f"Received Telegram reply: {text!r}")
                return text

    log.info("Telegram poll timed out — no reply received")
    return None


# ---------------------------------------------------------------------------
# Structured poll outcome (ateles#554)
#
# `telegram_long_poll_once` above collapses three operationally distinct
# situations into one `None`: no credentials, a channel error (HTTP 409
# Conflict — another process holding the bot token's long-poll — or any other
# transport failure), and a genuine timeout with no reply. `main()` cannot
# branch on the difference, so a permanently broken gate and a legitimate
# "no reply yet" looked identical, and both looked identical to an explicit
# operator decline once `_parse_reply` turned the `None` into an empty set.
#
# `telegram_poll_approval` is the structured replacement `main()` now uses.
# `telegram_long_poll_once` is kept as-is (same retry-to-deadline behaviour,
# same tests) because it is still a reasonable "just give me text or None"
# primitive and rewriting it in place would have made the diff harder to
# review for a payment path; `telegram_poll_approval` is a thin layer above
# it plus the 409 short-circuit and the explicit channel-error/timeout split.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TelegramPollResult:
    """Outcome of one `telegram_poll_approval` call.

    kind:
      "reply"         — a matching message arrived; `text` is set.
      "timeout"       — the poll ran to its deadline with no channel error and
                         no matching message. Not proof the operator declined
                         (they may not have seen the prompt) — treated as a
                         channel failure per #554, same as `channel_error`.
      "channel_error" — missing credentials, an HTTP error (409 Conflict
                         chief among them — the actual production failure),
                         a transport failure, or a malformed/`ok:false`
                         Telegram response.
    """

    kind: str  # "reply" | "timeout" | "channel_error"
    text: str | None = None
    error_code: int | None = None
    error_detail: str = ""


def _resolve_operator_principal() -> tuple[int | None, str]:
    """Resolve the Telegram user id permitted to authorize a payment.

    Returns `(user_id, "")` on success, or `(None, reason)` when no principal
    can be resolved — in which case the caller MUST refuse to accept any reply.

    FAIL CLOSED. `TELEGRAM_ALLOWED_USER_ID` unset previously meant "accept
    anyone": the guard read `if allowed_user_id and user_id != allowed_user_id`,
    so an unset value short-circuited the comparison and every member of the
    chat could authorize an irreversible transfer. Monedula posts into a group
    topic, so that is a real set of people, not a theoretical one.

    Absence of a configured principal is the ABSENCE of authority, never a
    wildcard — `docs/foundation/authority_model.md#approval`: resolution is
    authorized against the required approvers, not accepted from whoever writes
    the status. A non-numeric value is likewise a misconfiguration, and is
    caught here rather than raising ValueError out of the poll loop.
    """
    raw = (TELEGRAM_ALLOWED_USER_ID or "").strip()
    if not raw:
        return None, ("operator principal not configured "
                      "(TELEGRAM_ALLOWED_USER_ID unset)")
    try:
        return int(raw), ""
    except ValueError:
        return None, ("operator principal malformed "
                      "(TELEGRAM_ALLOWED_USER_ID is not a numeric user id)")


def telegram_poll_approval(
    timeout_sec: int = 120, preview: TelegramPreview | None = None
) -> TelegramPollResult:
    """Long-poll Telegram getUpdates for an approval reply.

    Structured sibling of `telegram_long_poll_once`. A 409 Conflict (another
    process — Cyphorhinus — already holds this bot token's long-poll, per the
    #554 investigation) short-circuits immediately rather than retrying to the
    deadline: retrying cannot win a single-consumer lock held elsewhere, and
    burning the full timeout on a lock we cannot acquire only delays the
    escalation that should fire instead.
    """
    if (preview is None or type(preview.message_id) is not int
            or preview.message_id <= 0 or type(preview.sent_at) is not int
            or preview.sent_at <= 0):
        log.error("Telegram preview receipt unavailable — refusing approval")
        return TelegramPollResult(kind="channel_error", error_detail="preview_receipt_unavailable")

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error(
            "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set — channel_error, cannot poll"
        )
        return TelegramPollResult(
            kind="channel_error", error_detail="missing_bot_token_or_chat_id"
        )

    offset_file = TG_OFFSET_FILE
    offset = 0
    if offset_file.exists():
        try:
            offset = int(offset_file.read_text().strip())
        except ValueError:
            offset = 0

    allowed_user_id, principal_error = _resolve_operator_principal()
    if allowed_user_id is None:
        # Refuse BEFORE polling. There is no principal who could approve, so a
        # reply cannot be authorized no matter what it says. Surfacing this as
        # channel_error (not timeout) keeps #554's core promise: a gate that
        # cannot ask must be loud, never silently indistinguishable from an
        # operator who declined.
        log.error(f"Telegram channel_error: {principal_error} — refusing to "
                  "accept any approval (fail closed)")
        return TelegramPollResult(
            kind="channel_error", error_detail=principal_error
        )

    deadline = time.monotonic() + timeout_sec
    chat_id = int(TELEGRAM_CHAT_ID)

    log.info(
        f"Polling Telegram for approval (timeout={timeout_sec}s, offset={offset})..."
    )

    while time.monotonic() < deadline:
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            break

        poll_timeout = min(remaining, 30)  # max 30s per request
        url = (
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
            f"?offset={offset}&timeout={poll_timeout}&allowed_updates=message"
        )

        try:
            with urllib.request.urlopen(url, timeout=poll_timeout + 5) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            # 409 Conflict is the diagnosed production failure (#554,
            # daemon_report ent_71b2ad5e84a9597b56b570e3): a second consumer
            # (Cyphorhinus) holds this bot token's getUpdates. Short-circuit
            # rather than retrying — we cannot win a lock held elsewhere, and
            # every second spent retrying is a second the operator does not
            # know the channel is down.
            log.warning(
                f"Telegram channel_error status={exc.code} {exc.reason} — "
                "not retrying (likely single-consumer conflict)"
            )
            return TelegramPollResult(
                kind="channel_error",
                error_code=exc.code,
                error_detail=f"HTTPError {exc.code}: {exc.reason}",
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            log.warning(f"Telegram getUpdates request failed: {exc} — retrying")
            time.sleep(2)
            continue
        except json.JSONDecodeError as exc:
            log.warning(f"Telegram getUpdates JSON parse error: {exc}")
            time.sleep(2)
            continue

        if data.get("ok") is False:
            log.warning(f"Telegram getUpdates returned ok=false: {data!r}")
            return TelegramPollResult(
                kind="channel_error", error_detail=f"ok=false: {data!r}"
            )

        updates = data.get("result") or []
        for update in updates:
            update_id = update.get("update_id", 0)
            if type(update_id) is not int or update_id < offset:
                log.info("Ignoring Telegram update already consumed or without an id")
                continue
            offset = max(offset, update_id + 1)
            offset_file.write_text(str(offset))

            msg = update.get("message") or {}
            from_user = msg.get("from") or {}
            msg_chat = msg.get("chat") or {}
            user_id = from_user.get("id")
            msg_chat_id = msg_chat.get("id")

            # Filter to correct chat and the operator principal. Both
            # comparisons are POSITIVE: `user_id` is None for a channel post
            # (Telegram omits `from`), and an unverifiable sender must take the
            # restrictive branch rather than compare equal to anything.
            if msg_chat_id != chat_id:
                continue
            if user_id is None or user_id != allowed_user_id:
                log.warning(
                    f"Ignoring Telegram message from non-operator sender "
                    f"(user_id={user_id!r}) — not an approval")
                continue

            reply_to = msg.get("reply_to_message")
            reply_id = reply_to.get("message_id") if isinstance(reply_to, dict) else None
            message_date = msg.get("date")
            message_id = msg.get("message_id")
            if ((reply_to is not None and reply_id != preview.message_id)
                    or type(message_date) is not int
                    or message_date < preview.sent_at
                    or (reply_to is None and
                        (type(message_id) is not int
                         or message_id <= preview.message_id))):
                log.info("Ignoring Telegram message outside current preview")
                continue

            text = (msg.get("text") or "").strip()
            if text:
                log.info(f"Received Telegram reply: {text!r}")
                return TelegramPollResult(kind="reply", text=text)

        if not updates:
            # A real Telegram long-poll blocks server-side for ~poll_timeout
            # before returning an empty result, so this loop is naturally
            # throttled in production. But an empty `ok:true` response that
            # returns instantly (a fast intermediary, a misbehaving proxy) has
            # no other pacing in this branch — guard against a tight
            # zero-sleep spin explicitly rather than relying on that
            # incidental blocking.
            time.sleep(1)

    log.info("Telegram poll timed out — no reply received (channel failure, not decline)")
    return TelegramPollResult(kind="timeout", error_detail="poll_deadline_exceeded")


# ---------------------------------------------------------------------------
# Gate health: dead-gate detector (ateles#554)
#
# A single channel failure escalates on its own (see `_emit_consent_escalation`
# below). This tracks CONSECUTIVE failures across runs — a channel that never
# once succeeds is a distinct, worse condition than one bad night, and it is
# what actually happened: 480 consecutive zero-approval polls over ten weeks.
# ---------------------------------------------------------------------------


def _load_gate_health(path: Path | None = None) -> dict:
    # `path` deliberately defaults to None rather than the module-level
    # GATE_HEALTH_FILE: a mutable default is bound at function-definition
    # time, so `monkeypatch.setattr(monedula, "GATE_HEALTH_FILE", tmp_path)`
    # in a test would silently not redirect these functions. Reading the
    # module global at call time is what makes the monkeypatch (and any
    # runtime override) actually take effect.
    if path is None:
        path = GATE_HEALTH_FILE
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"consecutive_channel_failures": 0}


def _save_gate_health(state: dict, path: Path | None = None) -> None:
    if path is None:
        path = GATE_HEALTH_FILE
    try:
        path.write_text(json.dumps(state, indent=2, sort_keys=True))
    except OSError as exc:
        log.warning(f"could not persist gate health state: {exc}")


def _record_gate_failure(kind: str, *, path: Path | None = None) -> int:
    """Bump the consecutive-failure streak. Returns the new streak length."""
    if path is None:
        path = GATE_HEALTH_FILE
    state = _load_gate_health(path)
    streak = int(state.get("consecutive_channel_failures", 0)) + 1
    state["consecutive_channel_failures"] = streak
    state["last_failure_kind"] = kind
    state["last_failure_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _save_gate_health(state, path)
    return streak


def _reset_gate_failure_streak(*, path: Path | None = None) -> None:
    """Any reply — approved or declined — proves the channel works. Reset."""
    if path is None:
        path = GATE_HEALTH_FILE
    state = _load_gate_health(path)
    if state.get("consecutive_channel_failures"):
        state["consecutive_channel_failures"] = 0
        _save_gate_health(state, path)


def _record_notify_health(*, path: Path | None = None) -> int:
    """Persist how many consecutive runs could not deliver an alert.

    Uses the existing gate-health file (the daemon's one persisted health
    record) rather than a new store. Returns the streak after this run; a
    run that delivered everything resets it to 0.
    """
    state = _load_gate_health(path)
    streak = int(state.get("consecutive_notify_failures", 0))
    new = streak + 1 if _notify_undeliverable else 0
    if new != streak:
        state["consecutive_notify_failures"] = new
        if new:
            state["last_notify_failure_at"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
            )
        _save_gate_health(state, path)
    if new:
        log.error(
            f"operator alerts undeliverable for {new} consecutive run(s) — "
            "check the notifier transport (Telegram/Apprise or email)."
        )
    return new


# ---------------------------------------------------------------------------
# Escalation writer (ateles#554)
# ---------------------------------------------------------------------------


def _post_escalation_entity(entity: dict, idempotency_key: str) -> bool:
    """POST one escalation entity to Neotoma. Returns True on success.

    Non-fatal on failure by design: a channel failure must still block
    payment and still notify best-effort even when Neotoma itself is
    unreachable. Mirrors `strandings._post_escalation`.
    """
    base_url = os.environ.get("NEOTOMA_BASE_URL", "").strip().rstrip("/")
    bearer = os.environ.get("NEOTOMA_BEARER_TOKEN", "").strip()
    if not base_url:
        log.error("NEOTOMA_BASE_URL unset — cannot record consent-gate escalation")
        return False

    is_loopback = "localhost" in base_url or "127.0.0.1" in base_url
    body = json.dumps(
        {
            "entities": [entity],
            "idempotency_key": idempotency_key,
            "observation_source": "workflow_state",
        }
    ).encode("utf-8")
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if bearer and not is_loopback:
        headers["Authorization"] = f"Bearer {bearer}"

    req = urllib.request.Request(
        f"{base_url}/store", data=body, method="POST", headers=headers
    )
    req.add_header("User-Agent", NEOTOMA_USER_AGENT)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return True
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log.error(f"consent-gate escalation write FAILED: {exc}")
        return False


def _emit_consent_escalation(
    result: Any,
    *,
    pending_handler_names: list[str],
    yesterday_str: str,
    gate_failure_streak: int,
) -> bool:
    """Escalate a consent-channel failure to Neotoma.

    ``result`` is channel-agnostic: any object with ``kind``, ``error_code``,
    and ``error_detail`` attributes (TelegramPollResult, or a SimpleNamespace
    from the email path). Never carries payee names, IBANs, addresses, or
    amounts — only handler labels and channel-failure diagnostics.
    """
    today = time.strftime("%Y-%m-%d", time.gmtime())
    is_dead_gate = gate_failure_streak >= MONEDULA_DEAD_GATE_THRESHOLD
    escalation_type = (
        "monedula_dead_consent_gate"
        if is_dead_gate
        else "monedula_consent_channel_failure"
    )
    severity = "critical" if is_dead_gate else "error"

    kind = getattr(result, "kind", "channel_error")
    error_code = getattr(result, "error_code", None)
    error_detail = getattr(result, "error_detail", "")
    detail = (
        f"kind={kind} error_code={error_code} "
        f"detail={error_detail!r} consecutive_failures={gate_failure_streak} "
        f"pending_handlers={pending_handler_names} payment_date={yesterday_str}"
    )
    entity = {
        "entity_type": "escalation",
        "title": (
            "Monedula consent gate cannot ask for approval"
            if not is_dead_gate
            else f"Monedula consent gate DEAD — {gate_failure_streak} consecutive failures"
        ),
        "body": (
            f"Monedula's consent channel failed while payments were "
            f"pending. Payment is BLOCKED (fail-closed) — nothing was executed.\n\n"
            f"{detail}\n\n"
            f"This is a channel failure, not an operator decline: the operator "
            f"was never able to see or respond to the approval prompt.\n\n"
            + (
                f"This is the {gate_failure_streak}th consecutive run with zero "
                f"approvals — the gate has not worked at all across that span. "
                f"See daemon_report ent_71b2ad5e84a9597b56b570e3 for the known "
                f"Telegram getUpdates single-consumer conflict when Telegram "
                f"break-glass is selected.\n\n"
                if is_dead_gate
                else ""
            )
            + "Escalated by the Monedula payment daemon."
        ),
        "severity": severity,
        "source_agent": "monedula@ateles-swarm",
        "source_entity_type": "consent_gate",
        "status": "open",
        "tags": ["monedula", "payments", "consent_gate", escalation_type],
    }
    idempotency_key = f"monedula-{escalation_type}-{today}"
    return _post_escalation_entity(entity, idempotency_key)


def _resolve_consent_channel() -> tuple[str, str]:
    """Select the payment consent channel.

    Returns ``(channel, source)``. The default, and the only automatic, channel
    is ``"payment_approval"``: a per-payment ``payment_approval`` record in Neotoma
    that the coordinator session resolves with the operator's literal answer
    (operator ruling 2026-11-12; see ``payment_approval.py``). It needs no
    Telegram or email credentials.

    ``MONEDULA_CONSENT_CHANNEL=email|telegram`` still selects the legacy
    break-glass channels, explicitly and only explicitly; they are never
    chosen automatically any more. ``checkpoint`` is accepted as an alias of
    ``payment_approval`` (the channel's earlier name).
    """
    override = (os.environ.get("MONEDULA_CONSENT_CHANNEL") or "").strip().lower()
    if override in ("email", "telegram"):
        return override, "env"
    if override in ("payment_approval", "checkpoint"):
        return "payment_approval", "env"
    return "payment_approval", "automatic"


def _consent_failure_notify_body(
    *,
    reason_code: str,
    pending_summaries: list[str],
    recovery_hint: str,
) -> str:
    """Actionable consent-channel-failure alert body (ateles#1178)."""
    pending = "; ".join(pending_summaries) if pending_summaries else "(none)"
    return (
        f"monedula: consent channel failed ({reason_code}). "
        f"Pending: {pending}. "
        f"No payment moved. "
        f"Recovery: {recovery_hint}. "
        f"Payments BLOCKED, not declined."
    )


_UNKNOWN_OUTCOME_DEDUPE_PREFIX = "monedula:payment_outcome_unknown"

# Email consent held because no separate swarm mailbox is configured
# (ateles#1221). Stable, so a standing gap alerts once, not every tick.
_NEEDS_SWARM_MAILBOX_DEDUPE_KEY = "monedula:consent_email_needs_swarm_mailbox"


def _notify_unauthenticated_reply(
    message: str,
    dedupe_key: str,
    *,
    handler_names: list[str],
    yesterday_str: str,
) -> None:
    """A reply from the operator's address failed authentication.

    Records an escalation and tells the operator the reply was received but
    NOT accepted, so it is never mistaken for "no reply yet". Payments stay
    held. ``consent_email`` calls this at most once per consent request; the
    Notifier key and the escalation idempotency key carry the same identity.
    Never carries addresses, amounts or message content.
    """
    entity = {
        "entity_type": "escalation",
        "title": "Monedula consent reply received but not authenticated",
        "body": (
            "A reply to a Monedula payment consent request came from the "
            "operator's address but could not be authenticated, so it was not "
            "accepted. No payment was made; payments stay held.\n\n"
            f"pending_handlers={handler_names} payment_date={yesterday_str}\n\n"
            "Check that the reply came from the operator's own mailbox, that "
            "ATELES_SWARM_GWS_CONFIG_DIR is signed in as the swarm mailbox, and "
            "that ATELES_MAIL_AUTHSERV_ID matches its provider.\n\n"
            "Escalated by the Monedula payment daemon."
        ),
        "severity": "warning",
        "source_agent": "monedula@ateles-swarm",
        "source_entity_type": "consent_gate",
        "status": "open",
        "tags": ["monedula", "payments", "consent_gate", "consent_reply_unauthenticated"],
    }
    _post_escalation_entity(entity, dedupe_key.replace(":", "-"))
    _notify(
        message,
        priority="blocker",
        dedupe_key=dedupe_key,
        email_eligible=True,
    )


def _notify_unknown_outcome(labels: list[str], yesterday_str: str) -> None:
    """Escalate payments whose transfer was attempted but whose outcome was
    never recorded (docs/foundation/payments.md, the unknown case).

    Held, never retried automatically: the operator reads the rail and
    decides. Deduped per set of held items so a standing hold alerts once.
    """
    held = sorted(set(labels))
    digest = hashlib.sha256("|".join(held).encode()).hexdigest()[:12]
    _notify(
        f"monedula: payment outcome UNKNOWN for {yesterday_str}: {', '.join(held)}. "
        "A transfer was attempted and its result was never recorded, so it may "
        "or may not have been paid. Held — Monedula will NOT retry it. "
        "Check the payment rail for this payment before doing anything; do not "
        "pay it manually until the rail shows it did not land.",
        priority="blocker",
        dedupe_key=f"{_UNKNOWN_OUTCOME_DEDUPE_PREFIX}:{digest}",
        email_eligible=True,
    )


def _wise_hold_text(entry: dict) -> str:
    """Explain the persisted attempt without guessing whether money moved."""
    from wise_hold_message import hold_text

    return hold_text(entry)


def _notify_wise_hold(entry: dict, obligation: str) -> None:
    from consent_email import unclassified_wise_attempt_note

    attempt_key = entry.get("_journal_key") or obligation
    identity_note = unclassified_wise_attempt_note(entry)
    _notify(
        f"monedula: payment held by Wise attempt [{attempt_key}]. "
        f"This obligation is not lost. {_wise_hold_text(entry)} "
        f"Check Wise Activity before any replacement.{identity_note}",
        priority="blocker", dedupe_key=f"monedula:wise_hold:{attempt_key}",
        email_eligible=True,
    )


def _pending_summaries(triggered: list) -> list[str]:
    out: list[str] = []
    for handler, _matches in triggered:
        profile = getattr(handler, "profile", None)
        label = getattr(profile, "label", None) or handler.name
        amount = getattr(profile, "amount_eur", "?")
        out.append(f"{handler.name}/{label}/EUR {amount}")
    return out


# ---------------------------------------------------------------------------
# Payment dispatch logic
# ---------------------------------------------------------------------------


def _parse_reply(reply: str | None, handler_names: list[str]) -> set[str]:
    """
    Parse the operator's Telegram reply and return the set of handler names
    to execute.

    Payments are ATTENDANCE-GATED: every recurring payment (yoga, therapy)
    pays for a session the operator was meant to attend. A calendar event is
    NOT proof of attendance — sessions get skipped. So approval requires an
    affirmative that names attendance, and a bare "yes" no longer blanket-
    approves. Accepted forms:

    "attended all"      / "paid all"        → all handlers
    "attended yoga"     / "yes yoga"        → {"yoga"}
    "attended therapy"  / "yes therapy"     → {"therapy"}
    "no" / "skipped"    / None/timeout      → empty set (skip all)

    Per-handler "yes <name>" / "y <name>" / "<name>" still work as an
    affirmation that the named session was attended. A naked "yes"/"yes all"
    with no session named is REJECTED (returns empty set) so the operator
    can't reflexively approve a skipped session.
    """
    if not reply:
        return set()

    low = reply.lower().strip()

    if low in ("no", "no all", "skip", "skip all", "skipped", "n", "didn't go", "did not attend"):
        return set()

    # Blanket approval requires an explicit "attended"/"paid"/"all" token —
    # a naked "yes"/"yes all" is intentionally NOT enough.
    if low in ("attended all", "paid all", "yes attended", "attended", "all attended"):
        return set(handler_names)

    # Per-handler attendance confirmation.
    approved: set[str] = set()
    for name in handler_names:
        if low in (
            f"attended {name}",
            f"paid {name}",
            f"yes {name}",
            f"y {name}",
            f"{name} attended",
            name,
        ):
            approved.add(name)
    if approved:
        return approved

    if low in ("yes", "yes all", "y", "y all"):
        log.warning(
            "Bare 'yes' received but payments are attendance-gated — "
            "need 'attended all' or 'attended <session>'. Treating as skip."
        )
        return set()

    log.warning(f"Unrecognised reply: {reply!r} — treating as skip all")
    return set()


def _build_preview_message(
    triggered: list[tuple],
    yesterday_str: str,
    due_tasks: list[dict] | None = None,
) -> str:
    """Build the Telegram preview message for all triggered payments."""
    lines = [f"💸 Monedula — payment check for {yesterday_str}", ""]

    # Calendar-triggered payments
    if triggered:
        lines.append("📅 *Calendar-triggered payments*")
        lines.append("")
        lines.append(
            "⚠️ These are scheduled from the calendar — a calendar event is "
            "NOT proof you attended. Only confirm sessions you actually went to."
        )
        lines.append("")
        for handler, matches in triggered:
            for match in matches:
                lines.append(handler.preview(match))
                lines.append("")

    # Neotoma task-based reminders
    if due_tasks:
        lines.append("📋 *Due payment tasks (Neotoma)*")
        lines.append("")
        for task in due_tasks:
            fields = task.get("snapshot") or task.get("fields") or task
            name = str(fields.get("title") or fields.get("name") or "(unnamed)")
            due = str(fields.get("due_date") or "")
            description = str(fields.get("description") or "")
            overdue = due and due < yesterday_str
            due_label = f"⚠️ overdue since {due}" if overdue else f"due {due}"
            lines.append(f"  • {name} ({due_label})")
            if description:
                # Show first 120 chars of description as context
                short_desc = description[:120].rstrip()
                if len(description) > 120:
                    short_desc += "…"
                lines.append(f"    {short_desc}")
        lines.append("")

    # Reply instructions — attendance-gated. A bare "yes" is intentionally
    # not accepted; the operator must confirm attendance per session.
    handler_names = list(dict.fromkeys([h.name for h, _ in triggered]))
    lines += [
        "Reply (confirm attendance — pays only for sessions you attended):",
        "  attended all       — confirm & pay all",
    ]
    for name in handler_names:
        lines.append(f"  attended {name:<9} — confirm & pay {name} only")
    lines.append("  no / skipped       — skip all (no payment)")
    if due_tasks:
        lines.append(
            "  (task reminders above are FYI — reply to approve calendar payments)"
        )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Stranded profiles (ateles#553)
# ---------------------------------------------------------------------------


def escalate_strandings(strandings: list) -> list:
    """Escalate active profiles the daemon cannot act on. Returns those filed.

    Thin seam over ``strandings.escalate`` so the daemon's own module owns the
    notifier wiring and a failure here can never take the payment run down —
    an escalation that raises would turn a reporting defect into an outage.
    """
    if not strandings:
        return []
    try:
        from strandings import escalate

        return escalate(
            strandings,
            notify=_notify,
            clear_dedupe=_clear_notify_dedupe,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception(f"could not escalate stranded payment profiles: {exc}")
        return []


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


class _SessionJournalError(Exception):
    pass


def _profile_load_degraded(handlers_loaded: list, strandings: list) -> bool:
    """True when profiles could not be loaded: the fetch failed, or every
    profile was stranded (strandings present and no handler loaded)."""
    from strandings import FETCH_REASONS

    if any(getattr(st, "reason", None) in FETCH_REASONS for st in strandings):
        return True
    return bool(strandings) and not handlers_loaded


def _has_pending_sessions() -> bool:
    try:
        import payment_journal
        from consent_email import journal_path

        data = payment_journal.load(journal_path())
        return bool(payment_journal.pending_sessions(data))
    except Exception:
        # Unreadable journal: assume something is pending (fail closed).
        return True


def _match_ended_at(match: Any) -> float | None:
    event = match.get("event") if isinstance(match, dict) else None
    if isinstance(event, dict):
        ended = _event_end(event)
        if ended is not None:
            return ended.timestamp()
    return None


def _apply_session_journal(triggered: list[tuple], *, reconcile: bool) -> list[tuple]:
    """Drop matches whose session is already resolved; record the rest as
    pending. With ``reconcile`` (profiles loaded cleanly and the calendar read
    succeeded), a pending session no longer matched by any handler has lost
    its event or profile and is dropped so it cannot pin the lookback."""
    import payment_journal
    from consent_email import (
        build_pending_items,
        event_id_of,
        event_session_date,
        journal_path,
        legacy_obligation_keys,
        journal_entry_for_item,
        journal_state_for_item,
        obligation_key,
    )

    jpath = journal_path()
    try:
        data = payment_journal.load(jpath)
        kept: list[tuple] = []
        seen_keys: set[str] = set()
        for handler, matches in triggered:
            keep = []
            items = build_pending_items([(handler, matches)], _yesterday().isoformat())
            for match, item in zip(matches, items):
                eid = event_id_of(match)
                if isinstance(handler, WiseTransferHandler):
                    legacy_rows = [
                        (legacy, data["obligations"][legacy])
                        for legacy in legacy_obligation_keys(
                            handler, match, matches, _yesterday().isoformat()
                        )
                        if legacy in data["obligations"]
                    ]
                    legacy_paid = any(
                        payment_journal.classify_journal_row(row, data)[0] == "legacy_settled"
                        for _legacy, row in legacy_rows
                    )
                    if legacy_paid:
                        if eid:
                            key = payment_journal.session_key(handler.name, eid)
                            if payment_journal.session_state(data, key) is None:
                                payment_journal.note_pending(jpath, key, ended_at=_match_ended_at(match))
                            payment_journal.set_session_state(jpath, key, payment_journal.SESSION_SETTLED)
                        continue
                    # An old-key row that is not a settled payment (a failure, an unknown outcome) means this very
                    # session was attempted before the key changed: hold it, exactly as the non-Wise branch does,
                    # instead of offering it again because the current key finds nothing.
                    legacy_open = next(
                        ((legacy, row) for legacy, row in legacy_rows
                         if payment_journal.classify_journal_row(row, data)[0] != "legacy_settled"),
                        None,
                    )
                    if legacy_open is not None:
                        _notify_wise_hold({**legacy_open[1], "_journal_key": legacy_open[0]}, item.obligation)
                        if eid:
                            seen_keys.add(payment_journal.session_key(handler.name, eid))
                        continue
                entry = journal_entry_for_item(data, item)
                if entry is not None and isinstance(handler, WiseTransferHandler):
                    state = journal_state_for_item(data, item)
                    clean_entry = {key: value for key, value in entry.items()
                                   if key != "_journal_key"}
                    if (state == payment_journal.STATE_DONE
                            and payment_journal.classify_journal_row(
                                clean_entry, data
                            )[0] in {"legacy_settled", "wise_modern_resolved"}):
                        if eid:
                            key = payment_journal.session_key(handler.name, eid)
                            if payment_journal.session_state(data, key) is None:
                                payment_journal.note_pending(jpath, key, ended_at=_match_ended_at(match))
                            payment_journal.set_session_state(jpath, key, payment_journal.SESSION_SETTLED)
                    else:
                        _notify_wise_hold(entry, item.obligation)
                        if eid:
                            seen_keys.add(payment_journal.session_key(handler.name, eid))
                    continue
                if not eid:
                    # No event id to key a session on (legacy shape). The
                    # obligation itself is the dedupe: an already-paid one is
                    # never raised again.
                    if (
                        not isinstance(handler, WiseTransferHandler)
                        and len(matches) == 1
                        and payment_journal.obligation_state(
                            data,
                            obligation_key(
                                handler,
                                event_session_date(match) or _yesterday().isoformat(),
                                "",
                            ),
                        ) == payment_journal.STATE_DONE
                    ):
                        continue
                    keep.append(match)
                    continue
                key = payment_journal.session_key(handler.name, eid)
                state = payment_journal.session_state(data, key)
                if state in payment_journal.SESSION_TERMINAL:
                    continue
                legacy_states = set()
                if not isinstance(handler, WiseTransferHandler):
                    legacy_states = {
                        payment_journal.obligation_state(data, legacy)
                        for legacy in legacy_obligation_keys(
                            handler, match, matches, _yesterday().isoformat()
                        )
                    }
                if state is None and payment_journal.STATE_DONE in legacy_states:
                    # Only a settled legacy obligation closes the session.
                    log.warning(
                        f"session {key} already has a journaled obligation under "
                        "the legacy key — marking settled, not raising"
                    )
                    payment_journal.note_pending(
                        jpath, key, ended_at=_match_ended_at(match)
                    )
                    payment_journal.set_session_state(
                        jpath, key, payment_journal.SESSION_SETTLED
                    )
                    continue
                if legacy_states & {
                    payment_journal.STATE_INTENT, payment_journal.STATE_FUNDING_PENDING,
                    payment_journal.STATE_FAILED,
                }:
                    seen_keys.add(key)
                    if state is None:
                        payment_journal.note_pending(jpath, key, ended_at=_match_ended_at(match))
                    continue
                seen_keys.add(key)
                if state is None:
                    payment_journal.note_pending(
                        jpath, key, ended_at=_match_ended_at(match)
                    )
                keep.append(match)
            if keep:
                kept.append((handler, keep))
        if reconcile:
            for key in payment_journal.pending_sessions(payment_journal.load(jpath)):
                if key not in seen_keys:
                    # Earlier iterations may have applied effects or settled a
                    # session. Never drop it using the snapshot from entry.
                    current = payment_journal.load(jpath)
                    if payment_journal.session_state(current, key) != payment_journal.SESSION_PENDING:
                        continue
                    if current["sessions"][key].get("off_series_calendar_id") is not None:
                        # The named event may have left the rolling window or
                        # its approval write may still need a safe retry.
                        continue
                    wise_rows = [entry for entry in current["obligations"].values()
                                 if entry.get("session_key") == key]
                    if wise_rows:
                        if any(payment_journal.classify_journal_row(entry)[0]
                               == "wise_modern_unresolved"
                               and payment_journal.classify_journal_row(entry)[1]
                               == "session not settled"
                               for entry in wise_rows):
                            payment_journal.set_session_state(
                                jpath, key, payment_journal.SESSION_SETTLED
                            )
                        continue
                    log.warning(
                        "Pending session no longer matches an event/profile — dropping."
                    )
                    payment_journal.set_session_state(
                        jpath, key, payment_journal.SESSION_DROPPED
                    )
        return kept
    except payment_journal.JournalError as exc:
        raise _SessionJournalError(str(exc)) from exc


def _resolve_item_session(item: Any, state: str) -> None:
    import payment_journal
    from consent_email import event_id_of, journal_path

    eid = event_id_of(item.match)
    if not eid:
        return
    try:
        payment_journal.set_session_state(
            journal_path(), payment_journal.session_key(item.handler_name, eid), state
        )
    except payment_journal.JournalError as exc:
        log.error(f"could not record session {state}: {exc}")


def _resolve_sessions(triggered: list[tuple], state: str) -> None:
    import payment_journal
    from consent_email import event_id_of, journal_path

    for handler, matches in triggered:
        for match in matches:
            eid = event_id_of(match)
            if not eid:
                continue
            try:
                payment_journal.set_session_state(
                    journal_path(), payment_journal.session_key(handler.name, eid), state
                )
            except payment_journal.JournalError as exc:
                log.error(f"could not record session {state}: {exc}")


def _apply_confirmed_wise_effects(path: Path, obligation: str, entry: dict, handlers: dict) -> bool:
    """Finish task and session effects only for the latest confirmed status."""
    import payment_journal
    from datetime import datetime, timezone
    from handlers.wise_transfer import _update_task
    from consent_email import obligation_key

    latest = payment_journal.load(path)["obligations"][obligation]
    kind, reason = payment_journal.classify_journal_row(latest)
    if kind != "wise_modern_unresolved" or reason != "effects not applied":
        _notify(
            f"monedula: Wise transfer [{obligation[:12]}] no longer confirms payment; "
            "task and session bookkeeping held; do not pay again.",
            priority="blocker", dedupe_key=f"monedula:wise_effects_hold:{obligation}",
        )
        return False
    entry = latest
    transfer_id = entry["transfer_id"]
    handler = handlers.get(entry.get("profile_entity_id"))
    profile = getattr(handler, "profile", None)
    bound = (
        profile is not None
        and handler.name == entry.get("handler_name")
        and bool(entry.get("profile_entity_id"))
        and bool(entry.get("task_id"))
        and bool(entry.get("approved_terms_hash"))
        and bool(entry.get("payment_date"))
        and profile.entity_id == entry["profile_entity_id"]
        and profile.neotoma_task_id == entry["task_id"]
        and (not profile.one_off or profile.calendar_keywords
             or profile.due_date == entry["payment_date"])
        and obligation_key(handler, entry["payment_date"],
                           "" if entry.get("match_id") == entry["payment_date"]
                           else entry.get("match_id", ""))
        == entry["approved_terms_hash"]
    )
    if not bound:
        _notify(
            f"monedula: confirmed Wise transfer [{obligation[:12]}] cannot be tied "
            "to its approved profile and task; bookkeeping held; do not pay again.",
            priority="blocker", dedupe_key=f"monedula:wise_binding:{obligation}",
        )
        return False
    paid_date = datetime.fromtimestamp(entry["outcome_at"], timezone.utc).date().isoformat()
    task_ok = _update_task(
        profile, {"status": "sent", "transfer_id": transfer_id, "paid_at_date": paid_date}
    )
    if task_ok:
        payment_journal.mark_wise_effects_applied(path, obligation, transfer_id)
        session_key = entry.get("session_key")
        if session_key:
            payment_journal.set_session_state(path, session_key, payment_journal.SESSION_SETTLED)
        return True
    _notify(
        f"monedula: confirmed Wise transfer [{obligation[:12]}] "
        "needs task bookkeeping; do not pay again.",
        priority="blocker", dedupe_key=f"monedula:wise_task:{obligation}",
    )
    return False


WISE_PENDING_ALERT_AFTER_SECONDS = 2 * 86400


def _warn_wise_read_out_of_order(obligation: str) -> None:
    log.warning(
        "Wise transfer read for %s is stamped earlier than the recorded observation "
        "(did the system clock move back?); not recorded",
        obligation[:12],
    )


def _reconcile_wise_entries(handlers: list) -> bool:
    """Check every unresolved Wise transfer, independent of calendar matching."""
    import payment_journal
    from consent_email import journal_path
    from wise_reconcile import (RETURN_STATUSES, TransferReadError,
                                compare_observation, read_transfer_status)

    path = journal_path()
    try:
        data = payment_journal.load(path)
    except payment_journal.JournalError as exc:
        log.error("payment_journal_unreadable during Wise reconciliation: %s", exc)
        _notify(_payment_journal_alert(str(exc)), priority="blocker",
                dedupe_key=_payment_journal_alert_key(str(exc)), email_eligible=True)
        return False
    wise_entries = {
        obligation: entry for obligation, entry in data["obligations"].items()
        if not (entry.get("rail") == "btc" and
                payment_journal.classify_journal_row(entry, data)[0]
                in {"btc_valid_settled", "btc_valid_unresolved"})
    }
    if not wise_entries:
        return True
    from handlers.wise_transfer import _wise_get

    wise_handlers = {
        h.profile.entity_id: h for h in handlers
        if isinstance(h, WiseTransferHandler)
    }
    clean = True
    for obligation, entry in wise_entries.items():
        kind, reason = payment_journal.classify_journal_row(entry, data)
        if kind in {"legacy_settled", "legacy_failed_terminal"}:
            # Old terminal rows have no transfer-status history or monitoring ID.
            continue
        if kind not in {"wise_modern_resolved", "wise_modern_unresolved"}:
            _notify(
                f"monedula: journal row [{obligation}] is not a valid Wise attempt ({reason}); "
                "affected Wise payments held; reconcile before paying again.",
                priority="blocker", dedupe_key=f"monedula:wise_unclassified:{obligation}",
            )
            clean = False
            continue
        if (entry.get("state") == payment_journal.STATE_FAILED
                and not entry.get("timestamp_conflict_status")):
            # Terminal failures remain held for a separately approved attempt.
            continue
        transfer_id = entry.get("transfer_id")
        pending_since = entry.get("funding_at") or entry.get("intent_at")
        if (entry.get("state") in (payment_journal.STATE_INTENT,
                                    payment_journal.STATE_FUNDING_PENDING)
                and isinstance(pending_since, (int, float))
                and time.time() - pending_since >= WISE_PENDING_ALERT_AFTER_SECONDS):
            explanation = _wise_hold_text(entry)
            _notify(
                f"monedula: Wise transfer [{obligation[:12]}] has not been confirmed "
                f"for two days. {explanation}",
                priority="blocker", dedupe_key=f"monedula:wise_overdue:{obligation}",
            )
        if not transfer_id:
            _notify(
                f"monedula: Wise attempt [{obligation[:12]}] has no confirmed transfer id. "
                f"{_wise_hold_text(entry)}",
                priority="blocker", dedupe_key=f"monedula:wise_unknown:{obligation}",
            )
            clean = False
            continue
        try:
            current = payment_journal.load(path)["obligations"][obligation]
        except payment_journal.JournalError as exc:
            log.error("payment_journal_unreadable during Wise reconciliation: %s", exc)
            _notify(_payment_journal_alert(str(exc)), priority="blocker",
                    dedupe_key=_payment_journal_alert_key(str(exc)), email_eligible=True)
            clean = False
            continue
        if (current.get("outcome_status") == "sent"
                and current.get("last_status") != "outgoing_payment_sent"):
            prior_effects = "already applied" if current.get("effects_applied") else "held"
            _notify(
                f"monedula: Wise transfer [{obligation[:12]}] "
                + (_wise_hold_text(current) if current.get("timestamp_conflict_status") else
                   f"was previously sent, but latest status is {current.get('last_status') or 'unknown'}; "
                   f"task and session effects {prior_effects}; review the return; do not pay again."),
                priority="blocker", dedupe_key=f"monedula:wise_discrepancy:{obligation}",
            )
        session_key = current.get("session_key")
        current_kind, current_reason = payment_journal.classify_journal_row(current)
        if current_kind == "invalid":
            _notify(
                f"monedula: journal row [{obligation}] became invalid during reconciliation; "
                "payments held; reconcile before paying again.",
                priority="blocker", dedupe_key=f"monedula:wise_unclassified:{obligation}",
            )
            clean = False
            continue
        if (session_key and current_kind == "wise_modern_unresolved"
                and current_reason == "session not settled"
                and payment_journal.session_state(
                    payment_journal.load(path), session_key
                ) == payment_journal.SESSION_PENDING):
            payment_journal.set_session_state(
                path, session_key, payment_journal.SESSION_SETTLED
            )
        if current.get("state") == payment_journal.STATE_DONE:
            due = current.get("next_check_at")
            if due is None and "next_check_at" not in current:
                from datetime import datetime, timezone
                from wise_reconcile import next_check_at

                confirmed = datetime.fromtimestamp(current["outcome_at"], timezone.utc)
                next_due = next_check_at(confirmed, datetime.now(timezone.utc))
                try:
                    payment_journal.schedule_wise_check(
                        path, obligation, next_due.timestamp() if next_due else None
                    )
                except payment_journal.JournalError as exc:
                    log.error("Wise monitoring schedule recovery failed: %s", exc)
                    clean = False
                    continue
                due = next_due.timestamp() if next_due else None
            if (current.get("timestamp_conflict_status") and due is not None
                    and time.time() < due):
                _notify(
                    f"monedula: Wise transfer [{obligation[:12]}] {_wise_hold_text(current)}",
                    priority="blocker",
                    dedupe_key=f"monedula:wise_timestamp_conflict:{obligation}",
                )
                clean = False
                continue
            if (due is None or time.time() < due) and not current.get("timestamp_conflict_status"):
                # Recover effects after a confirmed read only when no newer
                # transfer check is due. If due, read it before any writes.
                if (current_kind == "wise_modern_unresolved"
                        and current_reason == "effects not applied"):
                    try:
                        if not _apply_confirmed_wise_effects(
                            path, obligation, current, wise_handlers
                        ):
                            clean = False
                    except payment_journal.JournalError as exc:
                        log.error("Wise confirmed effects journal failure: %s", exc)
                        clean = False
                continue
        elif current.get("last_status") == "bounced_back" and time.time() < current.get(
            "next_check_at", 0
        ):
            continue
        token = os.environ.get("WISE_API_TOKEN", "").strip()
        if not token:
            clean = False
            _notify(
                f"monedula: Wise transfer [{obligation[:12]}] "
                + (_wise_hold_text(current) if current.get("timestamp_conflict_status") else
                   "could not be checked; outcome unknown; do not pay again."),
                priority="blocker", dedupe_key=f"monedula:wise_read:{obligation}",
            )
            continue
        try:
            status, occurred_at = read_transfer_status(token, transfer_id, _wise_get)
            recorded = payment_journal.load(path)["obligations"][obligation]
            relation = compare_observation(
                status, occurred_at, recorded.get("last_status"),
                recorded.get("last_occurred_at"),
            )
            if relation == "earlier":
                _warn_wise_read_out_of_order(obligation)
                clean = False
                continue
            first_paid = payment_journal.record_wise_status(
                path, obligation, transfer_id, status, occurred_at
            )
            persisted = payment_journal.load(path)["obligations"][obligation]
            if compare_observation(
                status, occurred_at, persisted.get("last_status"),
                persisted.get("last_occurred_at"),
            ) == "earlier":
                _warn_wise_read_out_of_order(obligation)
                clean = False
                continue
        except Exception as exc:  # network, malformed body, 401/5xx, journal write
            log.error("Wise transfer read failed for %s: %s", obligation[:12], type(exc).__name__)
            clean = False
            detail = (
                "status response was not usable; outcome unknown; do not pay again."
                if isinstance(exc, TransferReadError)
                else "read failed; outcome unknown; do not pay again."
            )
            _notify(
                f"monedula: Wise transfer [{obligation[:12]}] "
                + (_wise_hold_text(current) if current.get("timestamp_conflict_status") else detail),
                priority="blocker", dedupe_key=f"monedula:wise_read:{obligation}",
            )
            continue
        if (persisted.get("timestamp_conflict_status")
                or relation == "conflict"):
            _notify(
                f"monedula: Wise transfer [{obligation[:12]}] {_wise_hold_text(persisted)}",
                priority="blocker", dedupe_key=f"monedula:wise_timestamp_conflict:{obligation}",
            )
            clean = False
            continue
        if status != "outgoing_payment_sent":
            if entry.get("outcome_status") == "sent":
                prior_effects = "already applied" if entry.get("effects_applied") else "held"
                _notify(
                    f"monedula: Wise transfer [{obligation[:12]}] was previously sent, "
                    f"but latest status is {status}; task and session effects {prior_effects}; "
                    "review the return; do not pay again.",
                    priority="blocker", dedupe_key=f"monedula:wise_discrepancy:{obligation}",
                )
        if first_paid:
            _notify(
                f"monedula: Wise transfer confirmed sent [{obligation[:12]}].",
                priority="warn", dedupe_key=f"monedula:wise_confirmed:{obligation}",
            )
        if status == "outgoing_payment_sent":
            try:
                paid_entry = payment_journal.load(path)["obligations"][obligation]
                if not paid_entry.get("effects_applied") and not _apply_confirmed_wise_effects(
                    path, obligation, paid_entry, wise_handlers
                ):
                    clean = False
            except payment_journal.JournalError as exc:
                log.error("Wise confirmed effects journal failure: %s", exc)
                clean = False
        elif status in RETURN_STATUSES:
            return_text = {
                "bounced_back": "the transfer bounced and may still recover",
                "charged_back": "the transfer was charged back",
                "cancelled": "the transfer was cancelled",
                "funds_refunded": "the funds were returned",
            }[status]
            guidance = (
                payment_journal.REPLACEMENT_HOLD_MESSAGE
                if status in ("cancelled", "funds_refunded")
                else "Review the transfer; do not pay again."
            )
            _notify(
                f"monedula: Wise transfer [{obligation[:12]}]: {return_text}. {guidance}",
                priority="blocker", dedupe_key=f"monedula:wise_return:{obligation}:{status}",
            )
        try:
            if status == "bounced_back":
                payment_journal.schedule_wise_check(path, obligation, time.time() + 86400)
            elif status == "outgoing_payment_sent":
                from datetime import datetime, timezone
                from wise_reconcile import next_check_at

                fresh = payment_journal.load(path)["obligations"][obligation]
                confirmed = datetime.fromtimestamp(fresh["outcome_at"], timezone.utc)
                next_due = next_check_at(confirmed, datetime.now(timezone.utc))
                payment_journal.schedule_wise_check(
                    path, obligation, next_due.timestamp() if next_due else None
                )
        except payment_journal.JournalError as exc:
            log.error("payment_journal_unreadable during Wise reconciliation: %s", exc)
            _notify(_payment_journal_alert(str(exc)), priority="blocker",
                    dedupe_key=_payment_journal_alert_key(str(exc)), email_eligible=True)
            clean = False
    return clean


def main() -> bool:
    """Run one Monedula tick. Returns True for a clean run.

    Returns False when an ACTIVE payment profile was stranded (ateles#553) OR
    when the Telegram consent channel failed while a payment was pending
    (ateles#554) — i.e. a payment that should have been possible, or should
    have at least been askable, was not. Both are availability failures, not
    payment-safety failures: no money moves in either case. The entrypoint
    turns a False return into a non-zero exit, so a run that could not pay —
    or could not even ask — no longer looks to launchd (or to anyone reading
    the log) exactly like a run with nothing to do.

    An explicit operator DECLINE (a real reply saying no, or one that fails to
    name an attended session) is not a failure: it returns True and exits 0,
    same as always. Only the inability to ask is treated as broken.
    """
    log.info("Monedula starting.")

    yesterday = _yesterday()
    yesterday_str = yesterday.isoformat()

    # Load handlers from the payment profile source: Neotoma payment_profile entities when a
    # Neotoma base URL is configured, otherwise the process-settings profiles
    # (MONEDULA_PROFILES=THERAPY,YOGA and their per-profile settings).
    from handlers import load_handlers

    # Collect every ACTIVE profile the loader could not act on. Each of these
    # used to be a bare WARNING and a `continue`: the run exited clean, so a
    # payment that could not fire was indistinguishable from a day with
    # nothing due. Escalated below (ateles#553).
    strandings: list = []
    all_handlers = load_handlers(strandings)
    wise_reconcile_clean = _reconcile_wise_entries(all_handlers)
    try:
        import payment_journal
        from consent_email import journal_path
        wise_open = any(
            entry.get("rail") == "wise"
            and entry.get("state") in (
                payment_journal.STATE_INTENT, payment_journal.STATE_FUNDING_PENDING,
                payment_journal.STATE_FAILED,
            )
            for entry in payment_journal.load(journal_path())["obligations"].values()
        )
    except payment_journal.JournalError:
        wise_open = True
    wise_reconcile_clean = wise_reconcile_clean and not wise_open
    # A confirmed one-off can archive its profile during reconciliation.
    # Re-read active profiles before matching today's obligations.
    if wise_reconcile_clean:
        all_handlers = load_handlers(strandings)

    # Escalate before any early return below. A stranded profile is an
    # operational defect regardless of whether the rest of the run had
    # anything to do, and the "nothing to do" path returns early — which is
    # precisely how these stayed invisible for 17 days.
    from strandings import REASON_BAD_PLAIN_KEYWORD

    _notify_invalid_plain_keywords(strandings)
    escalate_strandings([s for s in strandings if s.reason != REASON_BAD_PLAIN_KEYWORD])

    # The daily claim gates the CALENDAR leg only — never the whole run.
    #
    # Recurring payments are attendance-gated: they need yesterday's events,
    # and that fetch must happen at most once per day. One-off invoices have
    # no session and no event; they fire on a due date alone.
    #
    # Those two things used to share one gate. `_check_already_ran_today()`
    # sat at the top of main() and returned BEFORE load_handlers() ran, so a
    # one-off profile created after the day's calendar run stayed invisible
    # until the next calendar day — with nothing in the log to say so. A
    # same-day invoice could not be paid at all, and two rental payments
    # (2026-08-15, 2026-08-18) were sent by hand because of it.
    #
    # Now the guard scopes to the calendar fetch, and one-offs are evaluated
    # on every ~15-minute tick.
    #
    # The calendar leg is no longer gated on the day (defect 5): every tick
    # evaluates the sessions that ended in the rolling window, and a session
    # is raised once, deduped per (handler, event id) in the payment journal.
    # The day marker is still written when a tick finishes with nothing open,
    # but only as a record; it never skips the calendar read.
    calendar_fetch_ok = False
    log.info(f"Checking calendar for sessions that ended recently ({yesterday_str})")
    events: list | None = None  # set by the fetch below

    # A profile-load failure (Neotoma timeout / rejection), or a tick where
    # every profile is stranded, says nothing about whether payments are
    # owed. It must not claim the day and must not clear pending consent: on
    # 2026-11-12 a profile fetch timeout loaded zero handlers, the empty
    # pending set cleared the consent state, and the 11 Nov session consent
    # was dropped.
    profile_load_degraded = _profile_load_degraded(all_handlers, strandings)
    if profile_load_degraded:
        log.error(
            "Payment profiles could not be loaded (fetch failed or every profile "
            "stranded) — this tick will not claim the day or clear pending consent."
        )

    # Fetch yesterday's events BEFORE claiming the day.
    #
    # The calendar leg runs at most once per day. Marking the day before the
    # fetch meant a failed fetch still consumed the only attempt, with no
    # retry — so a transient outage silently skipped that day's payments
    # entirely. The daily run drifted to just after midnight, when this host
    # is asleep with no network, and every attempt failed for a week straight
    # (the 2026-07-30 therapy session went unnotified and unpaid as a result).
    #
    # Now a failed fetch leaves the day unclaimed, so the next launchd tick
    # (~15 min) retries until the network is back.
    events = fetch_yesterday_events()

    if events is None:
        log.error(
            "Calendar fetch FAILED — leaving today unclaimed so the next tick "
            "retries. Not treating this as 'no sessions yesterday'."
        )
        _notify(
            f"monedula: calendar fetch failed for {yesterday_str} — "
            "recurring payment detection is DOWN; will retry next tick",
            priority="blocker",
            dedupe_key=_CALENDAR_FETCH_DEDUPE_KEY,
        )
        # Do NOT return: a calendar outage says nothing about whether an
        # invoice is due. Recurring payments are skipped this tick (no
        # events to attend-gate against), one-offs continue below.
        events = []
        calendar_fetch_ok = False
    else:
        # Fetch succeeded. Defer the daily claim until we know whether any
        # calendar payments still need consent (email replies arrive on a
        # later tick). Claiming here made later ticks see events=[] and
        # clear consent state before the operator replied (ateles#1178).
        calendar_fetch_ok = True
        _clear_notify_dedupe(_CALENDAR_FETCH_DEDUPE_KEY)

    # Find triggered handlers from calendar
    triggered: list[tuple] = []  # [(handler, [match, ...]), ...]
    for handler in all_handlers:
        try:
            _notify_series_mismatches(handler, events, yesterday_str)
        except payment_journal.JournalError as exc:
            log.error("payment_journal_unreadable during title notice: %s", exc)
            _notify(
                _payment_journal_alert(str(exc)), priority="blocker",
                dedupe_key=_payment_journal_alert_key(str(exc)), email_eligible=True,
            )
            return False
        matches = handler.matches(events)
        if matches:
            triggered.append((handler, matches))

    # A named approval persists its calendar id in the existing journal. Read
    # the event again and let the ordinary consent/payment path consume it.
    try:
        from off_series import append_pending
        append_pending(triggered, all_handlers, calendar_ok=calendar_fetch_ok)
    except Exception as exc:
        log.error("off-series approval could not be read: %s", type(exc).__name__)
        return False

    # Raise-once: drop sessions already resolved, and persist the rest as
    # pending BEFORE any consent request, so a later tick that cannot see
    # them (profile timeout, window, restart, midnight) still holds them.
    try:
        triggered = _apply_session_journal(
            triggered,
            reconcile=calendar_fetch_ok and not strandings,
        )
    except _SessionJournalError as exc:
        log.error(f"payment_journal_unreadable — payments held: {exc}")
        _notify(
            _payment_journal_alert(str(exc)),
            priority="blocker",
            dedupe_key=_payment_journal_alert_key(str(exc)),
            email_eligible=True,
        )
        return False

    if triggered:
        log.info(f"Triggered handlers: {[h.name for h, _ in triggered]}")
    elif calendar_fetch_ok and not profile_load_degraded and not _has_pending_sessions():
        # Successful fetch, nothing calendar-triggered, nothing pending —
        # record the day now.
        _mark_ran_today()

    # Fetch due payment tasks from Neotoma, scoped to profile-linked task IDs only.
    due_tasks = fetch_due_payment_tasks(all_handlers)

    # Abort early only if there's truly nothing to show
    if not triggered and not due_tasks:
        log.info(
            "No payment handlers triggered and no due payment tasks — nothing to do."
        )
        if profile_load_degraded or _has_pending_sessions():
            # Nothing visible this tick does not mean nothing is owed: keep
            # the outstanding consent request and the pending sessions.
            log.info("Pending consent preserved (profiles degraded or sessions open).")
            return wise_reconcile_clean and not strandings
        # Empty pending set: clear consent fingerprint + consent-failure dedupe.
        try:
            from consent_email import clear_consent_state

            clear_consent_state()
        except Exception:
            pass
        _clear_notify_dedupe(_CONSENT_CHANNEL_DEDUPE_KEY)
        return wise_reconcile_clean and not strandings

    if not triggered:
        log.info(
            "No calendar-triggered payments, but due payment tasks found — sending reminder only."
        )

    # If there are only task reminders (no actionable calendar payments), don't wait for approval.
    if not triggered:
        # Reminder-only path: still use channel when Telegram break-glass is selected,
        # otherwise skip Telegram preview when email is the consent default.
        channel, source = _resolve_consent_channel()
        log.info(f"consent_channel_selected channel={channel} source={source}")
        if channel == "telegram":
            preview_msg = _build_preview_message(
                triggered, yesterday_str, due_tasks=due_tasks
            )
            log.info("Sending payment preview to Telegram...")
            telegram_send(preview_msg)
        log.info("Task reminders sent — no calendar payments to approve. Done.")
        if profile_load_degraded or _has_pending_sessions():
            return wise_reconcile_clean and not strandings
        try:
            from consent_email import clear_consent_state

            clear_consent_state()
        except Exception:
            pass
        _clear_notify_dedupe(_CONSENT_CHANNEL_DEDUPE_KEY)
        return wise_reconcile_clean and not strandings

    # ── Consent: email (default when Telegram absent) or Telegram break-glass ──
    channel, source = _resolve_consent_channel()
    configured = []
    missing = []
    for name in (
        "MONEDULA_CONSENT_CHANNEL",
        "ATELES_NOTIFY_EMAIL",
        "OPERATOR_EMAIL",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_ALLOWED_USER_ID",
    ):
        if (os.environ.get(name) or "").strip():
            configured.append(name)
        else:
            missing.append(name)
    log.info(
        f"consent_channel_selected channel={channel} source={source} "
        f"configured_fields={configured} missing_fields={missing}"
    )

    handler_names = list(dict.fromkeys([h.name for h, _ in triggered]))
    summaries = _pending_summaries(triggered)

    if channel in ("email", "payment_approval"):
        import payment_journal
        from consent_email import (
            needs_swarm_mailbox_hint,
            REASON_NEEDS_SWARM_MAILBOX,
            clear_consent_state,
            journal_path,
            match_key,
            journal_entry_for_item,
            journal_state_for_item,
            request_and_collect,
        )

        if channel == "payment_approval":
            import payment_approval

            consent = payment_approval.collect(
                triggered, yesterday_str, _parse_reply, notify=_notify
            )
        else:
            consent = request_and_collect(
                triggered,
                yesterday_str,
                clear_failure_dedupe=lambda: _clear_notify_dedupe(
                    _CONSENT_CHANNEL_DEDUPE_KEY
                ),
                on_unauthenticated_reply=lambda msg, key: _notify_unauthenticated_reply(
                    msg, key, handler_names=handler_names, yesterday_str=yesterday_str
                ),
                on_missing_token_reply=lambda msg, key: _notify(
                    msg, priority="blocker", dedupe_key=key,
                    email_eligible=False,
                ),
            )
        if consent.reason_code != REASON_NEEDS_SWARM_MAILBOX:
            _clear_notify_dedupe(_NEEDS_SWARM_MAILBOX_DEDUPE_KEY)
        if not consent.channel_ok:
            reason = consent.reason_code or "consent_request_send_failed"
            streak = _record_gate_failure(reason)
            failure = types.SimpleNamespace(
                kind="channel_error",
                error_code=None,
                error_detail=reason,
            )
            _emit_consent_escalation(
                failure,
                pending_handler_names=handler_names,
                yesterday_str=yesterday_str,
                gate_failure_streak=streak,
            )
            recovery = {
                "consent_request_send_failed": (
                    "request not delivered; next tick retries; check gws gmail +send"
                ),
                "consent_reply_read_failed": (
                    "replies could not be checked; check gws/mailbox; no payment executed"
                ),
                "payment_approval_unavailable": (
                    "Neotoma could not be read or written for the payment approval; "
                    "no payment executed; the sessions stay pending and the next "
                    "tick retries"
                ),
                "payment_journal_unreadable": (
                    "the payment journal could not be read or written; no payment "
                    "executed; inspect it before anything is paid"
                ),
                REASON_NEEDS_SWARM_MAILBOX: needs_swarm_mailbox_hint(),
            }.get(reason, "arm ATELES_NOTIFY_EMAIL/OPERATOR_EMAIL or reply to consent thread")
            _notify(
                _consent_failure_notify_body(
                    reason_code=reason,
                    pending_summaries=summaries,
                    recovery_hint=recovery,
                ),
                priority="blocker",
                # A standing config gap gets its own key so an earlier,
                # unrelated channel alert cannot suppress it (and vice versa).
                dedupe_key=(
                    _NEEDS_SWARM_MAILBOX_DEDUPE_KEY
                    if reason == REASON_NEEDS_SWARM_MAILBOX
                    else _CONSENT_CHANNEL_DEDUPE_KEY
                ),
                email_eligible=True,
            )
            # Leave day unclaimed so the next tick retries send/read.
            return False

        # Durable, obligation-keyed ordering (docs/foundation/payments.md):
        # record intent → execute → record outcome. Intent without an outcome
        # is UNKNOWN: held and escalated, never retried automatically.
        jpath = journal_path()

        def _journal_failure(detail: str) -> bool:
            log.error(f"payment_journal_unreadable — payments held: {detail}")
            _notify(
                _payment_journal_alert(detail),
                priority="blocker",
                dedupe_key=_payment_journal_alert_key(detail),
                email_eligible=True,
            )
            return False

        all_results = []
        newly_executed: set[str] = set()
        settled: set[str] = set()  # obligation already has a recorded outcome
        unknown: list[str] = []  # intent recorded, outcome never recorded
        terms_changed: set[str] = set()
        held_preflight: list[str] = []
        for item in consent.pending_items:
            key = match_key(item)
            label = f"{item.handler_name}:{item.match_id or 'solo'}"
            try:
                journal = payment_journal.load(jpath)
            except payment_journal.JournalError as exc:
                return _journal_failure(str(exc))
            state = journal_state_for_item(journal, item)
            if state == payment_journal.STATE_DONE:
                log.info(f"Already paid {label} — at-most-once skip.")
                settled.add(key)
                continue
            if state in (payment_journal.STATE_INTENT, payment_journal.STATE_FUNDING_PENDING,
                         payment_journal.STATE_FAILED):
                entry = journal_entry_for_item(journal, item) or {}
                if isinstance(item.handler, WiseTransferHandler):
                    _notify_wise_hold(entry, item.obligation)
                    continue
                log.error(
                    f"payment_outcome_unknown {label} — a transfer was attempted "
                    "and its outcome was never recorded; holding, not retrying."
                )
                unknown.append(label)
                continue
            if key not in consent.approved:
                if key in consent.skipped:
                    log.info(f"Skipping {label} (operator SKIP).")
                else:
                    log.info(f"Holding {label} (awaiting_approval).")
                continue
            if payment_journal.token_consumed(journal, key):
                log.error(f"Approval for {label} already consumed — holding.")
                unknown.append(label)
                continue
            handler = item.handler
            match = item.match
            # The live terms must still be the ones shown for consent.
            if not _payment_terms_current(item, label):
                terms_changed.add(key)
                continue
            # Preflight BEFORE intent: a payee that cannot be paid safely
            # (inactive/unknown recipient, unresolved payee) fails closed
            # without poisoning the journal, and is retried once fixed.
            if not _payment_preflight_safe(handler, match, label):
                held_preflight.append(label)
                continue
            try:
                wise = isinstance(handler, WiseTransferHandler)
                payment_journal.record_intent(
                    jpath, item.obligation, key, generation=item.generation,
                    rail="wise" if wise else None,
                    handler_name=handler.name if wise else None,
                    profile_entity_id=handler.profile.entity_id if wise else "",
                    task_id=handler.profile.neotoma_task_id if wise else "",
                    approved_terms_hash=item.obligation if wise else "",
                    payment_date=item.payment_date if wise else "",
                    match_id=(item.match_id or item.payment_date) if wise else "",
                    session_key=(
                        payment_journal.session_key(handler.name, item.match_id)
                        if wise and item.match_id else None
                    ),
                )
            except payment_journal.JournalError as exc:
                return _journal_failure(str(exc))
            log.info(f"Executing {label} payment...")
            _job = (
                _activity.started(f"executing {handler.name} payment")
                if _activity
                else None
            )
            try:
                if wise:
                    match["_wise_journal"] = (jpath, item.obligation)
                result = handler.execute(match)
            except Exception as _exc:
                # The rail may or may not have moved money. The intent stays
                # without an outcome, which the next tick holds as unknown.
                if _job:
                    _job.failed(
                        f"{handler.name} payment error: {type(_exc).__name__}"
                    )
                unknown.append(label)
                _notify_unknown_outcome(unknown, yesterday_str)
                raise
            status = (
                str(result.get("status") or "unreported")
                if isinstance(result, dict)
                else "unreported"
            )
            if wise:
                if status not in (STATUS_FUNDING_PENDING, STATUS_SUBMISSION_UNKNOWN,
                                  "not_submitted", "funding_rejected"):
                    unknown.append(label)
                    _notify_unknown_outcome(unknown, yesterday_str)
                    return _journal_failure("Wise handler returned without pending settlement")
            else:
                try:
                    payment_journal.record_outcome(jpath, item.obligation, status)
                except payment_journal.JournalError as exc:
                    unknown.append(label)
                    _notify_unknown_outcome(unknown, yesterday_str)
                    return _journal_failure(str(exc))
            all_results.append((handler, result))
            if not wise:
                newly_executed.add(key)
            if status not in ("sent", STATUS_FUNDING_PENDING, STATUS_SUBMISSION_UNKNOWN):
                log.error(f"payment_not_completed {label}: {result}")
            _outcome_priority, _outcome_body = _outcome_alert(item, result)
            _notify(
                _outcome_body,
                priority=_outcome_priority,
                dedupe_key=(f"monedula:wise_pending:{item.obligation}" if wise
                            else f"monedula:payment_outcome:{item.obligation}"),
                email_eligible=True,
            )
            log.info(f"{label} result: {result}")
            if _job:
                _job.finished(f"{handler.name} payment executed")

        if newly_executed:
            _reset_gate_failure_streak()
            _clear_notify_dedupe(_CONSENT_CHANNEL_DEDUPE_KEY)

        if unknown:
            _notify_unknown_outcome(unknown, yesterday_str)

        if terms_changed:
            # Drop the outstanding request so the next tick re-asks on the
            # current terms under a fresh generation.
            clear_consent_state()

        terminal = settled | newly_executed | consent.skipped
        for i in consent.pending_items:
            k = match_key(i)
            if k in consent.skipped:
                _resolve_item_session(i, "skipped")
            elif k in settled or k in newly_executed:
                _resolve_item_session(i, "settled")
        still_open = any(match_key(i) not in terminal for i in consent.pending_items)
        if still_open:
            log.info(
                f"Email consent: awaiting={sorted(consent.awaiting)} "
                f"skipped={sorted(consent.skipped)} "
                f"approved={sorted(consent.approved)} "
                f"unknown_outcome={len(unknown)} "
                f"executed_this_tick={len(newly_executed)} "
                f"— calendar leg stays unclaimed for later ticks."
            )
            return wise_reconcile_clean and not strandings and not unknown

        # Every match is terminal (approved or skipped). Record the day and
        # clear the fingerprint so a future pending set can re-email — unless
        # the profiles were degraded this tick, when other sessions may still
        # be owed.
        if profile_load_degraded or _has_pending_sessions():
            return wise_reconcile_clean and not strandings
        _mark_ran_today()
        clear_consent_state()
        _clear_notify_dedupe(_CONSENT_CHANNEL_DEDUPE_KEY)
        if not consent.approved and not newly_executed and not settled:
            log.info(
                f"Email consent: all skipped "
                f"(skipped={sorted(consent.skipped)}) — no execute."
            )
        elif not all_results and not newly_executed:
            log.info("Email consent: no new payments executed this tick.")
        else:
            log.info("Monedula email-consent run complete.")
        return wise_reconcile_clean and not strandings

    # channel == "telegram" — break-glass path (unchanged attendance phrases)
    import payment_journal
    from consent_email import (build_pending_items, journal_path,
                               journal_entry_for_item, journal_state_for_item)

    jpath = journal_path()

    def _telegram_journal_failure(detail: str) -> bool:
        log.error(f"payment_journal_unreadable — payments held: {detail}")
        _notify(
            _payment_journal_alert(detail),
            priority="blocker",
            dedupe_key=_payment_journal_alert_key(detail),
            email_eligible=True,
        )
        return False

    # An earlier transfer with no recorded outcome must never be converted
    # into a skipped session by a later Telegram reply (including "no").
    try:
        journal = payment_journal.load(jpath)
    except payment_journal.JournalError as exc:
        return _telegram_journal_failure(str(exc))
    # Reuse the email route's per-match identity, including its fallback for
    # multiple matches without calendar event ids.
    pending_items = build_pending_items(triggered, yesterday_str)
    item_by_match = {id(item.match): item for item in pending_items}
    held_unknown: list[str] = []
    eligible: list[tuple] = []
    for handler, matches in triggered:
        remaining = []
        for match in matches:
            item = item_by_match[id(match)]
            state = journal_state_for_item(journal, item)
            if state == payment_journal.STATE_DONE:
                _resolve_sessions([(handler, [match])], "settled")
            elif state in (payment_journal.STATE_INTENT, payment_journal.STATE_FUNDING_PENDING,
                           payment_journal.STATE_FAILED):
                entry = journal_entry_for_item(journal, item) or {}
                if isinstance(item.handler, WiseTransferHandler):
                    _notify_wise_hold(entry, item.obligation)
                else:
                    held_unknown.append(f"{handler.name}:{item.match_id or 'solo'}")
            else:
                remaining.append(match)
        if remaining:
            eligible.append((handler, remaining))
    if held_unknown:
        _notify_unknown_outcome(held_unknown, yesterday_str)
    triggered = eligible
    if not triggered:
        if (
            calendar_fetch_ok
            and not profile_load_degraded
            and not _has_pending_sessions()
        ):
            _mark_ran_today()
        return wise_reconcile_clean and not strandings and not held_unknown
    handler_names = list(dict.fromkeys(h.name for h, _ in triggered))
    summaries = _pending_summaries(triggered)

    preview_msg = _build_preview_message(triggered, yesterday_str, due_tasks=due_tasks)
    log.info("Sending payment preview to Telegram...")
    preview = telegram_send(preview_msg)

    # Wait for operator reply (2 minutes)
    poll_result = telegram_poll_approval(timeout_sec=120, preview=preview)

    if poll_result.kind in ("channel_error", "timeout"):
        # Channel failure, NOT a decline. Fail closed (no execute, same as a
        # decline) but make it LOUD instead of logging the byte-identical
        # "No payments approved" line a decline would produce (ateles#554):
        # that indistinguishability is precisely why a 0/480 gate went
        # unnoticed for ten weeks.
        streak = _record_gate_failure(poll_result.kind)
        log.error(
            f"Consent channel failed (kind={poll_result.kind}, "
            f"error_code={poll_result.error_code}, "
            f"detail={poll_result.error_detail!r}, "
            f"consecutive_failures={streak}) — blocking payments, NOT treating "
            "as a decline."
        )
        escalated = _emit_consent_escalation(
            poll_result,
            pending_handler_names=handler_names,
            yesterday_str=yesterday_str,
            gate_failure_streak=streak,
        )
        if not escalated:
            log.error(
                "consent-gate escalation could not be written to Neotoma — "
                "still blocking payment and notifying best-effort."
            )
        _notify(
            _consent_failure_notify_body(
                reason_code=poll_result.kind,
                pending_summaries=summaries,
                recovery_hint=(
                    "check Telegram break-glass vars or switch to email consent "
                    "(MONEDULA_CONSENT_CHANNEL=email, ATELES_NOTIFY_EMAIL=1, OPERATOR_EMAIL)"
                ),
            ),
            priority="blocker",
            dedupe_key=_CONSENT_CHANNEL_DEDUPE_KEY,
            email_eligible=True,
        )
        # Do NOT also call telegram_send here. `_notify` already routes BLOCKER
        # to Telegram via Apprise; a parallel telegram_send double-fires on the
        # first tick and bypasses the dedupe journal on every later tick while
        # the condition stays open (ateles#1128 / Falco).
        return False

    # poll_result.kind == "reply" from here — a genuine reply arrived, so the
    # channel demonstrably works. Any reply (including a decline) resets the
    # dead-gate streak: it proves the operator could see and respond to the
    # prompt, which is the property the streak exists to detect the absence of.
    _reset_gate_failure_streak()
    # The channel is demonstrably working again — release the dedupe key so a
    # FUTURE timeout (a genuine recurrence, not a continuation of this one)
    # notifies instead of staying silently suppressed forever (ateles#1127).
    _clear_notify_dedupe(_CONSENT_CHANNEL_DEDUPE_KEY)
    reply = poll_result.text
    approved = _parse_reply(reply, handler_names)

    if not approved:
        log.info(f"No payments approved (reply={reply!r}) — skipping all.")
        _resolve_sessions(triggered, "skipped")
        if (
            calendar_fetch_ok
            and not profile_load_degraded
            and not _has_pending_sessions()
        ):
            _mark_ran_today()
        telegram_send(f"⏭️ Monedula: skipped all payments for {yesterday_str}.")
        return wise_reconcile_clean and not strandings and not held_unknown

    log.info(f"Approved handlers: {approved}")

    # Execute approved payments
    all_results = []
    unknown: list[str] = list(held_unknown)
    terms_changed = False
    preflight_held = False
    for handler, matches in triggered:
        if handler.name not in approved:
            log.info(f"Skipping {handler.name} (not approved).")
            _resolve_sessions([(handler, matches)], "skipped")
            continue
        for match in matches:
            item = item_by_match[id(match)]
            obligation = item.obligation
            label = f"{handler.name}:{item.match_id or 'solo'}"
            try:
                journal = payment_journal.load(jpath)
            except payment_journal.JournalError as exc:
                return _telegram_journal_failure(str(exc))
            state = journal_state_for_item(journal, item)
            if state == payment_journal.STATE_DONE:
                _resolve_sessions([(handler, [match])], "settled")
                continue
            if state in (payment_journal.STATE_INTENT, payment_journal.STATE_FUNDING_PENDING,
                         payment_journal.STATE_FAILED):
                entry = journal_entry_for_item(journal, item) or {}
                if isinstance(item.handler, WiseTransferHandler):
                    _notify_wise_hold(entry, obligation)
                    continue
                log.error(f"payment_outcome_unknown {label} — holding, not retrying.")
                unknown.append(label)
                _notify_unknown_outcome(unknown, yesterday_str)
                continue
            if not _payment_terms_current(item, label):
                terms_changed = True
                continue
            if not _payment_preflight_safe(handler, match, label):
                preflight_held = True
                continue
            token = f"telegram:{obligation}"
            try:
                wise = isinstance(handler, WiseTransferHandler)
                payment_journal.record_intent(
                    jpath, obligation, token, generation=0,
                    rail="wise" if wise else None,
                    handler_name=handler.name if wise else None,
                    profile_entity_id=handler.profile.entity_id if wise else "",
                    task_id=handler.profile.neotoma_task_id if wise else "",
                    approved_terms_hash=item.obligation if wise else "",
                    payment_date=item.payment_date if wise else "",
                    match_id=(item.match_id or item.payment_date) if wise else "",
                    session_key=(
                        payment_journal.session_key(handler.name, item.match_id)
                        if wise and item.match_id else None
                    ),
                )
            except payment_journal.JournalError as exc:
                return _telegram_journal_failure(str(exc))
            log.info(f"Executing {handler.name} payment...")
            _job = _activity.started(f"executing {handler.name} payment") if _activity else None
            try:
                if wise:
                    match["_wise_journal"] = (jpath, obligation)
                result = handler.execute(match)
            except Exception as _exc:
                if _job:
                    _job.failed(f"{handler.name} payment error: {type(_exc).__name__}")
                _notify_unknown_outcome([label], yesterday_str)
                raise
            status = (
                str(result.get("status") or "unreported")
                if isinstance(result, dict)
                else "unreported"
            )
            if wise:
                if status not in (STATUS_FUNDING_PENDING, STATUS_SUBMISSION_UNKNOWN,
                                  "not_submitted", "funding_rejected"):
                    _notify_unknown_outcome([label], yesterday_str)
                    return _telegram_journal_failure("Wise handler returned without pending settlement")
            else:
                try:
                    payment_journal.record_outcome(jpath, obligation, status)
                except payment_journal.JournalError as exc:
                    _notify_unknown_outcome([label], yesterday_str)
                    return _telegram_journal_failure(str(exc))
                _resolve_sessions([(handler, [match])], "settled")
            all_results.append((handler, result))
            log.info(f"{handler.name} result: {result}")
            if _job:
                # Keep summary generic — no amounts, IBANs, or memos.
                _job.finished(f"{handler.name} payment executed")

    if (
        not terms_changed
        and not preflight_held
        and calendar_fetch_ok
        and not profile_load_degraded
        and not _has_pending_sessions()
    ):
        _mark_ran_today()

    # Send confirmation
    if not all_results:
        if unknown or terms_changed or preflight_held:
            return False
        telegram_send(f"⚠️ Monedula: no payments executed for {yesterday_str}.")
        return wise_reconcile_clean and not strandings

    confirmation_lines = [f"📋 Monedula results for {yesterday_str}:", ""]
    for handler, result in all_results:
        if hasattr(handler, "format_confirmation"):
            conf = handler.format_confirmation(result)
        else:
            conf = json.dumps(result, indent=2)
        confirmation_lines.append(conf)
        confirmation_lines.append("")

    confirmation_msg = "\n".join(confirmation_lines).rstrip()
    log.info("Sending confirmation to Telegram...")
    telegram_send(confirmation_msg)
    log.info("Monedula run complete.")
    return wise_reconcile_clean and not strandings and not unknown and not terms_changed and not preflight_held


def _alert_ref(message: str) -> str:
    """Log-safe reference to an alert: its length only, never its text (which
    can carry payee labels) and no hash (unsalted, so guessable)."""
    return f"{len(message)} chars"


def run_entrypoint() -> int:
    """Run one tick and return the process exit code.

    Non-zero when the run was not clean (stranded profile, failed consent
    channel) or when a clean run could not deliver an operator alert. The
    health streak is recorded AFTER the final alert, so it reflects every
    alert this run tried to send.
    """
    _notify("monedula started", priority="info")
    try:
        import payment_journal
        from consent_email import journal_path

        with payment_journal.single_writer(journal_path()):
            clean = main()
        if clean:
            _notify("monedula run complete", priority="info")
        else:
            log.error(
                "Monedula run incomplete — check payment reconciliation, "
                "profile, and consent alerts."
            )
        _record_notify_health()
        if not clean:
            return 1
        if _notify_undeliverable:
            # The run itself was clean, but an operator alert could not be
            # delivered: surface it as a failed run, not a clean one.
            log.error("Monedula run could not deliver an operator alert (see above).")
            return 1
        return 0
    except payment_journal.JournalError as exc:
        log.error("payment_journal_unreadable before tick: %s", exc)
        _notify(_payment_journal_alert(str(exc)), priority="blocker",
                dedupe_key=_payment_journal_alert_key(str(exc)), email_eligible=True)
        try:
            from handlers import load_handlers
            strandings = []
            load_handlers(strandings)
            escalate_strandings(strandings)
        except Exception:
            pass
        try:
            _record_notify_health()
        except Exception:
            pass
        return 1
    except Exception as exc:
        log.exception(f"Monedula fatal error: {exc}")
        _notify(f"monedula fatal error: {exc}", priority="blocker")
        try:
            telegram_send(f"🔴 Monedula fatal error: {exc}")
        except Exception:
            pass
        try:
            _record_notify_health()
        except Exception:  # noqa: BLE001 — bookkeeping must not mask the fatal exit
            pass
        return 1


def named_approval_cli(argv: list[str]) -> int:
    """The explicit approval-only command; argument errors never run a tick."""
    import argparse
    from off_series import OffSeriesError, raise_named_approval
    import payment_approval
    import payment_journal

    parser = argparse.ArgumentParser(description="Raise one named calendar approval")
    parser.add_argument("command", choices=["raise-off-series"])
    parser.add_argument("profile_id")
    parser.add_argument("event_id")
    args = parser.parse_args(argv)
    try:
        record_id, status = raise_named_approval(args.profile_id, args.event_id)
    except (OffSeriesError, payment_approval.ApprovalError,
            payment_journal.JournalError) as exc:
        print(f"approval refused: {exc}", file=sys.stderr)
        return 1
    print(f"{record_id} {status}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(named_approval_cli(sys.argv[1:]))
    sys.exit(run_entrypoint())
