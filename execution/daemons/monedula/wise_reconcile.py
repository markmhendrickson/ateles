"""Read a Wise transfer's latest status without interpreting funding as payment.

``GET /v1/transfers/{id}`` states the transfer's current status and gives no
time for it, so reads are ordered by when this process made each request. The
transport is injectable so tests never contact Wise. An unusable response raises
and leaves the journal's retry hold in place.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

TRANSFER_STATUSES = frozenset({
    "incoming_payment_waiting", "incoming_payment_initiated", "processing",
    "funds_converted", "outgoing_payment_sent", "bounced_back",
    "charged_back", "cancelled", "funds_refunded", "unknown",
})
RETURN_STATUSES = frozenset({"bounced_back", "charged_back", "cancelled", "funds_refunded"})
MONITOR_DAYS = 30
FIRST_BUSINESS_DAYS = 3


class TransferReadError(ValueError):
    """The transfer response cannot prove a current payment state."""


class FundedAmountMismatch(TransferReadError):
    """A sent transfer has a usable amount that differs from the obligation."""

    def __init__(self, expected: Decimal, funded: Decimal) -> None:
        self.expected = expected
        self.funded = funded
        super().__init__("Wise funded amount does not match amount owed")


def _stamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise TransferReadError("Wise transfer timestamp missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TransferReadError("Wise transfer timestamp invalid") from exc
    if parsed.tzinfo is None:
        raise TransferReadError("Wise transfer timestamp has no timezone")
    return parsed.astimezone(timezone.utc)


def compare_observation(
    status: str, occurred_at: str, last_status: str | None,
    last_occurred_at: str | None,
) -> str:
    """Order transfer reads; equal instants with different statuses are unknown.

    ``occurred_at`` is the time the read was requested (the journal keeps it in
    ``last_occurred_at``); Wise provides no time for a status.
    """
    current = _stamp(occurred_at)
    if last_occurred_at is None:
        return "later"
    previous = _stamp(last_occurred_at)
    if current < previous:
        return "earlier"
    if current > previous:
        return "later"
    return "same" if status == last_status else "conflict"


def current_status(body: Any, transfer_id: int) -> str:
    """Return the current status a transfer response states for ``transfer_id``.

    The body has no status time. Its ``created`` field is when the transfer was
    created, and is never used to order status reads.
    """
    if not isinstance(body, dict):
        raise TransferReadError("Wise transfer body malformed")
    returned_id = body.get("id")
    if type(returned_id) is not int or returned_id != transfer_id:
        raise TransferReadError("Wise transfer response id missing or different")
    status = body.get("status")
    if not isinstance(status, str) or not status:
        raise TransferReadError("Wise transfer status missing")
    # Unknown values are unresolved, never a paid result.
    return status


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def read_transfer_status(
    token: str, transfer_id: int, transport: Callable[[str, str], Any],
    expected_amount: Decimal | int | None = None,
) -> tuple[str, str]:
    """Return ``(current status, observation time)`` for one transfer read."""
    if not isinstance(transfer_id, int) or transfer_id <= 0:
        raise TransferReadError("Wise transfer id invalid")
    # Stamped before the request is sent: a slow response must not look newer
    # than a read that was requested after it.
    observed_at = _utc_now().isoformat()
    body = transport(token, f"/v1/transfers/{transfer_id}")
    status = current_status(body, transfer_id)
    if status == "outgoing_payment_sent":
        if expected_amount is None:
            raise TransferReadError("Wise amount cannot be checked without its profile")
        from handlers.payment_profile import parse_amount_eur

        if body.get("sourceCurrency") != "EUR" or body.get("targetCurrency") != "EUR":
            raise TransferReadError("Wise transfer currency was not usable")
        try:
            funded = body.get("sourceValue")
            if isinstance(funded, float):
                funded = str(funded)  # test transports may supply JSON-decoded floats
            funded_amount = parse_amount_eur(funded)
            expected = parse_amount_eur(expected_amount)
        except (TypeError, ValueError) as exc:
            raise TransferReadError("Wise funded amount missing or malformed") from exc
        if funded_amount != expected:
            raise FundedAmountMismatch(expected, funded_amount)
    return status, observed_at


def next_check_at(confirmed_at: datetime, now: datetime) -> datetime | None:
    """Next day, daily for three business days, then weekly through day 30."""
    confirmed_at = confirmed_at.astimezone(timezone.utc)
    now = now.astimezone(timezone.utc)
    horizon = confirmed_at + timedelta(days=MONITOR_DAYS)
    if now >= horizon:
        return None
    candidates = [confirmed_at + timedelta(days=1)]
    day = confirmed_at.date()
    business_days = 0
    while business_days < FIRST_BUSINESS_DAYS:
        day += timedelta(days=1)
        if day.weekday() < 5:
            business_days += 1
            candidates.append(datetime.combine(day, confirmed_at.timetz()))
    for days in (7, 14, 21, 28, 30):
        candidates.append(confirmed_at + timedelta(days=days))
    return next(
        (candidate for candidate in sorted(set(candidates)) if now < candidate <= horizon),
        None,
    )


def discrepancy_report(
    rows: dict[str, dict], transfer_reads: dict[int, Any], observed_at: Any = None,
) -> list[dict]:
    """Classify legacy done rows from supplied read-only transfer snapshots.

    The caller must supply a complete, documented statement window.
    ``transfer_reads`` holds raw transfer response bodies and ``observed_at``
    the time they were requested; without a usable time no row is classified
    as sent or returned. This function does not read or write the journal or
    contact Wise.
    """
    try:
        seen_at = _stamp(observed_at).isoformat()
    except TransferReadError:
        seen_at = None
    report = []
    for obligation, entry in rows.items():
        if not isinstance(entry, dict) or entry.get("state") != "done":
            continue
        transfer_id = entry.get("transfer_id")
        category = "unmatched"
        status = None
        relation = None
        if isinstance(transfer_id, int) and transfer_id in transfer_reads:
            try:
                status = current_status(transfer_reads[transfer_id], transfer_id)
            except TransferReadError:
                pass
            else:
                if seen_at is not None:
                    relation = compare_observation(
                        status, seen_at, entry.get("last_status"),
                        entry.get("last_occurred_at"),
                    )
                if seen_at is None:
                    category = "unresolved"
                elif (entry.get("timestamp_conflict_status") and relation != "later"
                        or relation == "conflict"):
                    category = "unresolved"
                elif relation == "earlier":
                    category = "unresolved"
                elif status == "outgoing_payment_sent":
                    category = "sent, amount unverified"
                elif status in RETURN_STATUSES:
                    category = "returned"
                else:
                    category = "still pending"
        reported = {"obligation": obligation, "transfer_id": transfer_id,
                    "category": category, "wise_status": status}
        if entry.get("timestamp_conflict_status"):
            from wise_hold_message import hold_text

            if relation == "later":
                # The supplied snapshot is already the later observation the conflict waits for:
                # say so, and that the journal stays held until reconciliation records it.
                reported["guidance"] = (
                    "This snapshot is later than the two conflicting reads recorded in the journal "
                    f"and reports {status}. The journal remains held until reconciliation records "
                    "it; nothing has been changed by this report. Check Wise Activity; do not pay again."
                )
            else:
                reported["guidance"] = hold_text(entry)
        report.append(reported)
    return report


def _report_command() -> int:
    parser = argparse.ArgumentParser(description="Read-only Wise discrepancy report")
    parser.add_argument("command", choices=["report"])
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--transfer-snapshots", type=Path, required=True)
    args = parser.parse_args()
    # Deliberately avoid payment_journal.load: it may create the first-use marker.
    journal = json.loads(args.journal.read_text())
    import payment_journal
    problems = payment_journal.validate_journal_data(journal)
    if problems:
        parser.error("journal is malformed: " + ", ".join(problems))
    source = json.loads(args.transfer_snapshots.read_text())
    if not isinstance(source, dict) or not isinstance(source.get("transfers"), dict):
        parser.error("transfer snapshots are malformed")
    reads = {int(key): value for key, value in source["transfers"].items()}
    report = discrepancy_report(journal["obligations"], reads, source.get("observed_at"))
    print(json.dumps({"coverage": source.get("coverage"), "rows": report}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_report_command())
