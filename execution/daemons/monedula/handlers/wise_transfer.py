"""
handlers/wise_transfer.py — Generic Wise transfer handler for Monedula.

Executes a Wise IBAN transfer for any PaymentProfile with payment_type="wise".
Contact (name + IBAN) is loaded from contacts.parquet using the profile's
contact_id prefix and category/platform fallback — all driven by env vars,
no business-specific values hardcoded here.

Wise API flow:
  1. GET /v1/profiles → pick personal profile_id
  2. POST /v3/profiles/{profile_id}/quotes → get quote_uuid
  3. POST /v1/accounts → get or create recipient account (IBAN)
  4. POST /v1/transfers → create transfer with quote_uuid + target_account_id
  5. POST /v3/profiles/{profile_id}/transfers/{transfer_id}/payments → fund

Transfer creation and funding require a durable Wise intent. An absent or
unreadable journal holds the payment without making a Wise call.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import unicodedata
from datetime import date, timedelta
from pathlib import Path
from typing import Any

try:
    from ..handler_base import (
        PaymentHandler,
        STATUS_FUNDING_PENDING,
        STATUS_SUBMISSION_UNKNOWN,
        event_matches_profile,
        matching_events,
    )
except ImportError:
    from handler_base import (  # type: ignore[no-redef]
        PaymentHandler,
        STATUS_FUNDING_PENDING,
        STATUS_SUBMISSION_UNKNOWN,
        event_matches_profile,
        matching_events,
    )
from . import task_writes
from .payment_profile import PaymentProfile

log = logging.getLogger(__name__)

WISE_BASE_URL = "https://api.transferwise.com"

# A recipient list this long may be one truncated page, so "no match" in it is
# not proof that the recipient does not exist. Whether /v1/accounts is capped,
# and how it would be paged, is not established; Wise documents 20 as the page
# maximum for recipient lists.
_RECIPIENT_PAGE_LIMIT = 20

# Recipient types that are not IBAN accounts, as Wise returns them. Only an
# entry of one of these exact types may lack an IBAN and be skipped; any other
# type the lookup cannot read, so it never treats that entry as "no match".
_NON_IBAN_RECIPIENT_TYPES = frozenset({"balance", "sort_code", "aba"})


class WiseRecipientError(RuntimeError):
    """The payee cannot be paid safely. Fail closed: raised to the operator,
    never worked around by creating a recipient."""


def _describe_wise_error(exc: BaseException) -> str:
    """Operator-facing cause for a failed Wise read. A 401/403 names the token,
    the usual cause, instead of reading as a generic lookup failure."""
    code = getattr(exc, "code", None)
    if code == 401:
        return (
            "Wise rejected the API token (HTTP 401): WISE_API_TOKEN is most "
            "likely invalid or expired"
        )
    if code == 403:
        return "Wise refused the request (HTTP 403): the token lacks permission"
    if code is not None:
        return f"Wise API error (HTTP {code})"
    return f"{type(exc).__name__}: {exc}"


def _fetch_recipient_status(token: str, recipient_id: int) -> dict | None:
    """Look up one Wise recipient account: ``{"id": int, "active": bool}``.

    Returns None when Wise says the account does not exist (404). Any other
    failure raises. Injectable: tests replace this function, and a handler may
    carry its own ``recipient_status_lookup``.
    """
    import urllib.error

    try:
        data = _wise_get(token, f"/v2/accounts/{int(recipient_id)}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise WiseRecipientError(
            f"Wise recipient lookup failed — {_describe_wise_error(exc)}"
        ) from exc
    except Exception as exc:
        raise WiseRecipientError(
            f"Wise recipient lookup failed — {_describe_wise_error(exc)}"
        ) from exc
    if not isinstance(data, dict) or "active" not in data:
        raise WiseRecipientError("Wise recipient lookup returned an unexpected shape")
    return {"id": data.get("id", recipient_id), "active": bool(data["active"])}


def verify_recipient_active(
    token: str, recipient_id: int, lookup=None
) -> None:
    """Raise :class:`WiseRecipientError` unless the pinned recipient exists and
    is active."""
    status = (lookup or _fetch_recipient_status)(token, recipient_id)
    if status is None:
        raise WiseRecipientError(
            "the pinned Wise recipient is unknown to Wise — not paying, and "
            "not creating a new recipient"
        )
    if not status.get("active"):
        raise WiseRecipientError(
            "the pinned Wise recipient is inactive — not paying, and not "
            "creating a new recipient"
        )


class WiseTransferHandler(PaymentHandler):
    """Generic Wise transfer handler parameterised by a PaymentProfile."""

    def __init__(self, profile: PaymentProfile) -> None:
        self.profile = profile

    @property
    def name(self) -> str:
        return self.profile.name

    def matches(self, events: list[dict]) -> list[dict]:
        """Return matches for this profile.

        Two trigger kinds, deliberately kept separate:

        * Recurring (calendar_keywords): a calendar event whose title matches.
          These are ATTENDANCE-GATED — the event is not proof the session
          happened, so approval must name the handler (see _parse_reply).
        * One-off (due_date): an invoice due today or overdue. There is no
          session to attend, so there is no calendar event to match against.

        A one-off never matches on a calendar event, and a recurring profile
        never matches on a date — the two paths do not interact.
        """
        # Calendar keywords win: a profile with them is recurring and therefore
        # attendance-gated, even if it also carries a due_date. Only a profile
        # with NO keywords is a one-off that may fire on a date alone — this is
        # what stops a stray due_date from bypassing the attendance gate.
        if not self.profile.calendar_keywords and self.profile.due_date:
            return _due_date_matches(self.profile, self.name)

        matched = []
        for event in matching_events(self.profile, events):
            summary = event.get("summary", "") or ""
            log.info(f"[{self.name}] Matched event: {summary!r}")
            matched.append({"event": event, "summary": summary})
        return matched

    def preview(self, match: dict) -> str:
        summary = match.get("summary", self.profile.label)
        if match.get("trigger") == "due_date":
            summary = f"due {match.get('due_date', '?')} (one-off invoice)"
        if self.profile.wise_recipient_id:
            contact = {
                "name": self.profile.wise_recipient_name or "[recipient]",
                "iban": "recipient on file",
            }
        else:
            contact = _load_contact(self.profile)
        name = contact.get("name", "[recipient]") if contact else "[recipient]"
        iban = contact.get("iban", "…") if contact else "…"
        task_id = _find_task_id(self.profile)
        iban_preview = (iban[:10] + "…") if len(iban) > 10 else iban
        return (
            f"💳 {self.profile.label}\n"
            f"  €{self.profile.amount_eur} Wise → {name} (IBAN: {iban_preview})\n"
            f"  Task: {task_id or '(unknown)'}\n"
            f"  Event: {summary}"
        )

    def payee_identity(self) -> str | None:
        """The payee ``execute`` would pay, resolved the same way, for binding
        consent to it. Hashed by the caller; never logged. None when the payee
        cannot be resolved (``execute`` would then return manual_required)."""
        if self.profile.wise_recipient_id:
            return (
                f"wise|recipient|{int(self.profile.wise_recipient_id)}|"
                f"{self.profile.wise_recipient_name}"
            )
        contact = _load_contact(self.profile)
        if not contact or not contact.get("iban"):
            return None
        return f"wise|{contact.get('name', '')}|{contact.get('iban', '')}"

    # Injectable recipient-status lookup (tests). None → module default.
    recipient_status_lookup = None

    def preflight(self, match: dict) -> None:
        """Checks that must pass BEFORE the payment intent is journaled.

        Raises :class:`WiseRecipientError` when the payee cannot be paid
        safely: token missing, payee unresolved, the pinned recipient
        unknown/inactive, or an IBAN lookup that failed, is ambiguous, or found
        no match in a list that may be incomplete. No money has moved and
        nothing was recorded, so it is retried once fixed.
        """
        token = os.environ.get("WISE_API_TOKEN", "").strip()
        if not token:
            raise WiseRecipientError("WISE_API_TOKEN not set")
        rid = self.profile.wise_recipient_id
        if rid:
            verify_recipient_active(token, rid, self.recipient_status_lookup)
            return
        contact = _load_contact(self.profile)
        if not contact or not contact.get("iban"):
            raise WiseRecipientError(
                "payee unresolved: profile has neither wise_recipient_id nor a "
                "complete wise_iban + wise_recipient_name"
            )
        # Lookup errors, ambiguity and a possibly incomplete list raise; a
        # trusted no-match is allowed (the recipient is created only on this
        # no-recipient-id path).
        _find_existing_recipient(token, _get_wise_profile_id(token), contact["iban"])

    def execute(self, match: dict) -> dict[str, Any]:
        """Execute Wise transfer. Returns result dict with status and details."""
        log.info(f"[{self.name}] Executing Wise payment...")

        journal_context = match.get("_wise_journal")
        if not _valid_journal_context(journal_context):
            return {
                "status": "not_submitted", "handler": self.name,
                "error": "Wise journal context missing; no Wise call made. Payment held; do not pay again.",
            }

        def not_submitted(error: str) -> dict[str, Any]:
            import payment_journal
            payment_journal.record_wise_not_submitted(*journal_context)
            return {"status": "not_submitted", "handler": self.name, "error": error}

        rid = self.profile.wise_recipient_id
        if rid:
            contact = {"name": self.profile.wise_recipient_name, "iban": ""}
        else:
            contact = _load_contact(self.profile)
        if not contact:
            return not_submitted("Could not load contact")

        iban = contact.get("iban", "")
        recipient_name = contact.get("name", "")

        if not iban and not rid:
            return not_submitted("No IBAN found in contact")

        token = os.environ.get("WISE_API_TOKEN", "").strip()
        if not token:
            log.error(f"[{self.name}] WISE_API_TOKEN not set")
            return not_submitted("WISE_API_TOKEN not set")

        try:
            result = _execute_wise_transfer(
                token,
                iban,
                recipient_name,
                self.profile.amount_eur,
                self.profile.wise_reference,
                label=self.name,
                legal_type=self.profile.wise_legal_type,
                recipient_id=rid,
                recipient_status_lookup=self.recipient_status_lookup,
                journal_context=journal_context,
            )
        except WiseNotSubmittedError as exc:
            return not_submitted(str(exc))
        except WiseRecipientError as exc:
            return not_submitted(str(exc))
        except Exception as exc:
            log.error(f"[{self.name}] Wise transfer exception: {exc}")
            # Once intent is durable, an exception may follow a successful
            # create or funding POST. Never suggest a second manual payment.
            import payment_journal
            try:
                entry = payment_journal.load(journal_context[0])["obligations"].get(
                    journal_context[1], {}
                )
                transfer_id = entry.get("transfer_id")
            except payment_journal.JournalError:
                transfer_id = None
            return {
                "status": (STATUS_FUNDING_PENDING if transfer_id
                           else STATUS_SUBMISSION_UNKNOWN),
                "handler": self.name,
                "transfer_id": transfer_id,
                "error": "Wise outcome unknown; do not pay again",
            }

        result["handler"] = self.name

        if result.get("status") == "sent":
            _update_task(self.profile, result)

        return result

    def format_confirmation(self, result: dict) -> str:
        status = result.get("status")
        amount = self.profile.amount_eur
        reference = self.profile.wise_reference
        if status == "sent":
            transfer_id = result.get("transfer_id", "unknown")
            name = result.get("recipient_name", "recipient")
            return (
                f"✅ {self.profile.label} payment sent via Wise!\n"
                f"  Transfer ID: {transfer_id}\n"
                f"  Recipient: {name}\n"
                f"  Amount: €{amount}\n"
                f"  Reference: {reference}"
            )
        elif status == STATUS_FUNDING_PENDING:
            return (
                f"⏳ {self.profile.label} submitted; not confirmed; do not pay again.\n"
                f"  Transfer ID: {result.get('transfer_id', 'not yet known')}"
            )
        elif status == STATUS_SUBMISSION_UNKNOWN:
            return (
                f"⚠️ {self.profile.label}: Wise submission outcome unknown; do not pay again. "
                "Check Wise Activity for this payment by date, amount and reference. "
                "Monedula cannot check it automatically without a transfer ID."
            )
        elif status in ("not_submitted", "funds_refunded", "cancelled"):
            import payment_journal
            if result.get("error", "").startswith("Wise journal context missing"):
                return (f"⚠️ {self.profile.label}: Wise journal context missing; "
                        "no Wise call made. Payment held; do not pay again.")
            detail = {
                "not_submitted": "not submitted; no payment was made",
                "funds_refunded": "funds were returned",
                "cancelled": "the transfer was cancelled",
            }[status]
            return f"⚠️ {self.profile.label}: {detail}. {payment_journal.REPLACEMENT_HOLD_MESSAGE}"
        elif status == "funding_rejected":
            return f"⚠️ {self.profile.label}: Wise rejected funding. The transfer exists; do not pay again."
        elif status == "manual_required":
            iban = result.get("iban", "see contacts")
            name = result.get("recipient_name", "recipient")
            error = result.get("error", "")
            return (
                f"⚠️ {self.profile.label} payment requires manual action.\n"
                f"  Error: {error}\n\n"
                f"  Manual payment details:\n"
                f"  Recipient: {name}\n"
                f"  IBAN: {iban}\n"
                f"  Amount: €{amount}\n"
                f"  Reference: {reference}"
            )
        else:
            error = result.get("error", "unknown error")
            return f"❌ {self.profile.label} payment failed: {error}"


# ---------------------------------------------------------------------------
# One-off due-date trigger
# ---------------------------------------------------------------------------


def _due_date_matches(profile: PaymentProfile, name: str) -> list[dict]:
    """Match a one-off profile whose due_date is today or already past.

    Returns at most one match. A malformed due_date does NOT fire the payment —
    it logs and returns nothing, so a typo can never cause an unintended
    transfer.
    """
    raw = (profile.due_date or "").strip()
    try:
        due = date.fromisoformat(raw)
    except ValueError:
        log.warning(
            f"[{name}] invalid due_date {raw!r} (expected ISO YYYY-MM-DD) — not matching"
        )
        return []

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


# ---------------------------------------------------------------------------
# Contact loading (from contacts.parquet, generic)
# ---------------------------------------------------------------------------


def _load_contact(profile: PaymentProfile) -> dict | None:
    """
    Resolve the payee for this profile.

    Order of precedence:
      1. The profile's own wise_iban / wise_recipient_name. A one-off invoice
         payee (a law firm, a supplier) is not a standing contact, so the
         profile carries the details directly rather than requiring a
         contacts.parquet row.
      2. contacts.parquet, by contact_id prefix then category+platform.

    Returns a dict with at least 'name' and 'iban', or None on failure.
    """
    iban_on_profile = (getattr(profile, "wise_iban", "") or "").strip()
    name_on_profile = (getattr(profile, "wise_recipient_name", "") or "").strip()
    if iban_on_profile and name_on_profile:
        log.info(f"[{profile.name}] payee resolved from profile (no contacts lookup)")
        return {"name": name_on_profile, "iban": iban_on_profile}
    if iban_on_profile or name_on_profile:
        # A half-filled payee must not fall through to a contacts lookup that
        # could resolve a DIFFERENT payee than the profile intended.
        log.error(
            f"[{profile.name}] profile carries only one of wise_iban/"
            f"wise_recipient_name — both are required. Refusing to guess a "
            f"payee: payment held until the profile is completed"
        )
        return None

    data_dir = os.environ.get("DATA_DIR", "").strip()
    if not data_dir:
        log.error(
            f"[{profile.name}] DATA_DIR not set, so the contacts file cannot be "
            f"read and the profile names no payee of its own (no "
            f"wise_recipient_id, no wise_iban + wise_recipient_name) — payee "
            f"unresolved, payment held"
        )
        return None

    contacts_path = Path(data_dir) / "contacts" / "contacts.parquet"
    if not contacts_path.exists():
        log.warning(f"[{profile.name}] contacts.parquet not found at {contacts_path}")
        return None

    try:
        import pyarrow.parquet as pq

        table = pq.read_table(str(contacts_path))
        df = table.to_pydict()
        n = len(next(iter(df.values())))
        rows = [{k: df[k][i] for k in df} for i in range(n)]
        return _find_contact_in_rows(rows, profile)
    except ImportError:
        return _load_contact_pandas(contacts_path, profile)
    except Exception as exc:
        log.error(f"[{profile.name}] Error loading contacts: {exc}")
        return None


def _load_contact_pandas(contacts_path: Path, profile: PaymentProfile) -> dict | None:
    """Fallback contact loader using pandas."""
    try:
        import pandas as pd

        df = pd.read_parquet(str(contacts_path))
        rows = df.to_dict(orient="records")
        return _find_contact_in_rows(rows, profile)
    except Exception as exc:
        log.error(f"[{profile.name}] Pandas contact load error: {exc}")
        return None


def _find_contact_in_rows(rows: list[dict], profile: PaymentProfile) -> dict | None:
    """Find a matching contact row using profile's contact_id prefix or category/platform."""
    # Primary: match by contact_id prefix
    if profile.contact_id:
        for row in rows:
            cid = str(row.get("contact_id") or row.get("id") or "")
            if cid.startswith(profile.contact_id):
                return _normalize_contact(row)

    # Fallback: category + platform
    if profile.contact_category or profile.contact_platform:
        for row in rows:
            cat = str(row.get("category") or "").lower()
            plat = str(row.get("platform") or "").lower()
            cat_match = (not profile.contact_category) or (
                cat == profile.contact_category.lower()
            )
            plat_match = (not profile.contact_platform) or (
                plat == profile.contact_platform.lower()
            )
            if cat_match and plat_match:
                return _normalize_contact(row)

    log.warning(f"[{profile.name}] Contact not found in contacts.parquet")
    return None


def _normalize_contact(row: dict) -> dict:
    """Extract name and IBAN from a contact row (handles varied column names)."""
    name = row.get("name") or row.get("full_name") or row.get("display_name") or ""
    iban = (
        row.get("iban") or row.get("bank_account") or row.get("payment_details") or ""
    )
    phone = row.get("phone") or row.get("phone_number") or ""
    return {"name": str(name), "iban": str(iban), "phone": str(phone), **row}


# ---------------------------------------------------------------------------
# Wise API (generic — no profile-specific logic)
# ---------------------------------------------------------------------------


def _wise_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def _wise_get(token: str, path: str) -> Any:
    import urllib.request

    url = f"{WISE_BASE_URL}{path}"
    req = urllib.request.Request(url, headers=_wise_headers(token))
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def _wise_post(token: str, path: str, body: dict) -> dict:
    import urllib.error
    import urllib.request

    url = f"{WISE_BASE_URL}{path}"
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url, data=data, headers=_wise_headers(token), method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body_bytes = exc.read()
        raise RuntimeError(
            f"Wise API {path} HTTP {exc.code}: {body_bytes.decode()[:400]}"
        ) from exc


def _get_wise_profile_id(token: str) -> int:
    profiles = _wise_get(token, "/v1/profiles")
    for profile in profiles:
        if profile.get("type") == "personal":
            return profile["id"]
    if profiles:
        return profiles[0]["id"]
    raise RuntimeError("No Wise profiles found")


def _normalize_iban(iban: str) -> str:
    """IBANs compare without spacing or case — 'ES62 2100' == 'es622100'."""
    return "".join((iban or "").split()).upper()


def _find_existing_recipient(token: str, profile_id: int, iban: str) -> int | None:
    """Return the ACTIVE recipient account id for this IBAN, or None.

    Matching is by IBAN, not by name. The IBAN is the account's identity; the
    account-holder name is a label that varies in spacing, accents and
    abbreviation between what a payee tells you and what their bank stores.

    None means a lookup that SUCCEEDED, returned a list shorter than
    ``_RECIPIENT_PAGE_LIMIT`` and found no active match: the only case in which
    the caller may create a recipient. A failed lookup (HTTP error, or any body
    that is not a plain list) raises :class:`WiseRecipientError` — it used to
    read as "not found" and fall through to creating a recipient, which is how
    a 401 turned into new recipients. So does a list of
    ``_RECIPIENT_PAGE_LIMIT`` or more entries with no active match, because it
    may be incomplete. So does any entry that cannot be read: one that is not
    an object, ``details`` or ``iban`` of the wrong type, or an IBAN match
    without a positive integer ``id``, an entry whose ``type`` is ``iban`` or
    absent but which carries no IBAN, and an entry whose ``type`` it cannot
    read: not a string, empty, not a known type, or a spelling that only
    equals ``iban`` once normalized. Only entries of a known non-IBAN type
    (``_NON_IBAN_RECIPIENT_TYPES``, e.g. balance accounts) may lack an IBAN and
    are then skipped. Inactive accounts are ignored; more than one active match
    is ambiguous and raises.
    """
    try:
        accounts = _wise_get(token, f"/v1/accounts?profile={profile_id}&currency=EUR")
    except Exception as exc:  # network, auth, schema drift
        raise WiseRecipientError(
            f"Wise recipient lookup failed — {_describe_wise_error(exc)}. "
            "Not creating a recipient."
        ) from exc

    # Only a plain list is understood. A wrapper object could carry paging
    # state this code does not follow, so it is never read as empty.
    if not isinstance(accounts, list):
        raise WiseRecipientError(
            f"Wise /v1/accounts returned an unexpected shape ({type(accounts).__name__}). "
            "Not creating a recipient."
        )

    want = _normalize_iban(iban)
    active: list[int] = []
    for index, acct in enumerate(accounts):
        # An entry that cannot be read might be the match, so it never reads
        # as "no match": skipping it would permit creating a recipient.
        if not isinstance(acct, dict):
            raise WiseRecipientError(
                f"Wise recipient list entry {index} is not an object "
                f"({type(acct).__name__}). Not creating a recipient."
            )
        # Only an entry of a known non-IBAN type is outside the IBAN-recipient
        # set; an IBAN entry or an untyped one that lacks its IBAN cannot be
        # ruled out as the match, and a type that cannot be read rules out
        # nothing.
        acct_type = acct.get("type")
        if acct_type is not None and not isinstance(acct_type, str):
            raise WiseRecipientError(
                f"Wise recipient list entry {index} has a type of type "
                f"{type(acct_type).__name__}. Not creating a recipient."
            )
        if (
            acct_type is not None
            and acct_type != "iban"
            and acct_type not in _NON_IBAN_RECIPIENT_TYPES
        ):
            folded = _normalize_iban(unicodedata.normalize("NFKC", acct_type))
            kind = "an unreadable spelling of iban" if folded == "IBAN" else "unrecognized"
            raise WiseRecipientError(
                f"Wise recipient list entry {index} has a type that is {kind}. "
                "Not creating a recipient."
            )
        maybe_iban_entry = acct_type is None or acct_type == "iban"
        details = acct.get("details")
        if details is None:
            if maybe_iban_entry:
                raise WiseRecipientError(
                    f"Wise recipient list entry {index} is an IBAN or untyped "
                    "entry with no details. Not creating a recipient."
                )
            continue  # a typed non-IBAN entry (e.g. a balance)
        if not isinstance(details, dict):
            raise WiseRecipientError(
                f"Wise recipient list entry {index} has details of type "
                f"{type(details).__name__}. Not creating a recipient."
            )
        entry_iban = details.get("iban")
        if entry_iban is None:
            if maybe_iban_entry:
                raise WiseRecipientError(
                    f"Wise recipient list entry {index} is an IBAN or untyped "
                    "entry with no IBAN. Not creating a recipient."
                )
            continue  # a typed non-IBAN entry
        if not isinstance(entry_iban, str):
            raise WiseRecipientError(
                f"Wise recipient list entry {index} has an IBAN of type "
                f"{type(entry_iban).__name__}. Not creating a recipient."
            )
        if _normalize_iban(entry_iban) != want:
            continue
        account_id = acct.get("id")
        if (
            isinstance(account_id, bool)
            or not isinstance(account_id, int)
            or account_id <= 0
        ):
            raise WiseRecipientError(
                f"Wise recipient list entry {index} matches this IBAN but has no "
                "valid id. Not creating or reusing a recipient."
            )
        if acct.get("active") is False:
            continue  # an inactive account is never a payable recipient
        active.append(account_id)
    if len(active) > 1:
        raise WiseRecipientError(
            f"{len(active)} active Wise recipients match this IBAN — ambiguous, "
            "not paying. Pin wise_recipient_id on the profile."
        )
    if active:
        log.info(f"Reusing existing Wise recipient {active[0]} for this IBAN")
        return active[0]
    if len(accounts) >= _RECIPIENT_PAGE_LIMIT:
        raise WiseRecipientError(
            "No active match for this IBAN, but the Wise recipient list has "
            f"{_RECIPIENT_PAGE_LIMIT} or more entries and may be incomplete. "
            "Not creating a recipient. Make sure the recipient exists in Wise, "
            "then set wise_recipient_id on the payment profile (pinned "
            "recipients skip the lookup)."
        )
    return None


def _get_or_create_recipient(
    token: str,
    profile_id: int,
    iban: str,
    name: str,
    legal_type: str = "PRIVATE",
    recipient_id: int | None = None,
    recipient_status_lookup=None,
) -> int:
    """Return the Wise recipient to pay.

    * ``recipient_id`` set: use EXACTLY that account. It must exist and be
      active, else :class:`WiseRecipientError`. Never creates.
    * otherwise: look up by IBAN (active accounts only). A failed, ambiguous or
      possibly incomplete lookup raises. Only a trusted no-match creates one
      (see :func:`_find_existing_recipient`).

    legal_type must be PRIVATE (individual) or BUSINESS (company). Sending
    PRIVATE for a company-held account risks the transfer being returned on a
    name/legal-type mismatch — after the funds have already left the balance.
    """
    if recipient_id:
        verify_recipient_active(token, int(recipient_id), recipient_status_lookup)
        return int(recipient_id)

    existing = _find_existing_recipient(token, profile_id, iban)
    if existing is not None:
        return existing

    legal_type = (legal_type or "PRIVATE").strip().upper()
    if legal_type not in ("PRIVATE", "BUSINESS"):
        raise ValueError(
            f"Invalid Wise legalType {legal_type!r} — expected PRIVATE or BUSINESS"
        )
    body = {
        "profile": profile_id,
        "accountHolderName": name,
        "currency": "EUR",
        "type": "iban",
        "details": {"legalType": legal_type, "iban": iban.replace(" ", "")},
    }
    result = _wise_post(token, "/v1/accounts", body)
    account_id = result.get("id")
    if not account_id:
        raise RuntimeError(f"Wise /v1/accounts returned no id: {result}")
    return account_id


def _create_quote(token: str, profile_id: int, amount_eur: int) -> str:
    body = {
        "sourceCurrency": "EUR",
        "targetCurrency": "EUR",
        "sourceAmount": amount_eur,
        "profile": profile_id,
        "payOut": "BANK_TRANSFER",
    }
    result = _wise_post(token, f"/v3/profiles/{profile_id}/quotes", body)
    quote_uuid = result.get("id") or result.get("uuid")
    if not quote_uuid:
        raise RuntimeError(f"Wise quote returned no id: {result}")
    return str(quote_uuid)


def _valid_journal_context(context: Any) -> bool:
    return (isinstance(context, tuple) and len(context) == 2
            and isinstance(context[0], Path)
            and isinstance(context[1], str) and bool(context[1]))


def _require_wise_intent(
    journal_context: tuple[Path, str] | None, *, transfer_id: int | None = None
) -> dict:
    import payment_journal

    if not _valid_journal_context(journal_context):
        raise payment_journal.JournalError("Wise journal context missing; payment held")
    path, obligation = journal_context
    data = payment_journal.load(path)
    entry = data["obligations"].get(obligation)
    if isinstance(entry, dict):
        held = payment_journal.wise_replay_hold(
            data, entry.get("profile_entity_id", ""), exclude_obligation=obligation
        )
        if held is not None:
            raise payment_journal.JournalError(
                f"Wise attempt {held[0]} holds this profile; check Wise Activity; do not pay again"
            )
    if (not isinstance(entry, dict)
            or payment_journal.classify_journal_row(entry, data)[0] != "wise_modern_unresolved"
            or entry.get("rail") != "wise"
            or entry.get("state") != payment_journal.STATE_INTENT
            or not isinstance(entry.get("profile_entity_id"), str)
            or not entry["profile_entity_id"].strip()
            or not entry.get("customer_transaction_id")
            or data["consumed_tokens"].get(entry.get("token")) != obligation):
        raise payment_journal.JournalError("Wise intent unavailable before submission")
    if transfer_id is None and entry.get("transfer_id") is not None:
        raise payment_journal.JournalError("Wise transfer already created")
    if transfer_id is None and entry.get("create_entered") is not None:
        raise payment_journal.JournalError("Wise transfer creation outcome unknown; do not pay again")
    if transfer_id is not None and entry.get("transfer_id") != transfer_id:
        raise payment_journal.JournalError("Wise transfer id not durable before funding")
    return entry


def _create_transfer(
    token: str, target_account_id: int, quote_uuid: str, reference: str,
    journal_context: tuple[Path, str], customer_transaction_id: str,
) -> int:
    entry = _require_wise_intent(journal_context)
    if customer_transaction_id != entry["customer_transaction_id"]:
        raise RuntimeError("Wise customer transaction ID does not match journal intent")

    import payment_journal
    payment_journal.mark_wise_create_entered(*journal_context)

    body = {
        "targetAccount": target_account_id,
        "quoteUuid": quote_uuid,
        "customerTransactionId": customer_transaction_id,
        "details": {
            "reference": reference,
            "transferPurpose": "personal.family.support",
            "sourceOfFunds": "personal.savings",
        },
    }
    result = _wise_post(token, "/v1/transfers", body)
    transfer_id = result.get("id")
    if not transfer_id:
        raise RuntimeError(f"Wise /v1/transfers returned no id: {result}")
    return int(transfer_id)


def _fund_transfer(
    token: str, profile_id: int, transfer_id: int,
    journal_context: tuple[Path, str],
) -> dict:
    _require_wise_intent(journal_context, transfer_id=transfer_id)
    body = {"type": "BALANCE"}
    return _wise_post(
        token, f"/v3/profiles/{profile_id}/transfers/{transfer_id}/payments", body
    )


class WiseNotSubmittedError(RuntimeError):
    """Transfer creation was never entered."""


def _execute_wise_transfer(
    token: str,
    iban: str,
    recipient_name: str,
    amount_eur: int,
    reference: str,
    label: str = "payment",
    legal_type: str = "PRIVATE",
    recipient_id: int | None = None,
    recipient_status_lookup=None,
    journal_context: tuple[Path, str] | None = None,
) -> dict:
    """Full Wise transfer flow. Returns result dict with status and details."""
    _require_wise_intent(journal_context)
    log.info(
        f"[{label}] Starting Wise transfer: €{amount_eur} to "
        + ("pinned recipient" if recipient_id else f"IBAN {iban[:10]}…")
    )

    try:
        if recipient_id:
            # Verify the pinned recipient before anything else is called.
            verify_recipient_active(token, int(recipient_id), recipient_status_lookup)

        profile_id = _get_wise_profile_id(token)
        log.info(f"[{label}] Wise profile_id: {profile_id}")

        account_id = _get_or_create_recipient(
            token,
            profile_id,
            iban,
            recipient_name,
            legal_type,
            recipient_id=recipient_id,
            recipient_status_lookup=recipient_status_lookup,
        )
        log.info(f"[{label}] Wise recipient account_id: {account_id}")

        quote_uuid = _create_quote(token, profile_id, amount_eur)
        log.info(f"[{label}] Wise quote_uuid: {quote_uuid}")

    except Exception as exc:
        raise WiseNotSubmittedError(str(exc)) from exc

    import payment_journal

    journal_path, obligation = journal_context
    entry = _require_wise_intent(journal_context)
    transfer_id = _create_transfer(
        token, account_id, quote_uuid, reference,
        journal_context, entry["customer_transaction_id"]
    )
    payment_journal.record_transfer_created(journal_path, obligation, transfer_id)
    log.info(f"[{label}] Wise transfer_id: {transfer_id}")

    funding_result = _fund_transfer(token, profile_id, transfer_id, journal_context)
    log.info(f"[{label}] Wise funding result: {funding_result}")

    status = funding_result.get("status", "")
    if status in ("CREATED", "COMPLETED", "PROCESSING", "PENDING"):
        payment_journal.record_funding_pending(
            journal_context[0], journal_context[1], transfer_id, status
        )
        return {
            "status": STATUS_FUNDING_PENDING,
            "transfer_id": transfer_id,
            "quote_uuid": quote_uuid,
            "account_id": account_id,
            "amount_eur": amount_eur,
            "iban": iban,
            "recipient_name": recipient_name,
            "reference": reference,
            "wise_status": status,
        }
    elif status == "REJECTED":
        return {"status": "funding_rejected", "transfer_id": transfer_id,
                "error": "Wise rejected funding"}
    else:
        raise RuntimeError(
            f"Wise funding status unexpected: {status} — full result: {funding_result}"
        )


# ---------------------------------------------------------------------------
# Neotoma task update (generic, driven by profile)
# ---------------------------------------------------------------------------


def _find_task_id(profile: PaymentProfile) -> str:
    """Return the Neotoma task ID: use profile value if set, else search by keywords."""
    if profile.neotoma_task_id:
        return profile.neotoma_task_id

    import shutil

    neotoma = shutil.which("neotoma")
    if not neotoma:
        return ""

    query = (
        " ".join(profile.task_keywords[:3]) if profile.task_keywords else profile.label
    )
    try:
        result = subprocess.run(
            [
                neotoma,
                "--json",
                "--api-only",
                "entities",
                "search",
                "--query",
                query,
                "--entity-type",
                "task",
                "--limit",
                "5",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env=os.environ,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            entities = data.get("entities") or data.get("results") or []
            for e in entities:
                snap = e.get("snapshot") or {}
                title = (snap.get("title") or snap.get("name") or "").lower()
                if any(kw in title for kw in profile.task_keywords):
                    return e.get("entity_id") or e.get("id") or ""
    except Exception as exc:
        log.debug(f"[{profile.name}] Task ID lookup failed: {exc}")
    return ""


def _update_task(profile: PaymentProfile, result: dict) -> bool:
    """Never let bookkeeping crash the tick after money has moved."""
    if result.get("status") != "sent":
        return False
    try:
        return _update_task_impl(profile, result)
    except Exception as exc:  # noqa: BLE001
        log.error(
            f"[{profile.name}] payment itself settled, but the Neotoma task update "
            f"raised: {exc} - task notes/due_date need updating by hand."
        )
        return False


def _update_task_impl(profile: PaymentProfile, result: dict) -> bool:
    """Update the Neotoma payment task: add note and roll due_date.

    Writes go through REST ``/correct`` with read-back (handlers/task_writes.py);
    the neotoma CLI has no ``entities update`` command. Yoga/therapy tasks are
    never marked completed here: only notes and due_date change.
    """
    task_id = _find_task_id(profile)
    if not task_id:
        log.error(f"[{profile.name}] payment settled, but no task ID found - task NOT updated")
        return False

    connection = task_writes.make_client()
    if connection is None:
        return False
    client, base = connection

    with client:
        today = date.fromisoformat(result.get("paid_at_date", date.today().isoformat()))
        transfer_id = result.get("transfer_id", "unknown")
        amount = profile.amount_eur
        reference = profile.wise_reference
        note = (
            f"Payment sent {today.isoformat()}: "
            f"\u20ac{amount} Wise transfer_id={transfer_id} ref={reference}"
        )
        note_written = task_writes.append_note(client, base, task_id, note)
        if note_written:
            log.info(f"[{profile.name}] Neotoma task {task_id} notes updated (read back).")
        else:
            log.error(
                f"[{profile.name}] payment settled, but Neotoma task {task_id} notes NOT "
                f"updated; re-apply by hand: {note!r}"
            )

        # A one-off invoice has no "next" occurrence: close the task and archive
        # the profile so the next daily run cannot pay the same invoice twice.
        if profile.one_off:
            if result.get("status") != "sent":
                log.info(
                    f"[{profile.name}] one-off payment not sent - leaving task and "
                    f"profile active for retry."
                )
                return False
            return _close_one_off(profile, task_id, client=client, base=base) and note_written

        next_due = _find_next_event_due_date(profile)
        if not next_due:
            log.error(
                f"[{profile.name}] payment settled, but no next event date found - due_date NOT updated."
            )
            return False
        due_written = task_writes.write_field(client, base, task_id, "task", "due_date", next_due)
        if due_written:
            log.info(f"[{profile.name}] Neotoma task due_date set to {next_due} (read back).")
        else:
            log.error(
                f"[{profile.name}] payment settled, but Neotoma task {task_id} due_date "
                f"NOT updated; set it to {next_due} by hand"
            )
        return note_written and due_written


def _close_one_off(
    profile: PaymentProfile,
    task_id: str,
    *,
    client: Any = None,
    base: str = "",
) -> bool:
    """Mark a one-off task done and archive its profile after a paid transfer.

    Archiving matters: load_profiles_from_neotoma() skips non-active profiles,
    so this is what stops a paid one-off invoice from matching again tomorrow.
    A failure here is logged loudly rather than raised: the money has already
    moved, and the caller must not treat a bookkeeping failure as a payment
    failure. The risk it leaves is a duplicate preview, not a duplicate payment:
    the operator still has to approve by name at the Telegram gate.
    """
    owned = None
    if client is None:
        owned = task_writes.make_client()
        if owned is None:
            log.error(
                f"[{profile.name}] ONE-OFF CLEANUP FAILED: no Neotoma connection - "
                f"this profile may re-trigger; archive it by hand."
            )
            return False
        client, base = owned
    complete = True
    try:
        for entity_id, entity_type, value, what in (
            (task_id, "task", "done", "task status=done"),
            (profile.entity_id, "payment_profile", "archived", "profile status=archived"),
        ):
            if not entity_id:
                log.error(
                    f"[{profile.name}] ONE-OFF CLEANUP FAILED ({what}): no entity id - "
                    f"this profile may re-trigger; archive it by hand."
                )
                complete = False
                continue
            try:
                ok = task_writes.write_field(
                    client, base, entity_id, entity_type, "status", value
                )
            except Exception as exc:  # noqa: BLE001
                log.error(
                    f"[{profile.name}] ONE-OFF CLEANUP ERROR ({what}): {exc} - "
                    f"this profile may re-trigger; archive it by hand."
                )
                complete = False
                continue
            if ok:
                log.info(f"[{profile.name}] one-off {what} set (read back).")
            else:
                log.error(
                    f"[{profile.name}] ONE-OFF CLEANUP FAILED ({what}) - "
                    f"this profile may re-trigger; archive it by hand."
                )
                complete = False
    finally:
        if owned is not None:
            client.close()
    return complete


def _find_next_event_due_date(profile: PaymentProfile) -> str | None:
    """
    Search Google Calendar for the next event matching profile keywords.
    Returns ISO date string of (next event date + 1 day), or None.
    """
    import shutil

    gws = shutil.which("gws")
    if not gws:
        log.warning(
            f"[{profile.name}] gws CLI not found — cannot look up next event date"
        )
        return None

    today = date.today()
    time_min = today.strftime("%Y-%m-%dT00:00:00+02:00")
    time_max = (today + timedelta(days=92)).strftime("%Y-%m-%dT23:59:59+02:00")

    for query in profile.calendar_keywords:
        params = {
            "calendarId": "primary",
            "singleEvents": True,
            "orderBy": "startTime",
            "q": query,
            "timeMin": time_min,
            "timeMax": time_max,
        }
        try:
            result = subprocess.run(
                [gws, "calendar", "events", "list", "--params", json.dumps(params)],
                capture_output=True,
                text=True,
                timeout=30,
                env=os.environ,
            )
            if result.returncode != 0:
                continue
            data = json.loads(result.stdout)
            for item in data.get("items") or []:
                if event_matches_profile(profile, item):
                    start = item.get("start", {})
                    event_date_str = start.get("date") or start.get("dateTime", "")[:10]
                    if event_date_str:
                        event_date = date.fromisoformat(event_date_str)
                        due = event_date + timedelta(days=1)
                        log.info(
                            f"[{profile.name}] Next event: {event_date_str}, due: {due.isoformat()}"
                        )
                        return due.isoformat()
        except Exception as exc:
            log.warning(
                f"[{profile.name}] Calendar search error (query={query!r}): {exc}"
            )

    log.info(f"[{profile.name}] No upcoming events found in calendar.")
    return None
