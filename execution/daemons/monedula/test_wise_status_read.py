"""Status reads against the real transfer response shape; journals under tmp_path.

Wise is never contacted: the transport (``_wise_get``) is replaced and returns
the synthetic body in ``fake_wise``.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import consent_email  # noqa: E402
import monedula  # noqa: E402
import payment_journal as journal  # noqa: E402
import wise_reconcile  # noqa: E402
from fake_neotoma import FakeNeotoma  # noqa: E402
from fake_wise import transfer_body  # noqa: E402
from handlers import task_writes  # noqa: E402
from handlers import wise_transfer as wise  # noqa: E402
from handlers.payment_profile import PaymentProfile  # noqa: E402

SENT = "outgoing_payment_sent"
RETURNS = ("bounced_back", "charged_back", "cancelled", "funds_refunded")


def _without(field: str) -> dict:
    return {k: v for k, v in transfer_body(SENT).items() if k != field}


class Rail:
    """A pending, funded attempt plus a replaceable Wise response and clock."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                 amount: Decimal | int = 1) -> None:
        self.profile = PaymentProfile(
            prefix="SYNTHETIC",
            label="Synthetic",
            calendar_keywords=[],
            payment_type="wise",
            amount_eur=amount,
            one_off=True,
            due_date="2026-01-01",
            entity_id="synthetic-profile",
            neotoma_task_id="synthetic-task",
            wise_recipient_id=5,
            wise_recipient_name="Synthetic",
        )
        self.handler = wise.WiseTransferHandler(self.profile)
        self.path = tmp_path / journal.JOURNAL_NAME
        journal.init_journal(self.path)
        journal.record_intent(
            self.path,
            "obligation",
            "approval",
            generation=1,
            rail="wise",
            handler_name=self.handler.name,
            session_key="synthetic:session",
            profile_entity_id="synthetic-profile",
            task_id="synthetic-task",
            approved_terms_hash=consent_email.obligation_key(
                self.handler, "2026-01-01", ""
            ),
            payment_date="2026-01-01",
            match_id="2026-01-01",
        )
        journal.record_transfer_created(self.path, "obligation", 3)
        journal.record_funding_pending(self.path, "obligation", 3, "COMPLETED")
        self.neotoma = FakeNeotoma(
            {
                "synthetic-task": {"status": "awaiting_approval", "notes": "prior"},
                "synthetic-profile": {"status": "active"},
            }
        )
        self.body: object = transfer_body(SENT)
        self.requests: list[str] = []
        self.alerts: list[str] = []
        self.now = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(consent_email, "journal_path", lambda: self.path)
        monkeypatch.setattr(task_writes, "make_client", self.neotoma.connection)
        monkeypatch.setenv("WISE_API_TOKEN", "synthetic-token")
        monkeypatch.setattr(wise, "_wise_get", self._get)
        monkeypatch.setattr(wise_reconcile, "_utc_now", lambda: self.now)
        monkeypatch.setattr(
            monedula, "_notify", lambda text, **kw: self.alerts.append(text)
        )

    def _get(self, token: str, path: str) -> object:
        self.requests.append(path)
        return self.body

    def tick(self) -> bool:
        return monedula._reconcile_wise_entries([self.handler])

    def row(self) -> dict:
        return journal.load(self.path)["obligations"]["obligation"]

    def confirm_sent(self) -> None:
        assert self.tick() is True
        assert self.row()["outcome_status"] == "sent"
        journal.schedule_wise_check(self.path, "obligation", time.time() - 1)
        self.alerts.clear()


@pytest.fixture
def rail(tmp_path, monkeypatch) -> Rail:
    return Rail(tmp_path, monkeypatch)


def test_fixture_carries_exactly_the_response_field_names():
    assert set(transfer_body(SENT)) == {
        "id",
        "user",
        "targetAccount",
        "sourceAccount",
        "quote",
        "quoteUuid",
        "status",
        "reference",
        "rate",
        "created",
        "business",
        "details",
        "hasActiveIssues",
        "sourceCurrency",
        "sourceValue",
        "targetCurrency",
        "targetValue",
        "customerTransactionId",
        "payinSessionId",
        "transferRequest",
        "type",
    }


def test_sent_transfer_is_confirmed_end_to_end(rail):
    assert rail.tick() is True
    assert rail.requests == ["/v1/transfers/3"]
    row = rail.row()
    assert (row["state"], row["outcome_status"], row["last_status"]) == (
        "done",
        "sent",
        SENT,
    )
    assert row["last_occurred_at"] == rail.now.isoformat()  # not the body's `created`
    assert row["effects_applied"] is True
    assert (
        journal.session_state(journal.load(rail.path), "synthetic:session") == "settled"
    )
    assert rail.neotoma.entities["synthetic-task"]["status"] == "done"
    assert any("confirmed sent" in text for text in rail.alerts)


def test_one_cent_short_stays_pending_and_notifies(tmp_path, monkeypatch):
    rail = Rail(tmp_path, monkeypatch, Decimal("1.01"))
    before = rail.path.read_bytes()
    assert rail.tick() is False
    assert rail.path.read_bytes() == before
    assert rail.neotoma.posts == []
    assert any("funded amount 1.00 EUR differs from expected 1.01 EUR" in text
               and "payment record and task remain pending" in text
               and "Check the transfer in Wise; do not pay again" in text
               for text in rail.alerts)


def test_exact_cents_funded_marks_done(tmp_path, monkeypatch):
    rail = Rail(tmp_path, monkeypatch, Decimal("1.01"))
    rail.body = {**transfer_body(SENT), "sourceValue": Decimal("1.01")}
    assert rail.tick() is True
    assert rail.row()["state"] == "done"
    assert rail.neotoma.entities["synthetic-task"]["status"] == "done"


@pytest.mark.parametrize("field", ["sourceCurrency", "targetCurrency"])
def test_non_eur_transfer_cannot_be_marked_done(rail, field):
    rail.body = {**transfer_body(SENT), field: "USD"}
    assert rail.tick() is False
    assert rail.row()["state"] == "funding_pending"
    assert any("status response was not usable" in text for text in rail.alerts)


def test_observation_is_stamped_before_the_request_is_sent(monkeypatch):
    order: list[str] = []
    when = datetime(2026, 3, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        wise_reconcile, "_utc_now", lambda: order.append("stamp") or when
    )

    def transport(token, path):
        order.append("request")
        return transfer_body(SENT)

    assert wise_reconcile.read_transfer_status("synthetic", 3, transport, 1) == (
        SENT,
        when.isoformat(),
    )
    assert order == ["stamp", "request"]


def test_observation_time_is_timezone_aware_utc():
    _, observed_at = wise_reconcile.read_transfer_status(
        "synthetic", 3, lambda *_: transfer_body(SENT), 1
    )
    assert datetime.fromisoformat(observed_at).utcoffset().total_seconds() == 0


@pytest.mark.parametrize("status", RETURNS)
def test_each_return_after_sent_raises_the_discrepancy_alert(rail, status):
    rail.confirm_sent()
    rail.body = transfer_body(status)
    rail.now = datetime(2026, 3, 2, 12, 0, tzinfo=timezone.utc)
    rail.tick()
    row = rail.row()
    assert row["last_status"] == row["discrepancy_status"] == status
    assert row["last_occurred_at"] == rail.now.isoformat()
    assert row["outcome_status"] == "sent"  # history is not rewritten
    assert any(
        f"was previously sent, but latest status is {status}" in text
        for text in rail.alerts
    )


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(None, id="not-a-dict"),
        pytest.param(_without("id"), id="missing-id"),
        pytest.param({**transfer_body(SENT), "id": 4}, id="other-id"),
        pytest.param(_without("status"), id="missing-status"),
        pytest.param(transfer_body(""), id="empty-status"),
        pytest.param(
            {**transfer_body(SENT), "status": ["outgoing_payment_sent"]},
            id="non-string-status",
        ),
        pytest.param(_without("sourceValue"), id="missing-source-value"),
        pytest.param({**transfer_body(SENT), "sourceValue": "invalid"},
                     id="malformed-source-value"),
    ],
)
def test_unusable_response_records_nothing(rail, body):
    before = rail.path.read_bytes()
    rail.body = body
    assert rail.tick() is False
    assert rail.path.read_bytes() == before
    assert rail.neotoma.posts == []
    assert any(
        "status response was not usable" in text and "do not pay again" in text
        for text in rail.alerts
    )


def test_sent_transfer_without_live_profile_stays_pending(rail):
    before = rail.path.read_bytes()
    assert monedula._reconcile_wise_entries([]) is False
    assert rail.path.read_bytes() == before
    assert rail.row()["state"] == "funding_pending"
    assert rail.neotoma.posts == []
    assert any("payment record and task remain pending" in text
               and "do not pay again" in text for text in rail.alerts)


@pytest.mark.parametrize("source_value", [None, "invalid", "0.99"])
def test_sent_effects_recovery_requires_exact_amount(rail, source_value):
    journal.record_wise_status(
        rail.path, "obligation", 3, SENT, rail.now.isoformat()
    )
    before = rail.path.read_bytes()
    rail.body = {**transfer_body(SENT), "sourceValue": source_value}
    assert rail.tick() is False
    assert rail.path.read_bytes() == before
    assert rail.neotoma.posts == []
    assert journal.session_state(journal.load(rail.path), "synthetic:session") != "settled"
    expected_detail = ("funded amount 0.99 EUR differs from expected 1.00 EUR"
                       if source_value == "0.99" else "amount or status could not be verified")
    assert any(expected_detail in text and "payment record and task remain pending" in text
               and "do not pay again" in text for text in rail.alerts)


def test_sent_effects_recovery_without_live_profile_stays_pending(rail):
    journal.record_wise_status(rail.path, "obligation", 3, SENT, rail.now.isoformat())
    before = rail.path.read_bytes()
    assert monedula._reconcile_wise_entries([]) is False
    assert rail.path.read_bytes() == before
    assert rail.neotoma.posts == []
    assert journal.session_state(journal.load(rail.path), "synthetic:session") != "settled"
    assert any("payment record and task remain pending" in text for text in rail.alerts)


def test_sent_effects_recovery_with_exact_amount_applies_effects(rail):
    journal.record_wise_status(rail.path, "obligation", 3, SENT, rail.now.isoformat())
    assert rail.tick() is True
    assert rail.row()["effects_applied"] is True
    assert rail.neotoma.entities["synthetic-task"]["status"] == "done"
    assert journal.session_state(journal.load(rail.path), "synthetic:session") == "settled"


def test_sent_effects_recovery_holds_if_status_is_no_longer_sent(rail):
    journal.record_wise_status(rail.path, "obligation", 3, SENT, rail.now.isoformat())
    rail.body = transfer_body("bounced_back")
    assert rail.tick() is False
    assert rail.row()["timestamp_conflict_status"] == "bounced_back"
    assert rail.row().get("effects_applied") is not True
    assert rail.neotoma.posts == []
    assert any("two Wise reads" in text for text in rail.alerts)


@pytest.mark.parametrize("failure", ["missing-token", "read-failed"])
def test_sent_effects_recovery_holds_when_read_unavailable(rail, monkeypatch, failure):
    journal.record_wise_status(rail.path, "obligation", 3, SENT, rail.now.isoformat())
    before = rail.path.read_bytes()
    if failure == "missing-token":
        monkeypatch.delenv("WISE_API_TOKEN")
    else:
        monkeypatch.setattr(wise, "_wise_get", lambda *_: (_ for _ in ()).throw(
            TimeoutError("synthetic timeout")))
    assert rail.tick() is False
    assert rail.path.read_bytes() == before
    assert rail.neotoma.posts == []
    assert any("payment record and task remain pending" in text for text in rail.alerts)


def test_status_read_refuses_absent_expected_amount():
    with pytest.raises(wise_reconcile.TransferReadError, match="without its profile"):
        wise_reconcile.read_transfer_status(
            "synthetic", 3, lambda *_: transfer_body(SENT)
        )


def test_unfamiliar_status_stays_unresolved(rail):
    before = rail.path.read_bytes()
    rail.body = transfer_body("some_new_status")
    assert rail.tick() is False
    assert rail.path.read_bytes() == before
    assert rail.neotoma.posts == []


def test_clock_moved_back_is_not_recorded_or_clean(rail, caplog):
    rail.confirm_sent()
    before = rail.path.read_bytes()
    rail.body = transfer_body("bounced_back")
    rail.now = datetime(2026, 2, 28, tzinfo=timezone.utc)
    with caplog.at_level(logging.WARNING):
        assert rail.tick() is False
    assert rail.path.read_bytes() == before
    assert any(
        record.levelno == logging.WARNING
        and "earlier than the recorded observation" in record.getMessage()
        for record in caplog.records
    )


def test_newer_observation_written_during_the_read_is_not_reported_clean(
    rail, monkeypatch, caplog
):
    record = journal.record_wise_status

    def other_writer_first(path, obligation, transfer_id, status, occurred_at):
        record(path, obligation, transfer_id, "processing", "2026-03-02T00:00:00+00:00")
        return record(path, obligation, transfer_id, status, occurred_at)

    monkeypatch.setattr(journal, "record_wise_status", other_writer_first)
    with caplog.at_level(logging.WARNING):
        assert rail.tick() is False
    assert rail.row()["last_status"] == "processing"
    assert rail.neotoma.posts == []
    assert "earlier than the recorded observation" in caplog.text


def _run_report(rail, tmp_path, monkeypatch, capsys, extra: dict) -> dict:
    snapshots = tmp_path / "snapshots.json"
    snapshots.write_text(json.dumps({"transfers": {"3": rail.body}, **extra}))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "wise_reconcile.py",
            "report",
            "--journal",
            str(rail.path),
            "--transfer-snapshots",
            str(snapshots),
        ],
    )
    assert wise_reconcile._report_command() == 0
    return json.loads(capsys.readouterr().out)["rows"][0]


def test_report_with_observed_at_classifies_raw_bodies(
    rail, tmp_path, monkeypatch, capsys
):
    rail.confirm_sent()
    row = _run_report(
        rail, tmp_path, monkeypatch, capsys, {"observed_at": "2026-03-02T00:00:00Z"}
    )
    assert (row["category"], row["wise_status"]) == ("sent, amount unverified", SENT)


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="absent"),
        pytest.param({"observed_at": None}, id="null"),
        pytest.param({"observed_at": 1}, id="number"),
        pytest.param({"observed_at": "yesterday"}, id="not-a-date"),
        pytest.param({"observed_at": "2026-03-02T00:00:00"}, id="no-timezone"),
        pytest.param({"observed_at": "2026-02-28T00:00:00Z"}, id="older-than-journal"),
    ],
)
def test_report_without_usable_observed_at_never_says_sent(
    rail, tmp_path, monkeypatch, capsys, extra
):
    rail.confirm_sent()
    row = _run_report(rail, tmp_path, monkeypatch, capsys, extra)
    assert (row["category"], row["wise_status"]) == ("unresolved", SENT)
