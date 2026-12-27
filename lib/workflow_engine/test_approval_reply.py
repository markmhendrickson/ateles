"""Approval-by-message decisions; all addresses and records are fictitious."""

from datetime import datetime, timedelta, timezone

import pytest

from lib.workflow_engine.approval_reply import interpret_approval_reply


NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


def decide(*, now=NOW, missing_staleness_key=None, **changes):
    reply = {
        "sender_address": "staff-a@example.test",
        "text": "ENVIAR",
        "auth_results": {"spf": "pass", "dkim": "pass", "dmarc": "pass"},
        "correlates_to": {"approval_message_id": "msg-1", "draft_id": "draft-1", "draft_version": 2},
    }
    approval = {
        "approval_message_id": "msg-1", "checkpoint_id": "check-1",
        "draft_id": "draft-1", "draft_version": 2, "status": "open",
        "created_at": NOW - timedelta(minutes=5), "resolved_by": None,
        "recipient_summary": "customer@example.test", "urgent": False,
    }
    binding = {
        "registered_addresses": {"staff-a@example.test": {"approver_id": "staff-a", "display_name": "Staff A"}},
        "resolve_allowed": {"staff-a"},
    }
    vocabulary = {"approve": ["ENVIAR"], "reject": ["NO"],
                  "correct": ["CORREGIR", "CORREGEIX"]}
    staleness = {
        "draft_created_at": NOW - timedelta(minutes=5),
        "patient_last_message_at": NOW - timedelta(minutes=10),
        "draft_inputs_changed": False, "max_draft_age": timedelta(hours=1),
    }
    parts = {"reply": reply, "approval": approval, "binding": binding,
             "vocabulary": vocabulary, "staleness": staleness}
    for key, value in changes.items():
        if isinstance(value, dict):
            parts[key].update(value)
        else:
            parts[key] = value
    if missing_staleness_key is not None:
        parts["staleness"].pop(missing_staleness_key)
    return interpret_approval_reply(parts["reply"], parts["approval"], parts["binding"],
                                    parts["vocabulary"], parts["staleness"], now)


@pytest.mark.parametrize("text,kind,reason,corrected", [
    ("ENVIAR", "approve", None, None),
    ("  enviar  \n", "approve", None, None),
    ("ÉNVIAR", "approve", None, None),
    ("NO", "reject", None, None),
    ("No falta información", "reject", "falta información", None),
    ("CORREGIR Buenas tardes", "correct", None, "Buenas tardes"),
    ("CORREGEIX Bon dia\nEl text nou", "correct", None, "Bon dia\nEl text nou"),
    ("ok", "observation_unknown", "unrecognized_reply", None),
    ("si", "observation_unknown", "unrecognized_reply", None),
    ("ENVIAR por favor", "observation_unknown", "unrecognized_reply", None),
    ("CORREGIR", "observation_unknown", "unrecognized_reply", None),
    ("Hello\nENVIAR", "observation_unknown", "unrecognized_reply", None),
    ("\n> ENVIAR", "observation_unknown", "unrecognized_reply", None),
    ("ok\n> ENVIAR", "observation_unknown", "unrecognized_reply", None),
    ("\nOn Monday wrote:\nENVIAR", "observation_unknown", "unrecognized_reply", None),
    ("\n-----Original Message\nENVIAR", "observation_unknown", "unrecognized_reply", None),
])
def test_text_decision(text, kind, reason, corrected):
    result = decide(reply={"text": text})
    assert (result.kind, result.reason, result.text) == (kind, reason, corrected)
    assert result.resolved_by_name == ("Staff A" if kind in {"approve", "reject", "correct"} else None)


@pytest.mark.parametrize("action,text,expected", [
    ("reject", "E\u0301DIT replacement", "replacement"),
    ("correct", "E\u0301DIT replacement", "replacement"),
])
def test_text_decision_decomposed_supplied_word(action, text, expected):
    words = {"approve": ["SEND"], "reject": ["NO"], "correct": ["CORREGIR"]}
    words[action] = ["\u00c9DIT"]
    result = decide(vocabulary=words, reply={"text": text})
    assert result.kind == action
    assert (result.reason, result.text) == ((expected, None) if action == "reject" else (None, expected))


@pytest.mark.parametrize("auth", [
    {"spf": "fail", "dkim": "fail", "dmarc": "fail"},
    {"spf": "pass", "dkim": "none", "dmarc": "none"},
    {"spf": "unreadable", "dkim": "pass", "dmarc": "unreadable"},
    {},
])
def test_unauthenticated_never_approves(auth):
    assert decide(reply={"auth_results": auth}).kind == "refused_unauthenticated"


def test_dmarc_or_aligned_spf_and_dkim_can_authenticate():
    assert decide(reply={"auth_results": {"dmarc": "pass", "spf": "fail", "dkim": "fail"}}).kind == "approve"
    assert decide(reply={"auth_results": {"dmarc": "none", "spf": "pass", "dkim": "pass",
                                          "spf_domain": "example.test", "dkim_domain": "example.test"}}).kind == "approve"


def test_same_display_name_does_not_authorize_another_approver():
    result = decide(
        reply={"sender_address": "staff-b@example.test"},
        binding={"registered_addresses": {
            "staff-a@example.test": {"approver_id": "staff-a", "display_name": "Staff A"},
            "staff-b@example.test": {"approver_id": "staff-b", "display_name": "Staff A"},
        }},
    )
    assert result.kind == "refused_not_approver"


@pytest.mark.parametrize("sender", [[], "", None, "no-at-sign", "a@@example.test", " a@example.test "])
def test_malformed_sender_refuses_before_binding_lookup(sender):
    binding = {"registered_addresses": {
        "staff-a@example.test": {"approver_id": "staff-a", "display_name": "Staff A"},
    }}
    if not isinstance(sender, list):
        binding["registered_addresses"][sender] = {"approver_id": "staff-a", "display_name": "Staff A"}
    result = decide(reply={"sender_address": sender}, binding=binding)
    assert result.kind == "refused_unauthenticated"


@pytest.mark.parametrize("action", ["reject", "correct"])
@pytest.mark.parametrize("words", [["NO", "NO GRACIAS"], ["NO GRACIAS", "NO"]])
def test_longest_word_takes_precedence_within_action(action, words):
    vocabulary = {"approve": ["SEND"], "reject": ["STOP"], "correct": ["EDIT"]}
    vocabulary[action] = words
    text = "NO GRACIAS" if action == "reject" else "NO GRACIAS nuevo"
    result = decide(vocabulary=vocabulary, reply={"text": text})
    if action == "reject":
        assert (result.kind, result.reason) == ("reject", None)
    else:
        assert (result.kind, result.text) == ("correct", "nuevo")


def test_non_mapping_staleness_fails_closed():
    result = decide(staleness=None)
    assert (result.kind, result.reason) == ("refused_stale", "invalid_staleness_data")


@pytest.mark.parametrize("field,value", [
    ("draft_created_at", None),
    ("draft_created_at", "bad"),
    ("patient_last_message_at", None),
    ("patient_last_message_at", "bad"),
    ("now", None),
    ("now", "bad"),
])
def test_malformed_freshness_inputs_fail_closed(field, value):
    result = decide(now=value) if field == "now" else decide(staleness={field: value})
    assert (result.kind, result.reason) == ("refused_stale", "invalid_staleness_data")


@pytest.mark.parametrize("field", ["draft_created_at", "patient_last_message_at"])
def test_missing_freshness_inputs_fail_closed(field):
    result = decide(missing_staleness_key=field)
    assert (result.kind, result.reason) == ("refused_stale", "invalid_staleness_data")


@pytest.mark.parametrize("dmarc", ["fail", "unreadable"])
def test_bad_dmarc_refuses_even_when_spf_and_dkim_pass(dmarc):
    auth = {"dmarc": dmarc, "spf": "pass", "dkim": "pass",
            "spf_domain": "example.test", "dkim_domain": "example.test"}
    assert decide(reply={"auth_results": auth}).kind == "refused_unauthenticated"


def test_missing_dmarc_refuses_even_when_spf_and_dkim_pass():
    auth = {"spf": "pass", "dkim": "pass",
            "spf_domain": "example.test", "dkim_domain": "example.test"}
    assert decide(reply={"auth_results": auth}).kind == "refused_unauthenticated"


def test_unaligned_authenticated_domains_refuse():
    auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
            "spf_domain": "other.test", "dkim_domain": "other.test"}
    assert decide(reply={"auth_results": auth}).kind == "refused_unauthenticated"


def test_aligned_authenticated_domain_approves():
    auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
            "spf_domain": "example.test", "dkim_domain": "example.test"}
    assert decide(reply={"auth_results": auth}).kind == "approve"


@pytest.mark.parametrize("method", ["spf", "dkim"])
@pytest.mark.parametrize("sender_domain,authenticated_domain", [
    ("ss.test", "ß.test"),
    ("s.test", "ſ.test"),
])
def test_unicode_casefold_is_not_domain_alignment(method, sender_domain, authenticated_domain):
    sender = f"staff-a@{sender_domain}"
    auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
            "spf_domain": sender_domain, "dkim_domain": sender_domain}
    auth[f"{method}_domain"] = authenticated_domain
    binding = {"registered_addresses": {sender: {"approver_id": "staff-a", "display_name": "Staff A"}}}
    result = decide(reply={"sender_address": sender, "auth_results": auth}, binding=binding)
    assert result.kind == "refused_unauthenticated"


@pytest.mark.parametrize("method", ["spf", "dkim"])
@pytest.mark.parametrize("sender_domain,authenticated_domain", [
    ("a.test", "ａ.test"),
    ("I.test", "ı.test"),
    ("i.test", "İ.test"),
])
def test_distinct_unicode_domains_do_not_align(method, sender_domain, authenticated_domain):
    sender = f"staff-a@{sender_domain}"
    auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
            "spf_domain": sender_domain, "dkim_domain": sender_domain}
    auth[f"{method}_domain"] = authenticated_domain
    binding = {"registered_addresses": {sender: {"approver_id": "staff-a", "display_name": "Staff A"}}}
    result = decide(reply={"sender_address": sender, "auth_results": auth}, binding=binding)
    assert result.kind == "refused_unauthenticated"


@pytest.mark.parametrize("method", ["spf", "dkim"])
@pytest.mark.parametrize("authenticated_domain", ["EXAMPLE.TEST"])
def test_ascii_case_aligns(method, authenticated_domain):
    auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
            "spf_domain": "example.test", "dkim_domain": "example.test"}
    auth[f"{method}_domain"] = authenticated_domain
    assert decide(reply={"auth_results": auth}).kind == "approve"


def test_unicode_domain_aligns_with_its_ascii_idna_name():
    sender = "staff-a@café.test"
    auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
            "spf_domain": "xn--caf-dma.test", "dkim_domain": "xn--caf-dma.test"}
    binding = {"registered_addresses": {
        "staff-a@xn--caf-dma.test": {"approver_id": "staff-a", "display_name": "Staff A"},
    }}
    assert decide(reply={"sender_address": sender, "auth_results": auth}, binding=binding).kind == "approve"


@pytest.mark.parametrize("method", ["spf", "dkim"])
@pytest.mark.parametrize("domain", ["bad_name.test", "a..test", "\ud800.test"])
def test_nonconvertible_authenticated_domain_refuses(method, domain):
    auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
            "spf_domain": "example.test", "dkim_domain": "example.test"}
    auth[f"{method}_domain"] = domain
    assert decide(reply={"auth_results": auth}).kind == "refused_unauthenticated"


def test_nonconvertible_sender_domain_refuses_alignment():
    sender = "staff-a@bad_name.test"
    auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
            "spf_domain": "bad_name.test", "dkim_domain": "bad_name.test"}
    binding = {"registered_addresses": {sender: {"approver_id": "staff-a", "display_name": "Staff A"}}}
    result = decide(reply={"sender_address": sender, "auth_results": auth}, binding=binding)
    assert result.kind == "refused_unauthenticated"


def test_registered_address_domain_uses_ascii_case():
    sender = "staff-a@EXAMPLE.TEST"
    auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
            "spf_domain": "example.test", "dkim_domain": "example.test"}
    assert decide(reply={"sender_address": sender, "auth_results": auth}).kind == "approve"


def test_malformed_sender_domain_refuses_even_with_dmarc_pass():
    sender = "staff-a@example.test."
    binding = {"registered_addresses": {
        sender: {"approver_id": "staff-a", "display_name": "Staff A"},
    }}
    assert decide(reply={"sender_address": sender}, binding=binding).kind == "refused_unauthenticated"


@pytest.mark.parametrize("method", ["spf", "dkim"])
def test_supplied_malformed_auth_domain_refuses_even_with_dmarc_pass(method):
    auth = {"dmarc": "pass", "spf": "pass", "dkim": "pass",
            f"{method}_domain": "-example.test"}
    assert decide(reply={"auth_results": auth}).kind == "refused_unauthenticated"


def test_ambiguous_registered_address_domain_refuses():
    binding = {"registered_addresses": {
        "staff-a@example.test": {"approver_id": "staff-a", "display_name": "Staff A"},
        "staff-a@EXAMPLE.TEST.": {"approver_id": "staff-a", "display_name": "Staff A"},
    }}
    assert decide(binding=binding).kind == "refused_not_approver"


@pytest.mark.parametrize("bad_address", ["staff-b@bad_name.test", "staff-b@a..test", 17])
def test_malformed_registered_address_row_refuses(bad_address):
    binding = {"registered_addresses": {
        "staff-a@example.test": {"approver_id": "staff-a", "display_name": "Staff A"},
        bad_address: {"approver_id": "staff-b", "display_name": "Staff B"},
    }}
    assert decide(binding=binding).kind == "refused_not_approver"


@pytest.mark.parametrize("address,record", [
    ("staff-b@example.test", None),
    ("staff-b@example.test", "not a record"),
    ("staff-b@example.test", {"display_name": "Staff B"}),
    ("staff-b@example.test", {"approver_id": "staff-b"}),
    ("staff-b@example.test", {"approver_id": 2, "display_name": "Staff B"}),
    ("staff-b@example.test", {"approver_id": "staff-b", "display_name": 2}),
    ("", {"approver_id": "staff-b", "display_name": "Staff B"}),
    (17, {"approver_id": "staff-b", "display_name": "Staff B"}),
])
def test_unrelated_malformed_registry_row_refuses_approval(address, record):
    binding = {"registered_addresses": {
        "staff-a@example.test": {"approver_id": "staff-a", "display_name": "Staff A"},
        address: record,
    }}
    assert decide(binding=binding).kind == "refused_not_approver"


@pytest.mark.parametrize("allowed", [
    {"staff-a", None},
    ["staff-a", 2],
    ["staff-a", ""],
    ["staff-a", {"bad": "value"}],
])
def test_malformed_unrelated_allowed_value_refuses_approval(allowed):
    assert decide(binding={"resolve_allowed": allowed}).kind == "refused_not_approver"


@pytest.mark.parametrize("domain", [
    ".example.test", "example.test.", "example..test", "-example.test",
    "example-.test", "", "a" * 64 + ".test", "a." * 125 + "test",
])
def test_malformed_domain_refuses_across_authentication_inputs(domain):
    sender = f"staff-a@{domain}"
    auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
            "spf_domain": domain, "dkim_domain": domain}
    binding = {"registered_addresses": {
        sender: {"approver_id": "staff-a", "display_name": "Staff A"},
    }}
    assert decide(reply={"sender_address": sender, "auth_results": auth}, binding=binding).kind == "refused_unauthenticated"
    for method in ("spf", "dkim"):
        method_auth = {"dmarc": "none", "spf": "pass", "dkim": "pass",
                       "spf_domain": "example.test", "dkim_domain": "example.test"}
        method_auth[f"{method}_domain"] = domain
        assert decide(reply={"auth_results": method_auth}).kind == "refused_unauthenticated"
    assert decide(binding={"registered_addresses": {
        "staff-a@example.test": {"approver_id": "staff-a", "display_name": "Staff A"},
        f"staff-b@{domain}": {"approver_id": "staff-b", "display_name": "Staff B"},
    }}).kind == "refused_not_approver"


@pytest.mark.parametrize("spf,dkim", [("pass", "none"), ("none", "pass")])
def test_single_aligned_authentication_method_refuses_without_dmarc(spf, dkim):
    auth = {"dmarc": "none", "spf": spf, "dkim": dkim,
            "spf_domain": "example.test", "dkim_domain": "example.test"}
    assert decide(reply={"auth_results": auth}).kind == "refused_unauthenticated"


@pytest.mark.parametrize("text,vocabulary", [
    ("ＥＮＶＩＡＲ", None),
    ("OﬃCE", {"approve": ["OFFICE"], "reject": ["NO"], "correct": ["CORREGIR"]}),
])
def test_compatibility_glyph_approval_lookalikes_refuse(text, vocabulary):
    changes = {"reply": {"text": text}}
    if vocabulary is not None:
        changes["vocabulary"] = vocabulary
    result = decide(**changes)
    assert (result.kind, result.reason) == ("observation_unknown", "unrecognized_reply")


@pytest.mark.parametrize("version", [True, 1.0])
def test_malformed_correlation_version_refuses(version):
    result = decide(approval={"draft_version": 1},
                    reply={"correlates_to": {"approval_message_id": "msg-1",
                                             "draft_id": "draft-1", "draft_version": version}})
    assert (result.kind, result.reason) == ("observation_unknown", "missing_or_wrong_correlation")


def test_malformed_correlation_draft_id_refuses():
    result = decide(reply={"correlates_to": {"approval_message_id": "msg-1",
                                             "draft_id": ["draft-1"], "draft_version": 2}})
    assert (result.kind, result.reason) == ("observation_unknown", "missing_or_wrong_correlation")


def test_registered_but_not_allowed_and_unknown_sender():
    assert decide(binding={"resolve_allowed": set()}).kind == "refused_not_approver"
    assert decide(reply={"sender_address": "stranger@example.test"}).kind == "refused_not_approver"


@pytest.mark.parametrize("correlation", [
    {},
    {"approval_message_id": "msg-2", "draft_id": "draft-1", "draft_version": 2},
    {"approval_message_id": "msg-1", "draft_id": "draft-2", "draft_version": 2},
    {"approval_message_id": "msg-1", "draft_id": "draft-1", "draft_version": 1},
])
def test_requires_exact_message_and_version(correlation):
    assert decide(reply={"correlates_to": correlation}).kind == "observation_unknown"


def test_resolved_reply_is_already_handled_even_if_later_text_differs():
    first = decide()
    second = decide(approval={"status": "resolved", "resolved_by": first.resolved_by_name},
                    reply={"text": "NO"})
    assert first.kind == "approve"
    assert (second.kind, second.by_name) == ("already_handled", "Staff A")


@pytest.mark.parametrize("status", ["stale", "timed_out"])
def test_closed_approval_cannot_be_used(status):
    assert decide(approval={"status": status}).kind == "refused_stale"


@pytest.mark.parametrize("change,reason", [
    ({"draft_created_at": NOW - timedelta(hours=2)}, "draft_too_old"),
    ({"patient_last_message_at": NOW}, "new_patient_message"),
    ({"draft_inputs_changed": True}, "draft_inputs_changed"),
])
def test_stale_draft_blocks_approval_but_allows_other_answers(change, reason):
    result = decide(staleness=change)
    assert (result.kind, result.reason) == ("refused_stale", reason)
    assert decide(staleness=change, reply={"text": "NO"}).kind == "reject"
    assert decide(staleness=change, reply={"text": "CORREGIR Nuevo"}).kind == "correct"


@pytest.mark.parametrize("created,now", [
    (NOW.replace(tzinfo=None), NOW),
    (NOW, NOW.replace(tzinfo=None)),
])
def test_mixed_timezone_freshness_fails_closed(created, now):
    result = decide(staleness={"draft_created_at": created}, now=now)
    assert (result.kind, result.reason) == ("refused_stale", "invalid_staleness_data")


def test_urgent_record_never_approves():
    assert decide(approval={"urgent": True}).kind == "refused_urgent_no_draft"
    assert decide(approval={"urgent": True}, reply={"text": "NO"}).kind == "reject"


def test_vocabulary_is_supplied_data():
    words = {"approve": ["SEND"], "reject": ["STOP"], "correct": ["EDIT"]}
    assert decide(vocabulary=words).kind == "observation_unknown"
    assert decide(vocabulary=words, reply={"text": "send"}).kind == "approve"


@pytest.mark.parametrize("vocabulary,text", [
    ({"approve": ["NO"], "reject": ["no"], "correct": ["EDIT"]}, "NO"),
    ({"approve": ["\u00c9DIT"], "reject": ["NO"], "correct": ["EDIT"]}, "E\u0301DIT replacement"),
    ({"approve": ["SEND"], "reject": ["\u00c9DIT"], "correct": ["EDIT"]}, "E\u0301DIT replacement"),
    ({"approve": ["\u0301"], "reject": ["NO"], "correct": ["EDIT"]}, "\u0301"),
    ({"approve": ["SEND"], "reject": ["\u0301"], "correct": ["EDIT"]}, "SEND"),
    ({"approve": ["SEND"], "reject": ["NO"], "correct": ["\u0301"]}, "SEND"),
    ({"approve": ["SEND"], "reject": ["NO"], "correct": [None]}, "SEND"),
])
def test_invalid_vocabulary_never_approves(vocabulary, text):
    result = decide(vocabulary=vocabulary, reply={"text": text})
    assert (result.kind, result.reason) == ("observation_unknown", "invalid_vocabulary")


@pytest.mark.parametrize("input_name,invalid,kind,reason", [
    ("reply", None, "refused_unauthenticated", None),
    ("binding", None, "refused_not_approver", None),
    ("approval", None, "observation_unknown", "missing_or_wrong_correlation"),
    ("vocabulary", None, "observation_unknown", "invalid_vocabulary"),
])
def test_malformed_top_level_inputs_return_typed_refusal(input_name, invalid, kind, reason):
    result = decide(**{input_name: invalid})
    assert (result.kind, result.reason) == (kind, reason)


def test_first_failing_check_wins():
    result = decide(reply={"auth_results": {}, "correlates_to": {}, "text": "ok"},
                    approval={"status": "resolved", "resolved_by": "Staff B"})
    assert result.kind == "refused_unauthenticated"
    assert decide(reply={"correlates_to": {}}, approval={"status": "resolved"}).kind == "observation_unknown"
    assert decide(reply={"text": "ok"}, staleness={"draft_inputs_changed": True}).kind == "observation_unknown"


def test_missing_safety_inputs_fail_closed():
    assert decide(reply={"auth_results": {"spf": [], "dkim": "pass", "dmarc": "pass"}}).kind == "refused_unauthenticated"
    assert decide(approval={"urgent": None}).kind == "refused_urgent_no_draft"
    assert decide(staleness={"max_draft_age": None}).kind == "refused_stale"
