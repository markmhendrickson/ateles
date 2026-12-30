"""Deterministic, in-memory checks for a clinic customer reply draft.

Records use ``name`` for services, ``date`` (ISO) and ``time`` (HH:MM) for
slots. Optional price records live in ``style_rules['price_records']`` and
use ``amount`` and ``currency``; the pilot supplies none.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import re
import unicodedata
from collections.abc import Mapping


_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_SLOT = re.compile(
    r"(?<!\d)(?P<date>\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}/\d{4})"
    r"[^\d\n]{0,32}(?P<time>(?:[01]?\d|2[0-3]):[0-5]\d)\b"
)
_AMOUNT = re.compile(
    r"(?i)(?:[€$£]\s*\d+(?:[.,]\d{1,2})?|"
    r"\b(?:EUR|USD|GBP|euros?|dollars?|pounds?)\s*\d+(?:[.,]\d{1,2})?|"
    r"\b\d+(?:[.,]\d{1,2})?\s*(?:[€$£]|(?:EUR|USD|GBP)\b|euros?\b|dollars?\b|pounds?\b))"
)
_SERVICE_CUE = re.compile(
    r"(?i)\b(?:we offer|ofrecemos|oferim|service(?: of)?|"
    r"servicio de|servei de|appointment for|cita para)\s+"
    r"(?P<name>[^.!?;\n]+)"
)
_SERVICE_END = re.compile(
    r"(?i)\s+\b(?:on|at|el|a las|a les|for|per|para)\b\s+(?=\d)|"
    r"\s+\b(?:on|at|el)\b\s+(?=\d)"
)


def _words(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text.casefold())
    folded = "".join(character for character in folded
                     if not unicodedata.combining(character))
    return _WORD.findall(folded)


def _phrase_in(words: list[str], phrase: list[str]) -> bool:
    return bool(phrase) and any(words[index:index + len(phrase)] == phrase
                                for index in range(len(words) - len(phrase) + 1))


def _date(value: str) -> str | None:
    try:
        pattern = "%Y-%m-%d" if "-" in value else "%d/%m/%Y"
        return datetime.strptime(value, pattern).date().isoformat()
    except (TypeError, ValueError):
        return None


def _amount(value: str) -> tuple[Decimal, str] | None:
    number = re.search(r"\d+(?:[.,]\d{1,2})?", value)
    if number is None:
        return None
    unit = "EUR" if re.search(r"(?i)€|\beuros?\b|\bEUR\b", value) else (
        "USD" if re.search(r"(?i)\$|\bdollars?\b|\bUSD\b", value) else "GBP")
    return Decimal(number.group().replace(",", ".")), unit


def minimise(enquiry_fields: Mapping, allowlist: object) -> tuple[dict, list[str]]:
    """Return only explicitly allowed fields, plus dropped field names in input order."""
    allowed = set(allowlist)
    return ({key: value for key, value in enquiry_fields.items() if key in allowed},
            [key for key in enquiry_fields if key not in allowed])


def grounding_lint(draft_text: str, enquiry_text: str, service_records: list,
                   slot_records: list, style_rules: Mapping, recipient: str,
                   opt_outs: list) -> dict:
    """Return every mechanical finding; callers must hold a draft on failure."""
    if (not all(isinstance(value, str) for value in (draft_text, enquiry_text, recipient))
            or not isinstance(style_rules, Mapping)
            or not isinstance(service_records, (list, tuple))
            or not isinstance(slot_records, (list, tuple))
            or not isinstance(opt_outs, (list, tuple, set, frozenset))
            or any(not isinstance(value, str) for value in opt_outs)
            or not isinstance(style_rules.get("health_terms"), (list, tuple))
            or any(not isinstance(value, str) for value in style_rules["health_terms"])
            or not isinstance(style_rules.get("advice_phrases"), Mapping)
            or any(not isinstance(phrases, (list, tuple)) or
                   any(not isinstance(phrase, str) for phrase in phrases)
                   for phrases in style_rules["advice_phrases"].values())
            or not isinstance(style_rules.get("price_records", []), (list, tuple))):
        return {"passed": False, "findings": [{"rule": "invalid_input",
                                                "detail": "lint inputs are incomplete or malformed"}]}
    findings: list[dict[str, str]] = []

    def report(rule: str, detail: str) -> None:
        findings.append({"rule": rule, "detail": detail})

    draft_words = _words(draft_text)
    known_services = {
        tuple(_words(record["name"])) for record in service_records
        if isinstance(record, Mapping) and isinstance(record.get("name"), str)
    }
    for match in _SERVICE_CUE.finditer(draft_text):
        name = _SERVICE_END.split(match.group("name"), maxsplit=1)[0].strip(" ,:")
        for candidate in re.split(r"(?i)\s*(?:,|\band\b|\by\b|\bi\b)\s*", name):
            words = tuple(_words(candidate))
            if words and words not in known_services:
                report("service", candidate)

    known_slots = {
        (_date(record.get("date")), record.get("time"))
        for record in slot_records if isinstance(record, Mapping)
    }
    for match in _SLOT.finditer(draft_text):
        if (_date(match.group("date")), match.group("time")) not in known_slots:
            report("slot", match.group())

    price_records = style_rules.get("price_records", [])
    known_prices = {
        _amount(f"{record.get('amount')} {record.get('currency')}")
        for record in price_records
        if isinstance(record, Mapping) and record.get("currency") in {"EUR", "USD", "GBP"}
    }
    for match in _AMOUNT.finditer(draft_text):
        if _amount(match.group()) not in known_prices:
            report("amount", match.group())

    health_terms = [_words(term) for term in style_rules.get("health_terms", [])]
    for sentence in re.split(r"[.!?\n]+", enquiry_text):
        sentence_words = _words(sentence)
        if not any(_phrase_in(sentence_words, term) for term in health_terms):
            continue
        for index in range(len(sentence_words) - 2):
            if _phrase_in(draft_words, sentence_words[index:index + 3]):
                report("health_echo", "three consecutive enquiry words")
                break

    advice = style_rules.get("advice_phrases", {})
    for phrases in advice.values():
        for phrase in phrases:
            if _phrase_in(draft_words, _words(phrase)):
                report("clinical_advice", phrase)

    if recipient.strip().casefold() in {
        address.strip().casefold() for address in opt_outs
    }:
        report("opt_out", "recipient is opted out")

    return {"passed": not findings, "findings": findings}
