"""
Unit tests for one-off (due-date-triggered) payment profiles.

Monedula was built for attendance-gated recurring payments: a calendar event
fires the handler. A one-off invoice has no session and no event, so profiles
without calendar_keywords were silently skipped at load time and could never
be paid by the daemon.

These tests lock the contract for the due-date trigger:

  * a one-off matches on or after its due date, never before
  * a malformed due date never fires a payment
  * the two trigger kinds do not bleed into each other — a recurring profile
    never matches on a date, a one-off never matches on a calendar event
  * a profile with neither trigger is rejected at load as unreachable
  * the payee can come from the profile itself (one-off payees are not
    standing contacts)

Run with: pytest execution/daemons/monedula/test_oneoff_trigger.py -v
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from handlers.btc_transfer import BtcTransferHandler
from handlers.payment_profile import PaymentProfile, load_profiles_from_neotoma
from handlers.wise_transfer import WiseTransferHandler, _load_contact
from test_strandings import _profile, _serve

TODAY = date.today()


def _oneoff(due: date | str, **kw) -> PaymentProfile:
    return PaymentProfile(
        prefix="INVOICE",
        label="Invoice",
        calendar_keywords=[],
        payment_type="wise",
        amount_eur=100,
        due_date=due if isinstance(due, str) else due.isoformat(),
        one_off=True,
        **kw,
    )


def _recurring(**kw) -> PaymentProfile:
    return PaymentProfile(
        prefix="THERAPY",
        label="Therapy",
        calendar_keywords=["therapy", "terapia"],
        payment_type="wise",
        amount_eur=60,
        **kw,
    )


def _timed_event(summary: str) -> dict:
    return {"summary": summary, "start": {"dateTime": "2026-11-11T20:00:00+00:00"}}


def _btc(due: date | str, *, keywords: list[str] | None = None) -> BtcTransferHandler:
    return BtcTransferHandler(PaymentProfile(
        prefix="SYNTHETIC", label="Synthetic invoice",
        calendar_keywords=[] if keywords is None else keywords,
        payment_type="btc", amount_eur=10, btc_address="synthetic-address",
        due_date=due if isinstance(due, str) else due.isoformat(), one_off=True,
    ))


def test_btc_one_off_matches_once_on_due_date_and_ignores_events() -> None:
    matches = _btc(TODAY).matches([{"summary": "Synthetic invoice"}] * 2)
    assert len(matches) == 1
    assert matches[0]["trigger"] == "due_date"
    assert matches[0]["due_date"] == TODAY.isoformat()


def test_btc_one_off_not_yet_due_does_not_match() -> None:
    assert _btc(TODAY + timedelta(days=1)).matches([]) == []


def test_btc_one_off_bad_or_absent_date_does_not_match() -> None:
    for due in ("invalid-date", "2026-13-01", ""):
        assert _btc(due).matches([]) == []


def test_btc_recurring_and_calendar_profiles_keep_calendar_trigger() -> None:
    recurring = _btc(TODAY, keywords=["synthetic"])
    assert recurring.matches([]) == []
    event = _timed_event("Synthetic session")
    assert recurring.matches([event]) == [{"event": event, "summary": event["summary"]}]
    calendar_only = _btc("", keywords=["synthetic"])
    assert calendar_only.matches([event]) == [{"event": event, "summary": event["summary"]}]


@pytest.mark.parametrize("status", ["archived", "paid"])
def test_closed_or_paid_btc_profile_is_not_loaded(monkeypatch, status) -> None:
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://synthetic.invalid")
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "tok-placeholder")
    _serve(monkeypatch, {"entities": [
        _profile(payment_type="btc", calendar_keywords=[],
                 due_date=TODAY.isoformat(), status=status),
        _profile(label="Other synthetic profile"),
    ]})
    profiles = load_profiles_from_neotoma()
    assert len(profiles) == 1
    assert profiles[0].label == "Other synthetic profile"


# ── The due-date trigger fires on or after the date, never before ────────────


def test_matches_on_due_date() -> None:
    h = WiseTransferHandler(_oneoff(TODAY))
    matches = h.matches([])
    assert len(matches) == 1
    assert matches[0]["trigger"] == "due_date"
    assert matches[0]["overdue_days"] == 0


def test_matches_when_overdue() -> None:
    h = WiseTransferHandler(_oneoff(TODAY - timedelta(days=9)))
    matches = h.matches([])
    assert len(matches) == 1
    assert matches[0]["overdue_days"] == 9


def test_does_not_match_before_due() -> None:
    h = WiseTransferHandler(_oneoff(TODAY + timedelta(days=1)))
    assert h.matches([]) == []


# ── A malformed date must never fire a payment ───────────────────────────────


def test_malformed_due_date_does_not_match() -> None:
    for bad in ("31/07/2026", "soon", "2026-13-01", "", "20260101",
                "2026-W01-1", " 2026-01-01", "2026-01-01 ", "٢٠٢٦-٠١-٠١"):
        h = WiseTransferHandler(_oneoff(bad))
        assert h.matches([]) == [], f"{bad!r} must not trigger a payment"


# ── The two trigger kinds stay separate ──────────────────────────────────────


def test_oneoff_ignores_calendar_events() -> None:
    """A due one-off must not multiply its match per calendar event."""
    h = WiseTransferHandler(_oneoff(TODAY))
    events = [{"summary": "Invoice something"}, {"summary": "Therapy"}]
    assert len(h.matches(events)) == 1


def test_recurring_still_matches_events() -> None:
    h = WiseTransferHandler(_recurring())
    assert len(h.matches([_timed_event("Therapy session")])) == 1


def test_recurring_does_not_match_without_events() -> None:
    """No calendar event means no recurring payment — the attendance gate."""
    h = WiseTransferHandler(_recurring())
    assert h.matches([]) == []


def test_recurring_unaffected_by_a_due_date() -> None:
    """A recurring profile is event-driven even if a due_date is present."""
    h = WiseTransferHandler(_recurring(due_date=TODAY.isoformat()))
    assert h.matches([]) == []
    assert len(h.matches([_timed_event("Terapia")])) == 1


# ── Payee resolution comes from the profile for one-offs ─────────────────────


def test_payee_from_profile(monkeypatch) -> None:
    monkeypatch.delenv("DATA_DIR", raising=False)
    profile = _oneoff(TODAY, wise_iban="XX00 1111", wise_recipient_name="ACME, S.L.")
    contact = _load_contact(profile)
    assert contact == {"name": "ACME, S.L.", "iban": "XX00 1111"}


def test_partial_payee_falls_back(monkeypatch) -> None:
    """Half a payee is not a payee — don't silently pay with a missing name."""
    monkeypatch.delenv("DATA_DIR", raising=False)
    profile = _oneoff(TODAY, wise_iban="XX00 1111")
    assert _load_contact(profile) is None


# ── Preview reflects the trigger kind ────────────────────────────────────────


def test_preview_shows_due_date(monkeypatch) -> None:
    monkeypatch.delenv("DATA_DIR", raising=False)
    profile = _oneoff(TODAY, wise_iban="XX00 1111", wise_recipient_name="ACME, S.L.")
    h = WiseTransferHandler(profile)
    text = h.preview(h.matches([])[0])
    assert "one-off invoice" in text
    assert TODAY.isoformat() in text


# ── Anti-replay: sent one-offs close task + archive profile ───────────────────


def _fake_close(monkeypatch, fake):
    from handlers import task_writes

    monkeypatch.setattr(task_writes, "make_client", fake.connection)


def test_close_one_off_sent_archives_profile_and_marks_task_done(monkeypatch) -> None:
    """A paid one-off must mark the task done and archive the profile."""
    from fake_neotoma import FakeNeotoma
    from handlers.wise_transfer import _close_one_off, _update_task

    fake = FakeNeotoma({"task_paid_1": {}, "prof_paid_1": {}})
    _fake_close(monkeypatch, fake)
    monkeypatch.setattr(
        "handlers.wise_transfer._find_task_id", lambda _profile: "task_paid_1"
    )

    profile = _oneoff(TODAY, entity_id="prof_paid_1")
    _update_task(profile, {"status": "sent", "transfer_id": "tr_1"})

    assert fake.entities["task_paid_1"]["status"] == "done"
    assert fake.entities["prof_paid_1"]["status"] == "archived"
    types = {p["entity_id"]: p["entity_type"] for p in fake.writes("status")}
    assert types == {"task_paid_1": "task", "prof_paid_1": "payment_profile"}

    # Direct SUT path: the same two status writes, no notes call.
    fake.posts.clear()
    _close_one_off(profile, "task_paid_1")
    assert [(p["entity_id"], p["field"], p["value"]) for p in fake.posts] == [
        ("task_paid_1", "status", "done"),
        ("prof_paid_1", "status", "archived"),
    ]


def test_update_task_manual_required_does_not_close_one_off(monkeypatch) -> None:
    """manual_required must leave the task open and the profile active."""
    from fake_neotoma import FakeNeotoma
    from handlers.wise_transfer import _update_task

    fake = FakeNeotoma({"task_manual_1": {}, "prof_manual_1": {}})
    _fake_close(monkeypatch, fake)
    monkeypatch.setattr(
        "handlers.wise_transfer._find_task_id", lambda _profile: "task_manual_1"
    )

    profile = _oneoff(TODAY, entity_id="prof_manual_1")
    _update_task(profile, {"status": "manual_required"})

    assert fake.writes("status") == [], "manual_required must not done/archive"


def test_close_one_off_empty_ids_warn_without_crash(monkeypatch, caplog) -> None:
    """Empty task_id / entity_id arms skip their update without raising."""
    import logging

    from fake_neotoma import FakeNeotoma
    from handlers.wise_transfer import _close_one_off

    fake = FakeNeotoma()
    _fake_close(monkeypatch, fake)

    profile = _oneoff(TODAY, entity_id="")
    with caplog.at_level(logging.WARNING):
        _close_one_off(profile, "")

    assert fake.posts == [], "empty ids must not write"
    assert any("no entity id" in r.message for r in caplog.records)


def test_close_one_off_failure_logged_not_raised(monkeypatch, caplog) -> None:
    """Cleanup failures are logged at ERROR; they must not propagate."""
    import logging

    from fake_neotoma import FakeNeotoma
    from handlers.wise_transfer import _close_one_off

    fake = FakeNeotoma({"task_fail_1": {}, "prof_fail_1": {}}, fail_correct=True)
    _fake_close(monkeypatch, fake)

    profile = _oneoff(TODAY, entity_id="prof_fail_1")
    with caplog.at_level(logging.ERROR):
        _close_one_off(profile, "task_fail_1")  # must not raise

    failed = [r for r in caplog.records if "ONE-OFF CLEANUP FAILED" in r.message]
    assert len(failed) == 2
    assert all(r.levelno == logging.ERROR for r in failed)
