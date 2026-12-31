"""Approval intake for one current draft; all identities are fictitious."""

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

import pytest

from lib.workflow_engine.approval_intake import accept_approval_message


NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)
WORDS = {"approve": ["ENVIAR"], "reject": ["NO"], "correct": ["CORREGIR"]}
REGISTRY = {"staff@example.test": "Named Staff"}
DRAFT = {"draft_id": "draft-1", "draft_version": 2,
         "state": "awaiting_approval", "content_digest": "a" * 64,
         "approval_requested_at": NOW - timedelta(minutes=5)}
MESSAGE = {"from_address": "staff@example.test",
           "authentication_results": {"spf": "pass", "dkim": "pass", "dmarc": "pass"},
           "received_at": NOW - timedelta(minutes=1), "body": "ENVIAR",
           "draft_reference": {"draft_id": "draft-1", "draft_version": 2}}


def decide(message=None, draft=None, registry=None, **changes):
    return accept_approval_message(
        MESSAGE if message is None else message,
        DRAFT if draft is None else draft,
        REGISTRY if registry is None else registry,
        NOW, max_age=timedelta(hours=1), vocabulary=WORDS, **changes,
    )


def changed(**fields):
    return {**MESSAGE, **fields}


def test_exact_approval_returns_registry_name_and_binding_without_body():
    result = decide()
    assert (result.kind, result.reason, result.approver) == (
        "approved", "approved", "Named Staff")
    assert (result.draft_id, result.draft_version, result.content_digest) == (
        "draft-1", 2, "a" * 64)
    assert result.text is None
    assert "body" not in result.__dict__
    with pytest.raises(FrozenInstanceError):
        result.kind = "revise"


def test_registry_address_matches_without_case_sensitivity():
    assert decide(message=changed(from_address="STAFF@EXAMPLE.TEST")).kind == "approved"


@pytest.mark.parametrize("address", [
    "stranger@example.test", "staffx@example.test", "staff+other@example.test",
    "Staff <staff@example.test>",
])
def test_unregistered_or_lookalike_sender_refuses(address):
    result = decide(message=changed(from_address=address))
    assert result.kind == "refused"
    assert result.approver is None


@pytest.mark.parametrize("auth", [
    {"spf": "pass", "dmarc": "pass"},
    {"spf": "fail", "dkim": "pass", "dmarc": "pass"},
    {"spf": "pass", "dkim": "pass", "dmarc": "fail"},
    {"spf": "pass", "dkim": "unknown", "dmarc": "pass"},
])
def test_all_three_authentication_results_must_explicitly_pass(auth):
    assert decide(message=changed(authentication_results=auth)).kind == "refused"


def test_superseded_version_refuses_as_stale_draft():
    result = decide(message=changed(draft_reference={"draft_id": "draft-1", "draft_version": 1}))
    assert (result.kind, result.reason) == ("refused", "stale_draft")


def test_draft_id_mismatch_refuses():
    assert decide(message=changed(draft_reference={"draft_id": "draft-2", "draft_version": 2})).kind == "refused"


@pytest.mark.parametrize("received_at", [
    NOW + timedelta(seconds=1), NOW - timedelta(hours=2),
    DRAFT["approval_requested_at"],
])
def test_future_old_or_not_newer_message_refuses(received_at):
    assert decide(message=changed(received_at=received_at)).kind == "refused"


@pytest.mark.parametrize("body", [
    "> ENVIAR", "\nOn Monday wrote:\nENVIAR", "ENVIAR\nENVIAR",
    "ENVIAR\n> ENVIAR", "Maybe ENVIAR", "ENVIAR or NO",
])
def test_quoted_repeated_or_ambiguous_approval_refuses(body):
    assert decide(message=changed(body=body)).kind == "refused"


def test_change_request_carries_only_requested_text():
    result = decide(message=changed(body="CORREGIR Use the revised text\nAnd this line"))
    assert (result.kind, result.reason, result.text, result.approver) == (
        "revise", "change_requested", "Use the revised text\nAnd this line", "Named Staff")
    assert "body" not in result.__dict__


@pytest.mark.parametrize("message", [None, {}, {"from_address": []},
                                     changed(body=None), changed(received_at="bad")])
def test_malformed_message_refuses_without_raising(message):
    result = decide(message=message if message is not None else False)
    assert (result.kind, result.reason) == ("refused", "malformed_message")


def test_closed_or_malformed_draft_never_approves():
    assert decide(draft={**DRAFT, "state": "resolved"}).kind == "refused"
    assert decide(draft={**DRAFT, "content_digest": None}).kind == "refused"


def test_naive_timestamp_refuses():
    result = decide(message=changed(received_at=NOW.replace(tzinfo=None)))
    assert (result.kind, result.reason) == ("refused", "invalid_freshness")
