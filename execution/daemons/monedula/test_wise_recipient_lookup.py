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

import payment_journal  # noqa: E402
from handlers import wise_transfer as wt  # noqa: E402
from handlers.payment_profile import PaymentProfile  # noqa: E402

IBAN = "ES91 1234 0418 4502 0005 1332"


def _acct(account_id: int, iban: str) -> dict:
    return {"id": account_id, "type": "iban", "details": {"iban": iban}}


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
        wt, "_wise_get", lambda *a, **k: [_acct(555, "ES9112340418450200051332")]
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
        wt, "_wise_get", lambda *a, **k: [_acct(555, "ES9112340418450200051332")]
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


def test_reads_the_plain_list_shape(monkeypatch):
    payload = [_acct(555, "ES9112340418450200051332")]
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: payload)
    assert wt._find_existing_recipient("tok", 1, IBAN) == 555


# ── Falling through to create ────────────────────────────────────────────────


def test_creates_when_no_match(monkeypatch):
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: [_acct(1, "DE00 1111")])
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


def test_entries_without_an_iban_are_skipped(monkeypatch):
    """Typed non-IBAN entries (e.g. balances) without an IBAN are skipped."""
    monkeypatch.setattr(
        wt,
        "_wise_get",
        lambda *a, **k: [
            {"id": 1, "type": "balance", "no_details": True},
            {"id": 2, "type": "balance", "details": None},
            {"id": 3, "type": "sort_code", "details": {}},
            {"id": 4, "type": "aba", "details": {"iban": None}},
            _acct(555, "ES9112340418450200051332"),
        ],
    )
    assert wt._find_existing_recipient("tok", 1, IBAN) == 555


# ── legalType validation still applies on the create path ────────────────────


def test_invalid_legal_type_still_rejected(monkeypatch):
    monkeypatch.setattr(wt, "_wise_get", lambda *a, **k: [])
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: {"id": 777})
    with pytest.raises(ValueError, match="legalType"):
        wt._get_or_create_recipient("tok", 1, IBAN, "X", legal_type="CHARITY")


# ── A "no match" is trusted only if the list cannot be a truncated page ──────
#
# Synthetic bodies in the shape the endpoint returns: a plain list of objects
# with an integer id, a type, a boolean active and a details object.
# Balance-type entries carry no iban.

MATCH_IBAN = "ES9112340418450200051332"


def _entry(account_id: int, iban: str | None = None, active: bool = True) -> dict:
    if iban:
        return {"id": account_id, "type": "iban", "active": active, "details": {"iban": iban}}
    return {"id": account_id, "type": "balance", "active": active, "details": {}}


def _others(count: int) -> list[dict]:
    """``count`` entries that do not match: other IBANs and balance entries."""
    return [
        _entry(1000 + n, None if n % 5 == 0 else f"XX00{n:018d}")
        for n in range(count)
    ]


def _serve(monkeypatch, accounts) -> list:
    """Fake both Wise reads and record every POST. Returns the POST log."""

    def get(token, path):
        if path == "/v1/profiles":
            return [{"id": 9, "type": "personal"}]
        assert path.startswith("/v1/accounts?")
        return accounts

    posted: list = []
    monkeypatch.setattr(wt, "_wise_get", get)
    monkeypatch.setattr(
        wt, "_wise_post", lambda *a, **k: posted.append(a) or {"id": 777}
    )
    return posted


@pytest.mark.parametrize("count", [20, 21, 50])
def test_full_page_without_match_raises_and_never_creates(monkeypatch, count):
    posted = _serve(monkeypatch, _others(count))
    with pytest.raises(wt.WiseRecipientError) as err:
        wt._get_or_create_recipient("tok", 9, IBAN, "Someone")
    assert not posted
    assert "may be incomplete" in str(err.value)
    assert "wise_recipient_id" in str(err.value)


def test_full_page_with_only_an_inactive_match_raises(monkeypatch):
    posted = _serve(
        monkeypatch, _others(19) + [_entry(555, MATCH_IBAN, active=False)]
    )
    with pytest.raises(wt.WiseRecipientError, match="may be incomplete"):
        wt._get_or_create_recipient("tok", 9, IBAN, "Someone")
    assert not posted


def test_full_page_with_one_active_match_is_reused(monkeypatch):
    posted = _serve(monkeypatch, _others(19) + [_entry(555, MATCH_IBAN)])
    assert wt._get_or_create_recipient("tok", 9, IBAN, "Someone") == 555
    assert not posted


def test_full_page_with_two_active_matches_is_ambiguous(monkeypatch):
    posted = _serve(
        monkeypatch,
        _others(18) + [_entry(555, MATCH_IBAN), _entry(556, MATCH_IBAN)],
    )
    with pytest.raises(wt.WiseRecipientError, match="ambiguous"):
        wt._get_or_create_recipient("tok", 9, IBAN, "Someone")
    assert not posted


@pytest.mark.parametrize("count", [0, 19])
def test_short_page_without_match_still_creates(monkeypatch, count):
    posted = _serve(monkeypatch, _others(count))
    assert wt._get_or_create_recipient("tok", 9, IBAN, "Someone") == 777
    assert [call[1] for call in posted] == ["/v1/accounts"]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"content": []},
        {"accounts": []},
        {"content": [_entry(555, MATCH_IBAN)]},
        {"accounts": [_entry(555, MATCH_IBAN)]},
        {"content": [], "seekPositionForNext": 1, "size": 20},
        {"content": [], "page": 0, "totalPages": 2},
        {"errors": [{"code": "SYNTHETIC"}]},
        None,
    ],
)
def test_any_non_list_body_raises_and_never_creates(monkeypatch, payload):
    posted = _serve(monkeypatch, payload)
    with pytest.raises(wt.WiseRecipientError, match="unexpected shape"):
        wt._get_or_create_recipient("tok", 9, IBAN, "Someone")
    assert not posted


def _handler() -> wt.WiseTransferHandler:
    return wt.WiseTransferHandler(
        PaymentProfile(
            prefix="SYNTHETIC",
            label="Synthetic",
            calendar_keywords=["synthetic"],
            payment_type="wise",
            amount_eur=1,
            wise_reference="ref",
            wise_iban=IBAN,
            wise_recipient_name="Synthetic Payee",
        )
    )


@pytest.mark.parametrize(
    "accounts,message",
    [(_others(20), "may be incomplete"), ({}, "unexpected shape")],
)
def test_preflight_holds_on_an_untrusted_list(monkeypatch, accounts, message):
    monkeypatch.setenv("WISE_API_TOKEN", "fake-token")
    posted = _serve(monkeypatch, accounts)
    with pytest.raises(wt.WiseRecipientError, match=message):
        _handler().preflight({})
    assert not posted


@pytest.mark.parametrize(
    "accounts", [_others(19), _others(19) + [_entry(555, MATCH_IBAN)]]
)
def test_preflight_passes_when_the_answer_is_trusted(monkeypatch, accounts):
    monkeypatch.setenv("WISE_API_TOKEN", "fake-token")
    posted = _serve(monkeypatch, accounts)
    _handler().preflight({})
    assert not posted


@pytest.mark.parametrize("accounts", [_others(20), {}])
def test_execution_makes_no_post_on_an_untrusted_list(
    monkeypatch, tmp_path, accounts
):
    path = tmp_path / payment_journal.JOURNAL_NAME
    payment_journal.init_journal(path)
    payment_journal.record_intent(
        path,
        "synthetic",
        "approval",
        generation=1,
        rail="wise",
        handler_name="synthetic",
        profile_entity_id="synthetic-profile",
        task_id="synthetic-task",
        approved_terms_hash="synthetic-hash",
        payment_date="2026-01-01",
        match_id="2026-01-01",
    )
    monkeypatch.setenv("WISE_API_TOKEN", "fake-token")
    posted = _serve(monkeypatch, accounts)
    result = _handler().execute({"_wise_journal": (path, "synthetic")})
    assert result["status"] == "not_submitted"
    assert not posted


# ── An entry that cannot be read never permits creation ─────────────────────
#
# Each list below is shorter than the page limit, so before this check the
# unreadable entry was dropped and the lookup read as a trusted "no match".

_UNREADABLE = {
    "entry is None": None,
    "entry is a string": "junk",
    "entry is a list": [MATCH_IBAN],
    "entry is an int": 555,
    "details is a string": {"id": 555, "active": True, "details": MATCH_IBAN},
    "details is a list": {"id": 555, "active": True, "details": [MATCH_IBAN]},
    "iban is an int": {"id": 555, "active": True, "details": {"iban": 9112340418}},
    "iban is a list": {"id": 555, "active": True, "details": {"iban": [MATCH_IBAN]}},
    "matching id missing": {"active": True, "details": {"iban": MATCH_IBAN}},
    "matching id null": {"id": None, "active": True, "details": {"iban": MATCH_IBAN}},
    "matching id zero": {"id": 0, "active": True, "details": {"iban": MATCH_IBAN}},
    "matching id negative": {"id": -5, "active": True, "details": {"iban": MATCH_IBAN}},
    "matching id string": {"id": "555", "active": True, "details": {"iban": MATCH_IBAN}},
    "matching id float": {"id": 555.0, "active": True, "details": {"iban": MATCH_IBAN}},
    "matching id True": {"id": True, "active": True, "details": {"iban": MATCH_IBAN}},
    "inactive matching id null": {
        "id": None,
        "active": False,
        "details": {"iban": MATCH_IBAN},
    },
}


@pytest.mark.parametrize("bad", list(_UNREADABLE.values()), ids=list(_UNREADABLE))
def test_unreadable_entry_raises_and_never_creates(monkeypatch, bad):
    posted = _serve(monkeypatch, _others(3) + [bad])
    with pytest.raises(wt.WiseRecipientError):
        wt._get_or_create_recipient("tok", 9, IBAN, "Someone")
    assert not posted


def test_unreadable_entry_blocks_reuse_of_a_valid_match(monkeypatch):
    """A readable match next to an unreadable entry is not trusted either."""
    posted = _serve(monkeypatch, [_entry(555, MATCH_IBAN), None])
    with pytest.raises(wt.WiseRecipientError):
        wt._get_or_create_recipient("tok", 9, IBAN, "Someone")
    assert not posted


def test_preflight_holds_on_an_unreadable_entry(monkeypatch):
    monkeypatch.setenv("WISE_API_TOKEN", "fake-token")
    posted = _serve(monkeypatch, _others(3) + ["junk"])
    with pytest.raises(wt.WiseRecipientError):
        _handler().preflight({})
    assert not posted


# ── An IBAN or untyped entry without a readable IBAN never permits creation ──
#
# Each list is shorter than the page limit; skipping such an entry would read
# as a trusted "no match" and create a recipient.

_IBAN_ENTRY_UNREADABLE = {
    "iban type, details missing": {"id": 555, "type": "iban", "active": True},
    "iban type, details null": {"id": 555, "type": "iban", "details": None},
    "iban type, details empty": {"id": 555, "type": "iban", "details": {}},
    "iban type, iban null": {"id": 555, "type": "iban", "details": {"iban": None}},
    "iban type, iban int": {"id": 555, "type": "iban", "details": {"iban": 9112}},
    "iban type, iban list": {"id": 555, "type": "iban", "details": {"iban": [MATCH_IBAN]}},
    "IBAN type upper-case, details missing": {"id": 555, "type": "IBAN"},
    "no type, details missing": {"id": 555, "active": True},
    "no type, details null": {"id": 555, "details": None},
    "no type, iban null": {"id": 555, "details": {"iban": None}},
    "empty type, details missing": {"id": 555, "type": ""},
    "blank type, details missing": {"id": 555, "type": "  "},
    "non-string type": {"id": 555, "type": 7},
}


@pytest.mark.parametrize(
    "bad", list(_IBAN_ENTRY_UNREADABLE.values()), ids=list(_IBAN_ENTRY_UNREADABLE)
)
def test_iban_entry_without_readable_iban_raises_and_never_creates(monkeypatch, bad):
    posted = _serve(monkeypatch, _others(3) + [bad])
    with pytest.raises(wt.WiseRecipientError, match="Not creating a recipient"):
        wt._get_or_create_recipient("tok", 9, IBAN, "Someone")
    assert not posted


@pytest.mark.parametrize(
    "entry",
    [
        {"id": 555, "type": "balance"},
        {"id": 555, "type": "balance", "details": None},
        {"id": 555, "type": "sort_code", "details": {"iban": None}},
    ],
)
def test_typed_non_iban_entry_without_details_is_skipped(monkeypatch, entry):
    posted = _serve(monkeypatch, _others(3) + [entry])
    assert wt._get_or_create_recipient("tok", 9, IBAN, "Someone") == 777
    assert [call[1] for call in posted] == ["/v1/accounts"]


# ── A row whose type cannot be read never permits creation ───────────────────
#
# Only the known non-IBAN types may be skipped without an IBAN. Each list is
# shorter than the page limit, so a skipped row would read as "no match".

# Built from parts so the source holds no IBAN-shaped literal; the value is
# "XX00" followed by eighteen nines.
OTHER_IBAN = "XX" + "00" + "9" * 18

_UNREADABLE_TYPE = {
    "unrecognized type, no details": {"id": 555, "type": "unknown_kind"},
    "unrecognized type, other iban": {
        "id": 555, "type": "unknown_kind", "details": {"iban": OTHER_IBAN},
    },
    "empty type, other iban": {"id": 555, "type": "", "details": {"iban": OTHER_IBAN}},
    "blank type, other iban": {"id": 555, "type": " ", "details": {"iban": OTHER_IBAN}},
    "upper-case iban type, other iban": {
        "id": 555, "type": "IBAN", "details": {"iban": OTHER_IBAN},
    },
    "padded iban type, other iban": {
        "id": 555, "type": " iban ", "details": {"iban": OTHER_IBAN},
    },
    "fullwidth iban type, no details": {"id": 555, "type": "ｉｂａｎ"},
    "fullwidth iban type, other iban": {
        "id": 555, "type": "ｉｂａｎ", "details": {"iban": OTHER_IBAN},
    },
    "fullwidth iban type, matching iban": {
        "id": 555, "type": "ｉｂａｎ", "details": {"iban": MATCH_IBAN},
    },
}


@pytest.mark.parametrize("bad", list(_UNREADABLE_TYPE.values()), ids=list(_UNREADABLE_TYPE))
def test_unreadable_type_refuses_creation(monkeypatch, bad):
    posted = _serve(monkeypatch, _others(3) + [bad])
    with pytest.raises(wt.WiseRecipientError, match="Not creating a recipient"):
        wt._get_or_create_recipient("tok", 9, IBAN, "Someone")
    assert not posted


@pytest.mark.parametrize("acct_type", sorted(wt._NON_IBAN_RECIPIENT_TYPES))
def test_each_known_non_iban_type_without_iban_is_skipped(monkeypatch, acct_type):
    posted = _serve(monkeypatch, _others(3) + [{"id": 555, "type": acct_type}])
    assert wt._get_or_create_recipient("tok", 9, IBAN, "Someone") == 777
    assert [call[1] for call in posted] == ["/v1/accounts"]


def test_pinned_recipient_still_skips_the_lookup(monkeypatch):
    monkeypatch.setattr(
        wt, "_wise_get", lambda *a, **k: pytest.fail("no IBAN lookup when pinned")
    )
    monkeypatch.setattr(wt, "_wise_post", lambda *a, **k: pytest.fail("no create"))
    got = wt._get_or_create_recipient(
        "tok", 9, IBAN, "Someone", recipient_id=321,
        recipient_status_lookup=lambda t, r: {"id": r, "active": True},
    )
    assert got == 321
