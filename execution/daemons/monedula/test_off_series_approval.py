"""Named calendar approvals use synthetic events and an isolated journal."""

from __future__ import annotations

import sys
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import consent_email  # noqa: E402
import monedula  # noqa: E402
import off_series  # noqa: E402
import payment_approval  # noqa: E402
import payment_journal  # noqa: E402
from conftest import initialize_test_journal  # noqa: E402
from handler_base import matching_events  # noqa: E402
from test_payment_approval import FakeNeotoma  # noqa: E402
from test_session_payments import _World  # noqa: E402


EVENT = {
    "id": "synthetic-off-series-event",
    "status": "confirmed",
    "summary": "Synthetic class",
    "recurringEventId": "another-series",
    "start": {"dateTime": "2026-12-28T10:00:00+01:00"},
    "end": {"dateTime": "2026-12-28T11:00:00+01:00"},
}
REAL_CALENDAR_EVENT = off_series._calendar_event


class Handler:
    name = "synthetic"

    def __init__(self):
        self.execute_calls = []
        self.profile = SimpleNamespace(
            entity_id="ent_synthetic_profile", label="Synthetic class",
            calendar_keywords=["synthetic"],
            calendar_recurring_event_id="normal-series",
            payment_type="btc", amount_eur=10, btc_address="synthetic-address",
            wise_reference="", neotoma_task_id="", one_off=False,
        )

    def matches(self, events):
        return [{"event": event, "summary": event["summary"]}
                for event in matching_events(self.profile, events)]

    def payee_identity(self):
        return "btc|synthetic-address"

    def preview(self, match):
        return "Synthetic preview"

    def execute(self, match):
        self.execute_calls.append(match)
        return {"status": "sent", "handler": self.name}


@pytest.fixture
def route(monkeypatch, tmp_path):
    from handlers import load_handlers

    initialize_test_journal(tmp_path)
    monkeypatch.setenv("MONEDULA_CONSENT_CHANNEL", "payment_approval")
    handler = Handler()
    monkeypatch.setattr("handlers.load_handlers", lambda strandings=None: [handler])
    monkeypatch.setattr(monedula, "_now", lambda: datetime(2026, 12, 28, 12, tzinfo=timezone.utc))
    monkeypatch.setattr(off_series, "_calendar_event", lambda eid, calendar_id=None: (dict(EVENT), "primary"))
    neo = FakeNeotoma()

    def request(method, path, body=None):
        if path == "/entities/query" and "payment_key" not in body.get("snapshot_filters", {}):
            rows = [
                {"entity_id": neo.ids[key], "snapshot": dict(snap)}
                for key, snap in neo.rows.items()
                if snap["handler"] == body["snapshot_filters"]["handler"]["value"]
                and snap["session_date"] == body["snapshot_filters"]["session_date"]["value"]
            ]
            offset = body.get("offset", 0)
            return {"entities": rows[offset:offset + body["limit"]], "total": len(rows)}
        return neo.request(method, path, body)

    monkeypatch.setattr(payment_approval, "_request", request)
    return handler, neo


def test_named_off_series_event_raises_once_and_daemon_can_consume_signed_answer(route, monkeypatch):
    handler, neo = route
    assert handler.matches([EVENT]) == []  # normal matching is still series-bound
    record_id, status = off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert (record_id, status) == ("ent_0", "awaiting_operator")
    assert neo.writes == 1
    assert neo.only["reference"] == ""
    assert "memo" not in neo.only
    with pytest.raises(off_series.OffSeriesError, match="ent_0"):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert neo.writes == 1

    triggered = []
    off_series.append_pending(triggered, [handler], calendar_ok=True)
    assert len(triggered) == 1
    assert triggered[0][1][0]["event"]["id"] == EVENT["id"]
    assert consent_email.build_pending_items(triggered, "2026-12-28")[0].match_id == EVENT["id"]

    neo.only["status"] = "approved"
    monkeypatch.setattr(payment_approval, "authenticated_resolution",
                        lambda entity: ("approved", "attended synthetic"))
    result = payment_approval.collect(triggered, "2026-12-28", monedula._parse_reply)
    assert len(result.approved) == 1


def test_cli_prints_only_record_id_and_status(route, capsys):
    handler, neo = route
    code = monedula.named_approval_cli([
        "raise-off-series", "ent_synthetic_profile", EVENT["id"]
    ])
    output = capsys.readouterr()
    assert code == 0
    assert output.out == "ent_0 awaiting_operator\n"
    assert output.err == ""
    assert handler.execute_calls == []
    assert neo.writes == 1


def test_cli_refusal_prints_blocking_record(route, capsys):
    off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    code = monedula.named_approval_cli([
        "raise-off-series", "ent_synthetic_profile", EVENT["id"]
    ])
    output = capsys.readouterr()
    assert code == 1
    assert output.out == ""
    assert "approval ent_0 already blocks" in output.err


def test_second_event_for_same_profile_and_day_is_refused(route, monkeypatch):
    _handler, neo = route
    off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    second = {**EVENT, "id": "synthetic-second-event"}
    monkeypatch.setattr(off_series, "_calendar_event",
                        lambda eid, calendar_id=None: (second, "primary"))
    with pytest.raises(off_series.OffSeriesError, match="approval ent_0"):
        off_series.raise_named_approval("ent_synthetic_profile", second["id"])
    assert neo.writes == 1
    pending = payment_journal.pending_sessions(payment_journal.load(consent_email.journal_path()))
    assert list(pending) == ["synthetic:synthetic-off-series-event"]


def test_paid_journal_still_blocks_if_approval_was_later_rejected(route, monkeypatch):
    handler, neo = route
    off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    payment_journal.set_session_state(
        consent_email.journal_path(),
        payment_journal.session_key(handler.name, EVENT["id"]),
        payment_journal.SESSION_SETTLED,
    )
    neo.only["status"] = "rejected"
    second = {**EVENT, "id": "synthetic-second-event"}
    monkeypatch.setattr(off_series, "_calendar_event",
                        lambda eid, calendar_id=None: (second, "primary"))
    with pytest.raises(off_series.OffSeriesError, match="paid session synthetic"):
        off_series.raise_named_approval("ent_synthetic_profile", second["id"])
    assert neo.writes == 1


@pytest.mark.parametrize("status, message", [
    ("rejected", "paid session synthetic"),
    ("awaiting_operator", "approval ent_0 already blocks"),
    ("approved", "approval ent_0 already blocks"),
])
def test_overnight_session_blocks_second_approval(route, monkeypatch, status, message):
    handler, neo = route
    overnight = {**EVENT,
                 "start": {"dateTime": "2026-12-27T23:30:00+01:00"},
                 "end": {"dateTime": "2026-12-28T00:30:00+01:00"}}
    monkeypatch.setattr(off_series, "_calendar_event",
                        lambda eid, calendar_id=None: (overnight, "primary"))
    off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    path = consent_email.journal_path()
    key = payment_journal.session_key(handler.name, EVENT["id"])
    assert payment_journal.load(path)["sessions"][key]["session_date"] == "2026-12-27"
    payment_journal.set_session_state(path, key, payment_journal.SESSION_SETTLED)
    neo.only["status"] = status
    second = {**overnight, "id": "synthetic-second-event"}
    monkeypatch.setattr(off_series, "_calendar_event",
                        lambda eid, calendar_id=None: (second, "primary"))
    with pytest.raises(off_series.OffSeriesError, match=message):
        off_series.raise_named_approval("ent_synthetic_profile", second["id"])
    assert neo.writes == 1


@pytest.mark.parametrize("change", [
    {"end": {"dateTime": "2026-12-28T11:30:00+01:00"}},
    {"start": {"dateTime": "2026-12-27T23:30:00+01:00"}},
])
def test_changed_event_refuses_repeat_without_altering_journal(route, monkeypatch, change):
    _handler, neo = route
    off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    path = consent_email.journal_path()
    before = payment_journal.load(path)["sessions"].copy()
    changed = {**EVENT, **change}
    monkeypatch.setattr(off_series, "_calendar_event",
                        lambda eid, calendar_id=None: (changed, "primary"))
    neo.only["status"] = "rejected"
    with pytest.raises(payment_journal.JournalError, match="off-series session conflicts"):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert payment_journal.load(path)["sessions"] == before
    assert neo.writes == 1


def test_legacy_settled_session_uses_derived_end_date(route, monkeypatch):
    handler, neo = route
    overnight = {**EVENT,
                 "start": {"dateTime": "2026-12-27T23:30:00+01:00"},
                 "end": {"dateTime": "2026-12-28T00:30:00+01:00"}}
    monkeypatch.setattr(off_series, "_calendar_event",
                        lambda eid, calendar_id=None: (overnight, "primary"))
    off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    path = consent_email.journal_path()
    key = payment_journal.session_key(handler.name, EVENT["id"])
    data = payment_journal.load(path)
    del data["sessions"][key]["session_date"]
    payment_journal._write(path, data)
    assert payment_journal.off_series_session_date(data["sessions"][key]) == "2026-12-28"
    payment_journal.set_session_state(path, key, payment_journal.SESSION_SETTLED)
    neo.only["status"] = "rejected"
    second = {**EVENT, "id": "synthetic-second-event"}
    monkeypatch.setattr(off_series, "_calendar_event",
                        lambda eid, calendar_id=None: (second, "primary"))
    with pytest.raises(off_series.OffSeriesError, match="paid session synthetic"):
        off_series.raise_named_approval("ent_synthetic_profile", second["id"])
    assert neo.writes == 1


@pytest.mark.parametrize("change, message", [
    ({"summary": "Different lesson"}, "does not match"),
    ({"status": "cancelled"}, "not confirmed"),
    ({"status": "tentative"}, "not confirmed"),
    ({"status": "unexpected"}, "not confirmed"),
    ({"status": None}, "not confirmed"),
    ({"start": {"dateTime": "2026-12-29T10:00:00+01:00"}}, "has not started"),
    ({"start": {"dateTime": "2026-12-28T10:00:00+01:00"},
      "end": {"dateTime": "2026-12-28T14:00:00+01:00"}}, "has not ended"),
    ({"end": None}, "has not ended"),
])
def test_invalid_event_writes_nothing(route, monkeypatch, change, message):
    _handler, neo = route
    event = {**EVENT, **change}
    monkeypatch.setattr(off_series, "_calendar_event", lambda eid, calendar_id=None: (event, "primary"))
    with pytest.raises(off_series.OffSeriesError, match=message):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert neo.writes == 0
    assert payment_journal.pending_sessions(payment_journal.load(consent_email.journal_path())) == {}


def test_calendar_read_failure_writes_nothing(route, monkeypatch):
    _handler, neo = route
    def fail(_event_id):
        raise off_series.OffSeriesError("calendar event read failed")
    monkeypatch.setattr(off_series, "_calendar_event", fail)
    with pytest.raises(off_series.OffSeriesError, match="calendar event read failed"):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert neo.writes == 0
    assert payment_journal.pending_sessions(payment_journal.load(consent_email.journal_path())) == {}


def test_missing_event_writes_nothing(route, monkeypatch):
    _handler, neo = route
    def missing(_event_id):
        raise off_series.OffSeriesError("calendar event not found")
    monkeypatch.setattr(off_series, "_calendar_event", missing)
    with pytest.raises(off_series.OffSeriesError, match="not found"):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert neo.writes == 0
    assert payment_journal.pending_sessions(payment_journal.load(consent_email.journal_path())) == {}


def test_incomplete_approval_listing_writes_nothing(route, monkeypatch):
    _handler, neo = route
    original = payment_approval._request
    def incomplete(method, path, body=None):
        if path == "/entities/query" and "payment_key" not in body.get("snapshot_filters", {}):
            return {"entities": [], "total": 1}
        return original(method, path, body)
    monkeypatch.setattr(payment_approval, "_request", incomplete)
    with pytest.raises(payment_approval.ApprovalError, match="incomplete"):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert neo.writes == 0


def test_approval_write_failure_retains_retryable_event_without_payment(route, monkeypatch):
    handler, neo = route
    original = payment_approval.raise_request
    def failed(_item):
        raise payment_approval.ApprovalError("store unavailable")
    monkeypatch.setattr(payment_approval, "raise_request", failed)
    with pytest.raises(payment_approval.ApprovalError, match="store unavailable"):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert neo.writes == 0
    triggered = []
    off_series.append_pending(triggered, [handler], calendar_ok=True)
    assert triggered == []  # a journal marker alone cannot trigger payment
    monkeypatch.setattr(payment_approval, "raise_request", original)
    assert off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])[1] == "awaiting_operator"
    assert neo.writes == 1


def test_rejected_named_approval_reaches_daemon_for_cleanup(route):
    handler, neo = route
    off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    neo.only["status"] = "rejected"
    triggered = []
    off_series.append_pending(triggered, [handler], calendar_ok=True)
    assert len(triggered) == 1


def test_named_event_is_held_if_tick_uses_another_consent_channel(route, monkeypatch):
    handler, _neo = route
    off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    monkeypatch.setenv("MONEDULA_CONSENT_CHANNEL", "email")
    triggered = []
    off_series.append_pending(triggered, [handler], calendar_ok=True)
    assert triggered == []


def test_command_refuses_other_consent_channel_without_write(route, monkeypatch):
    _handler, neo = route
    monkeypatch.setenv("MONEDULA_CONSENT_CHANNEL", "email")
    with pytest.raises(off_series.OffSeriesError, match="signed payment approval"):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert neo.writes == 0


def test_wise_reference_is_refused_before_any_write(route):
    handler, neo = route
    handler.profile.payment_type = "wise"
    handler.profile.wise_reference = "synthetic reference"
    with pytest.raises(off_series.OffSeriesError, match="no memo"):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert neo.writes == 0


def test_calendar_id_read_distinguishes_not_found_from_failed_read(monkeypatch):
    monkeypatch.setattr(off_series.shutil, "which", lambda name: "/bin/gws")
    monkeypatch.setattr(monedula, "_gws_pages", lambda *a, **k: [
        {"id": "first"}, {"id": "second"}
    ])

    def get(cmd, **kwargs):
        calendar_id = json.loads(cmd[-1])["calendarId"]
        if calendar_id == "first":
            return subprocess.CompletedProcess(
                cmd, 1, "", json.dumps({"error": {"code": 404, "status": "NOT_FOUND"}}))
        return subprocess.CompletedProcess(cmd, 0, json.dumps(EVENT), "")

    monkeypatch.setattr(off_series.subprocess, "run", get)
    event, calendar_id = REAL_CALENDAR_EVENT(EVENT["id"])
    assert (event["id"], calendar_id) == (EVENT["id"], "second")

    def failed(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "calendar unavailable")

    monkeypatch.setattr(off_series.subprocess, "run", failed)
    with pytest.raises(off_series.OffSeriesError, match="read failed"):
        REAL_CALENDAR_EVENT(EVENT["id"])


def test_unknown_calendar_read_refuses_before_approval(route, monkeypatch):
    _handler, neo = route
    monkeypatch.setattr(off_series.shutil, "which", lambda name: "/bin/gws")
    monkeypatch.setattr(monedula, "_gws_pages", lambda *a, **k: [
        {"id": "first"}, {"id": "second"}
    ])
    monkeypatch.setattr(off_series, "_calendar_event", REAL_CALENDAR_EVENT)
    for stdout, stderr in [
        ("", "calendar unavailable"),
        (json.dumps({"error": {"code": 503, "status": "UNAVAILABLE"}}), "404 NOT_FOUND"),
    ]:
        def get(cmd, **kwargs):
            if json.loads(cmd[-1])["calendarId"] == "first":
                return subprocess.CompletedProcess(cmd, 1, stdout, stderr)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(EVENT), "")

        monkeypatch.setattr(off_series.subprocess, "run", get)
        with pytest.raises(off_series.OffSeriesError, match="read failed"):
            off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
        assert neo.writes == 0


@pytest.mark.parametrize("stdout, stderr", [
    (json.dumps({"error": {"code": 404, "status": "NOT_FOUND"}}),
     json.dumps({"error": {"code": 503, "status": "UNAVAILABLE"}})),
    (json.dumps({"error": {"code": 503, "status": "UNAVAILABLE"}}),
     json.dumps({"error": {"code": 404, "status": "NOT_FOUND"}})),
])
def test_conflicting_calendar_errors_refuse_before_approval(
        route, monkeypatch, stdout, stderr):
    _handler, neo = route
    monkeypatch.setattr(off_series.shutil, "which", lambda name: "/bin/gws")
    monkeypatch.setattr(monedula, "_gws_pages", lambda *a, **k: [
        {"id": "first"}, {"id": "second"}
    ])
    monkeypatch.setattr(off_series, "_calendar_event", REAL_CALENDAR_EVENT)
    reads = []

    def get(cmd, **kwargs):
        calendar_id = json.loads(cmd[-1])["calendarId"]
        reads.append(calendar_id)
        if calendar_id == "first":
            return subprocess.CompletedProcess(cmd, 1, stdout, stderr)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(EVENT), "")

    monkeypatch.setattr(off_series.subprocess, "run", get)
    with pytest.raises(off_series.OffSeriesError, match="calendar event read failed"):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert reads == ["first"]
    assert neo.writes == 0


def test_same_event_on_two_calendars_is_ambiguous(route, monkeypatch):
    _handler, neo = route
    monkeypatch.setattr(off_series.shutil, "which", lambda name: "/bin/gws")
    monkeypatch.setattr(monedula, "_gws_pages", lambda *a, **k: [
        {"id": "first"}, {"id": "second"}
    ])
    monkeypatch.setattr(off_series, "_calendar_event", REAL_CALENDAR_EVENT)
    monkeypatch.setattr(off_series.subprocess, "run", lambda cmd, **kwargs:
                        subprocess.CompletedProcess(cmd, 0, json.dumps(EVENT), ""))
    with pytest.raises(off_series.OffSeriesError, match="ambiguous"):
        off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert neo.writes == 0


def test_unrecognised_event_status_is_not_appended(route, monkeypatch):
    handler, neo = route
    off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    neo.writes = 0
    event = {**EVENT, "status": "unexpected"}
    monkeypatch.setattr(off_series, "_calendar_event",
                        lambda eid, calendar_id=None: (event, "primary"))
    triggered = []
    off_series.append_pending(triggered, [handler], calendar_ok=True)
    assert triggered == []
    assert neo.writes == 0


def _approval_row(entity_id, *, status="awaiting_operator", handler="synthetic",
                  session_date="2026-12-28"):
    return {"entity_id": entity_id, "snapshot": {
        "handler": handler, "session_date": session_date,
        "payee_display_name": "Synthetic class", "status": status,
    }}


@pytest.mark.parametrize("rows, total, has_more, message", [
    ([_approval_row("a", status="unexpected")], 1, None, "malformed"),
    ([None], 1, None, "malformed"),
    ([_approval_row("a", handler="other")], 1, None, "malformed"),
    ([_approval_row("a", session_date="2026-12-27")], 1, None, "malformed"),
    ([_approval_row("a")], 1, True, "inconsistent paging"),
])
def test_same_payee_listing_refuses_bad_rows_and_paging(
        route, monkeypatch, rows, total, has_more, message):
    _handler, neo = route
    def request(method, path, body=None):
        data = {"entities": rows, "total": total}
        if has_more is not None:
            data["has_more"] = has_more
        return data
    monkeypatch.setattr(payment_approval, "_request", request)
    with pytest.raises(payment_approval.ApprovalError, match=message):
        payment_approval.blocking_same_payee_day("synthetic", "2026-12-28")
    assert neo.writes == 0


@pytest.mark.parametrize("later_row", [
    _approval_row("first"),
    _approval_row("second", status="unexpected"),
])
def test_same_payee_listing_validates_every_page_after_blocker(
        route, monkeypatch, later_row):
    _handler, neo = route
    first_page = [_approval_row("first")] + [
        _approval_row(f"other-{n}", status="rejected") for n in range(99)
    ]
    calls = []
    def request(method, path, body=None):
        calls.append((body["limit"], body["offset"]))
        return {"entities": first_page if body["offset"] == 0 else [later_row],
                "total": 101, "has_more": body["offset"] == 0}
    monkeypatch.setattr(payment_approval, "_request", request)
    with pytest.raises(payment_approval.ApprovalError, match="malformed"):
        payment_approval.blocking_same_payee_day("synthetic", "2026-12-28")
    assert calls == [(100, 0), (100, 100)]
    assert neo.writes == 0


def test_same_payee_blocker_on_second_page(route, monkeypatch):
    _handler, neo = route
    first_page = [_approval_row(f"rejected-{n}", status="rejected")
                  for n in range(100)]
    calls = []
    def request(method, path, body=None):
        calls.append((body["limit"], body["offset"]))
        return {"entities": first_page if body["offset"] == 0 else
                [_approval_row("page-two")], "total": 101,
                "has_more": body["offset"] == 0}
    monkeypatch.setattr(payment_approval, "_request", request)
    assert payment_approval.blocking_same_payee_day(
        "synthetic", "2026-12-28") == "page-two"
    assert calls == [(100, 0), (100, 100)]
    assert neo.writes == 0


def test_signed_named_approval_executes_once_in_daemon(monkeypatch, tmp_path):
    handler = Handler()
    world = _World(monkeypatch, tmp_path, handler)
    world.now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
    world.calendars["primary"] = []  # outside the ordinary series and window
    monkeypatch.setenv("MONEDULA_CONSENT_CHANNEL", "payment_approval")
    monkeypatch.setattr(off_series, "_calendar_event",
                        lambda eid, calendar_id=None: (dict(EVENT), "primary"))
    neo = FakeNeotoma()

    def request(method, path, body=None):
        if path == "/entities/query" and "payment_key" not in body.get("snapshot_filters", {}):
            rows = [{"entity_id": neo.ids[k], "snapshot": dict(s)}
                    for k, s in neo.rows.items()]
            return {"entities": rows[body.get("offset", 0):], "total": len(rows)}
        return neo.request(method, path, body)

    monkeypatch.setattr(payment_approval, "_request", request)
    record_id, status = off_series.raise_named_approval("ent_synthetic_profile", EVENT["id"])
    assert (record_id, status) == ("ent_0", "awaiting_operator")
    world.tick()
    assert handler.execute_calls == []
    neo.only["status"] = "approved"
    monkeypatch.setattr(payment_approval, "authenticated_resolution",
                        lambda entity: ("approved", "attended synthetic"))
    world.tick(minutes=15)
    assert len(handler.execute_calls) == 1
    world.tick(minutes=15)
    assert len(handler.execute_calls) == 1
