"""
Tests for lookup-first Wise recipient resolution.

`_get_or_create_recipient` used to do no lookup at all: it POSTed to
/v1/accounts unconditionally, so every run created a NEW recipient for a payee
that already existed. Two consequences:

  * duplicate recipients accumulate in the Wise account
  * recipient creation is the step Wise runs Verification of Payee against, so
    a needless create is a needless chance to be blocked on a name mismatch for
    an account that is already known-good

Matching is by IBAN, never by name. The IBAN is the account's identity; the
holder name varies in spacing, accents and abbreviation between what a payee
tells you and what their bank stores: one payee produced four different
renderings of their own name, all rejected by VoP, for one unchanged IBAN.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from handlers import wise_transfer as wt  # noqa: E402

# Built at run time from parts so the source holds no IBAN-shaped literal.
IBAN = " ".join(["ES" + "91", "1234", "0418", "4502", "0005", "1332"])
MATCH_IBAN = IBAN.replace(" ", "")


# A different account, built the same way.
OTHER_IBAN = "DE" + "89" + "3704" + "0044" + "0532" + "0130" + "00"


def _acct(account_id: int, iban: str, **extra) -> dict:
    return {"id": account_id, "type": "iban", "details": {"iban": iban}, **extra}


# ── IBAN normalisation ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("ES91 1234 0418", "ES9112340418"),
        ("es911234 0418", "ES9112340418"),
        ("  ES91  1234  ", "ES911234"),
        ("", ""),
    ],
)
def test_normalize_iban(raw, expected):
    assert wt._normalize_iban(raw) == expected


# ── Lookup finds an existing recipient ───────────────────────────────────────


def test_reuses_existing_recipient_despite_spacing(monkeypatch):
    """The stored IBAN has no spaces; the profile's does. Same account."""
    monkeypatch.setattr(
        wt, "_wise_get", lambda *a, **k: [_acct(555, MATCH_IBAN)]
    )
    posted = []
    monkeypatch.setattr(
        wt, "_wise_post", lambda *a, **k: posted.append(a) or {"id": 999}
    )

    got = wt._get_or_create_recipient("tok", 1, IBAN, "Ana Perez Gomez")

    assert got == 555, "must reuse the existing recipient"
    assert not posted, "must NOT create a duplicate recipient"


def test_reuse_ignores_the_holder_name(monkeypatch):
    """A different name on the same IBAN is still the same account."""
    monkeypatch.setattr(
        wt, "_wise_get", lambda *a, **k: [_acct(555, MATCH_IBAN)]
    )
    monkeypatch.setattr(
        wt, "_wise_post", lambda *a, **k: pytest.fail("must not create")
    )
    # Every rendering of the holder name resolves to the same account.
    for name in (
        "AnaPerez Gomez",
        "Ana Perez Gomez",
        "Ana María Pérez Gómez",
        "A Perez Gomez",
    ):
        assert wt._get_or_create_recipient("tok", 1, IBAN, name) == 555


def test_plain_list_response_shape(monkeypatch):
    monkeypatch.setattr(
        wt, "_wise_get", lambda *a, **k: [_acct(555, MATCH_IBAN)]
    )
    assert wt._find_existing_recipient("tok", 1, IBAN) == 555


# ── Falling through to create ────────────────────────────────────────────────


def test_creates_when_no_match(monkeypatch):
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: [_acct(1, OTHER_IBAN)])
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: {"id": 777})
    assert wt._get_or_create_recipient("tok", 1, IBAN, "Someone") == 777


def test_lookup_failure_fails_closed_and_never_creates(monkeypatch):
    """A failed lookup is NOT "no match": it must raise, not create."""

    def boom(*a, **k):
        raise OSError("wise unreachable")

    monkeypatch.setattr(wt, "_wise_get", boom)
    monkeypatch.setattr(
        wt, "_wise_post", lambda *a, **k: pytest.fail("must not create on a failed lookup")
    )
    with pytest.raises(wt.WiseRecipientError):
        wt._get_or_create_recipient("tok", 1, IBAN, "Someone")


def test_http_401_names_an_invalid_or_expired_token(monkeypatch):
    import urllib.error

    def unauthorized(*a, **k):
        raise urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)

    monkeypatch.setattr(wt, "_wise_get", unauthorized)
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: pytest.fail("must not create"))
    with pytest.raises(wt.WiseRecipientError, match="invalid or expired"):
        wt._get_or_create_recipient("tok", 1, IBAN, "Someone")


def test_unexpected_shape_fails_closed_and_never_creates(monkeypatch):
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: "not-a-list")
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: pytest.fail("must not create"))
    with pytest.raises(wt.WiseRecipientError):
        wt._get_or_create_recipient("tok", 1, IBAN, "Someone")


# ── Row classification: allow-list, fail closed ─────────────────────────────


def _refuses_without_creating(monkeypatch, payload):
    """The lookup refuses and no recipient POST is made."""
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: payload)
    posted = []
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: posted.append(a) or {"id": 999})
    with pytest.raises(wt.WiseRecipientError):
        wt._get_or_create_recipient("tok", 1, IBAN, "Someone")
    assert not posted, "must not create a recipient"


VALID = _acct(10, OTHER_IBAN)

UNREADABLE_ROWS = {
    "unknown_type": {"id": 11, "type": "wallet", "details": {}},
    "missing_type": {"id": 11, "details": {"iban": OTHER_IBAN}},
    "null_type": {"id": 11, "type": None, "details": {"iban": OTHER_IBAN}},
    "empty_type": {"id": 11, "type": "", "details": {}},
    "upper_case_type": {"id": 11, "type": "IBAN", "details": {}},
    # FULLWIDTH LATIN SMALL LETTER I: equals "iban" only after NFKC folding.
    "unicode_variant_type": {"id": 11, "type": "ｉban", "details": {}},
    "non_string_type": {"id": 11, "type": 1, "details": {"iban": OTHER_IBAN}},
    "null_details": {"id": 11, "type": "iban", "details": None},
    "missing_details": {"id": 11, "type": "iban"},
    "details_not_object": {"id": 11, "type": "iban", "details": "x"},
    "details_without_iban": {"id": 11, "type": "iban", "details": {}},
    "empty_iban": {"id": 11, "type": "iban", "details": {"iban": "  "}},
    "non_string_iban": {"id": 11, "type": "iban", "details": {"iban": 123}},
    "non_object_row_none": None,
    "non_object_row_string": "junk",
    "non_object_row_list": [OTHER_IBAN],
    "non_iban_type_null_details": {"id": 11, "type": "balance", "details": None},
    "non_iban_type_bool_id": {"id": True, "type": "balance", "details": {}},
    "non_iban_type_float_id": {"id": 11.0, "type": "balance", "details": {}},
    "non_iban_type_missing_id": {"type": "balance", "details": {}},
}


@pytest.mark.parametrize("name", sorted(UNREADABLE_ROWS))
def test_unreadable_row_in_short_list_refuses(monkeypatch, name):
    """One unreadable row beside valid rows, in a list too short to be a full
    page: the row might be the match, so the lookup refuses."""
    _refuses_without_creating(monkeypatch, [VALID, UNREADABLE_ROWS[name], VALID])


@pytest.mark.parametrize("bad_id", [True, False, 1.0, 555.5, "555", None, 0, -5])
def test_matching_row_without_valid_id_refuses(monkeypatch, bad_id):
    row = {"id": bad_id, "type": "iban", "details": {"iban": MATCH_IBAN}}
    _refuses_without_creating(monkeypatch, [row])


@pytest.mark.parametrize("flag", ["false", 0, 1, "true"])
def test_matching_row_with_unreadable_active_flag_refuses(monkeypatch, flag):
    row = _acct(555, MATCH_IBAN, active=flag)
    _refuses_without_creating(monkeypatch, [row])


@pytest.mark.parametrize("non_iban_type", sorted(wt._NON_IBAN_RECIPIENT_TYPES))
def test_allow_listed_non_iban_row_is_skipped(monkeypatch, non_iban_type):
    row = {"id": 12, "type": non_iban_type, "details": {"accountNumber": "1"}}
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: [row, VALID])
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: {"id": 777})
    assert wt._get_or_create_recipient("tok", 1, IBAN, "Someone") == 777


def test_inactive_match_is_ignored_and_short_list_creates(monkeypatch):
    row = _acct(555, MATCH_IBAN, active=False)
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: [row])
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: {"id": 777})
    assert wt._get_or_create_recipient("tok", 1, IBAN, "Someone") == 777


@pytest.mark.parametrize(
    "payload",
    [
        {"content": [_acct(555, MATCH_IBAN)]},
        {"accounts": [_acct(555, MATCH_IBAN)]},
        {},
        None,
    ],
)
def test_non_list_reply_refuses(monkeypatch, payload):
    _refuses_without_creating(monkeypatch, payload)


def test_two_active_matches_refuse(monkeypatch):
    rows = [_acct(555, MATCH_IBAN), _acct(556, IBAN)]
    _refuses_without_creating(monkeypatch, rows)


# ── Full page: the list may be incomplete ────────────────────────────────────


def test_full_page_without_match_refuses(monkeypatch):
    rows = [_acct(100 + i, OTHER_IBAN) for i in range(wt._RECIPIENT_PAGE_LIMIT)]
    _refuses_without_creating(monkeypatch, rows)


def test_one_short_of_full_page_without_match_creates(monkeypatch):
    rows = [_acct(100 + i, OTHER_IBAN) for i in range(wt._RECIPIENT_PAGE_LIMIT - 1)]
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: rows)
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: {"id": 777})
    assert wt._get_or_create_recipient("tok", 1, IBAN, "Someone") == 777


def test_full_page_with_one_active_match_reuses(monkeypatch):
    rows = [_acct(100 + i, OTHER_IBAN) for i in range(wt._RECIPIENT_PAGE_LIMIT)]
    rows.append(_acct(555, MATCH_IBAN))
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: rows)
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: pytest.fail("must not create"))
    assert wt._get_or_create_recipient("tok", 1, IBAN, "Someone") == 555


# ── legalType validation still applies on the create path ────────────────────


def test_invalid_legal_type_still_rejected(monkeypatch):
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: [])
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: {"id": 777})
    with pytest.raises(ValueError, match="legalType"):
        wt._get_or_create_recipient("tok", 1, IBAN, "X", legal_type="CHARITY")
