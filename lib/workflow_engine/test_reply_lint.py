"""Fictitious multilingual examples for customer reply checks."""

import pytest

from lib.workflow_engine.reply_lint import grounding_lint, minimise


RULES = {
    "health_terms": ["dolor", "pain"],
    "advice_phrases": {
        "es": ["tome medicación"],
        "ca": ["prengui medicació"],
        "en": ["take medication"],
    },
}
SERVICES = [{"name": "Masaje"}, {"name": "Massatge"}, {"name": "Massage"}]
SLOTS = [{"date": "2027-01-12", "time": "10:00"}]


def lint(draft, enquiry="Hola, quisiera pedir una cita.", **changes):
    inputs = {
        "draft_text": draft,
        "enquiry_text": enquiry,
        "service_records": SERVICES,
        "slot_records": SLOTS,
        "style_rules": RULES,
        "recipient": "guest@example.test",
        "opt_outs": [],
    }
    inputs.update(changes)
    return grounding_lint(**inputs)


def rules(result):
    return [finding["rule"] for finding in result["findings"]]


def test_minimise_uses_supplied_allowlist_and_names_dropped_fields():
    fields = {"sender_name": "Guest", "reply_language": "ca", "health_note": "omit"}
    kept, dropped = minimise(fields, {"sender_name", "reply_language"})
    assert kept == {"sender_name": "Guest", "reply_language": "ca"}
    assert dropped == ["health_note"]
    assert minimise(fields, {"reply_language"}) == ({"reply_language": "ca"},
                                                      ["sender_name", "health_note"])


@pytest.mark.parametrize("draft", [
    "Ofrecemos Masaje.", "Oferim Massatge.", "We offer Massage.",
])
def test_recorded_service_passes_in_three_languages(draft):
    assert lint(draft) == {"passed": True, "findings": []}


@pytest.mark.parametrize("draft", [
    "Ofrecemos Acupuntura.", "Oferim Acupuntura.", "We offer Acupuncture.",
])
def test_unlisted_service_fails_in_three_languages(draft):
    assert rules(lint(draft)) == ["service"]


@pytest.mark.parametrize("draft", [
    "Ofrecemos Masaje el 12/01/2027 a las 10:00.",
    "Oferim Massatge el 12/01/2027 a les 10:00.",
    "We offer Massage on 12/01/2027 at 10:00.",
])
def test_recorded_slot_passes_in_three_languages(draft):
    assert lint(draft)["passed"] is True


def test_offered_slot_requires_matching_record():
    assert rules(lint("We offer Massage on 12/01/2027 at 11:00.")) == ["slot"]
    assert rules(lint("We offer Massage on 12/01/2027 at 10:00.",
                      slot_records=[])) == ["slot"]


@pytest.mark.parametrize("draft", ["Cuesta 50 euros.", "Costarà 50€.",
                                   "It costs EUR 50."])
def test_invented_price_fails_in_three_languages(draft):
    assert rules(lint(draft)) == ["amount"]


def test_price_requires_an_explicit_matching_record():
    priced = {**RULES, "price_records": [{"amount": 50, "currency": "EUR"}]}
    assert lint("It costs EUR 50.", style_rules=priced)["passed"] is True
    assert rules(lint("It costs EUR 51.", style_rules=priced)) == ["amount"]


def test_health_sentence_three_word_echo_fails_but_paraphrase_passes():
    enquiry = "Tengo dolor fuerte de espalda. Quisiera una cita."
    assert rules(lint("Entiendo: dolor fuerte de espalda.", enquiry)) == ["health_echo"]
    assert lint("Podemos hablar sobre su consulta.", enquiry)["passed"] is True
    assert rules(lint("Entiendo: DÓLOR FUERTE DE espalda.", enquiry)) == ["health_echo"]


@pytest.mark.parametrize("phrase", ["tome medicación", "prengui medicació",
                                     "take medication"])
def test_advice_phrases_fail_in_three_languages(phrase):
    assert rules(lint(f"Please {phrase}.")) == ["clinical_advice"]


def test_style_rules_change_outcome():
    assert lint("Please take medication.")["passed"] is False
    changed = {**RULES, "advice_phrases": {"en": ["seek treatment"]}}
    assert lint("Please take medication.", style_rules=changed)["passed"] is True


def test_opted_out_recipient_fails_after_normalisation():
    assert rules(lint("Hello.", recipient=" Guest@Example.Test ",
                      opt_outs=["guest@example.test"])) == ["opt_out"]


def test_all_findings_are_returned():
    result = lint("We offer Acupuncture on 12/01/2027 at 11:00 for EUR 50. "
                  "Take medication. Pain in my back.",
                  "I have pain in my back.", recipient="guest@example.test",
                  opt_outs=["GUEST@EXAMPLE.TEST"])
    assert set(rules(result)) == {"service", "slot", "amount", "health_echo",
                                  "clinical_advice", "opt_out"}
    assert result["passed"] is False


def test_clean_draft_has_no_findings():
    result = lint("We offer Massage on 12/01/2027 at 10:00. Please reply if useful.")
    assert result == {"passed": True, "findings": []}


def test_missing_style_rules_fail_closed():
    assert rules(lint("Hello.", style_rules={})) == ["invalid_input"]
