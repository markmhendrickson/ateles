"""The credential scanner finds anything shaped like a credential in text.

Scanner-only tests: every scan form, encodings decoded to a fixed point within
the depth bound, explicit credential contexts with a two-character floor,
and the allow list. The Fly launch channels are tested where the launch wires the scan.

Every credential below is synthetic and assembled from fragments at run time,
so no secret-shaped literal sits in this file.
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

_DAEMON_DIR = Path(__file__).resolve().parent
if str(_DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(_DAEMON_DIR))

import credential_scan  # noqa: E402


def _j(*parts: str) -> str:
    return "".join(parts)


# form -> (text placed in the task, the secret part)
_MIXED = _j("aB3d", "E5fG", "7hJ9", "kL1m", "N2pQ", "4rS6")
CREDENTIALS = {
    "labelled_value": (_j("pass", "word: ", "Qz7v", "Lm2R", "t9x"), _j("Qz7v", "Lm2R", "t9x")),
    "bearer_value": (_j("Auth", "orization: Bea", "rer ", _MIXED), _MIXED),
    "private_key_block": (_j("-----BEGIN ", "RSA PRIV", "ATE KEY-----\n", "MIIB", "q0x9"),
                          _j("MIIB", "q0x9")),
    "uri_userinfo": (_j("https://", "deploy", ":", "Pz4w", "q9k2", "@git.example.test/r"),
                     _j("Pz4w", "q9k2")),
    "github_token": (_j("g", "hp_", "A1b2" * 9), "A1b2" * 9),
    "github_pat": (_j("github", "_pat_", "B2c3" * 6), "B2c3" * 6),
    "provider_secret_key": (_j("s", "k-", "C3d4" * 5), "C3d4" * 5),
    "slack_token": (_j("xo", "xb-", "1234-abcd" * 2), "1234-abcd" * 2),
    "aws_access_key": (_j("AK", "IA", "Q7W" * 5, "Z"), _j("Q7W" * 5, "Z")),
    "fly_token": (_j("f", "m2_", "D5e6" * 6), "D5e6" * 6),
    "telegram_bot_token": (_j("1234", "5678", ":", "Ab3_" * 8, "xyz"), _j("Ab3_" * 8, "xyz")),
    "json_web_token": (_j("ey", "J", "hb" * 6, ".", "pl" * 6, ".", "sg" * 4), _j("pl" * 6)),
    "secret_environment_line": (_j("\nDEPLOY_", "TOK", "EN=", "plainvalue", "\n"), "plainvalue"),
    "high_entropy_near_word": (_j("the sec", "ret ", _MIXED, " is attached"), _MIXED),
}

CLEAN_TASK = {
    "title": "Fix the login retry",
    "body": ("Retry the token refresh once on a 401. Read GH_TOKEN from the job, "
             "never print it. See https://github.com/owner/repo/pull/12 and ent_"
             + "0" * 24 + "; head sha " + "ab12" * 10 + "."),
    "brief": "password: required by the form, supplied by the user at run time.",
}


def _stdin(title: str = CLEAN_TASK["title"], body: str = CLEAN_TASK["body"],
           brief: str = CLEAN_TASK["brief"]) -> bytes:
    """Text shaped as a dispatcher assembles it: prompt plus task parts."""
    return (f"You are lanius. Do the task.\n\nTask: {title}\n\n{body}\n\n"
            f"## Task brief\n{brief}\n").encode()


def _place(where: str, text: str) -> bytes:
    return _stdin(**{where: f"{CLEAN_TASK[where]} {text}"})


def test_clean_task_text_passes_the_scan():
    assert credential_scan.scan(_stdin()) is None
    assert credential_scan.scan(_stdin().decode()) is None


@pytest.mark.parametrize("where", ["title", "body", "brief"])
@pytest.mark.parametrize("form", sorted(CREDENTIALS))
def test_every_credential_form_is_found_wherever_the_task_puts_it(form, where):
    assert credential_scan.scan(_place(where, CREDENTIALS[form][0])) is not None


@pytest.mark.parametrize("form", sorted(CREDENTIALS))
def test_a_finding_carries_only_the_rule_and_position(form):
    text, secret = CREDENTIALS[form]
    finding = credential_scan.scan(_place("body", text))
    assert {f for f in vars(finding)} == {"rule", "offset"}
    assert isinstance(finding.rule, str) and isinstance(finding.offset, int)
    for shown in (repr(finding), str(finding)):
        assert secret not in shown and text.strip() not in shown


def test_undecodable_input_is_refused():
    assert credential_scan.scan(b"task \xff\xfe").rule == "undecodable_input"


def test_empty_input_scans_clean():
    assert credential_scan.scan(b"") is None
    assert credential_scan.scan("") is None


# ── Encodings, decoded to a fixed point ──────────────────────────────────────


def _pct(text: str) -> str:
    return "".join(f"%{b:02X}" for b in text.encode())


def _html(text: str) -> str:
    return "".join(f"&#{ord(c)};" for c in text)


def _uesc(text: str) -> str:
    return "".join(f"\\u{ord(c):04x}" for c in text)


def _xesc(text: str) -> str:
    return "".join(f"\\x{ord(c):02x}" for c in text)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _hex(text: str) -> str:
    return text.encode().hex()


ENCODINGS = {"percent": _pct, "html": _html, "unicode_escape": _uesc,
             "byte_escape": _xesc, "base64": _b64, "base64url": _b64url, "hex": _hex}
_TOKEN = CREDENTIALS["github_token"][0]
# A credential no single shape rule matches until decoded: a labelled value.
_LABELLED = CREDENTIALS["labelled_value"][0]


def test_percent_encoded_credential_is_found():
    assert credential_scan.scan(_stdin(body=_pct(_TOKEN))) is not None


@pytest.mark.parametrize("times", [1, 2, 3])
@pytest.mark.parametrize("encoding", sorted(ENCODINGS))
@pytest.mark.parametrize("secret", [_TOKEN, _LABELLED], ids=["token", "labelled"])
def test_each_encoding_nested_is_decoded_and_found(encoding, times, secret):
    text = secret
    for _ in range(times):
        text = ENCODINGS[encoding](text)
    assert credential_scan.scan(_stdin(body=f"see {text} here")) is not None


@pytest.mark.parametrize("chain", [
    ("percent", "base64"), ("base64", "percent"), ("hex", "html"),
    ("unicode_escape", "base64url", "percent"), ("html", "hex", "base64"),
])
def test_mixed_nested_encodings_are_decoded_and_found(chain):
    text = _TOKEN
    for encoding in chain:
        text = ENCODINGS[encoding](text)
    assert credential_scan.scan(_stdin(body=f"see {text} here")) is not None


def test_text_still_changing_at_the_depth_bound_is_refused():
    text = "ok"
    for _ in range(credential_scan.MAX_DECODE_DEPTH + 1):
        text = _pct(text)
    finding = credential_scan.scan(_stdin(body=text))
    assert finding is not None and finding.rule == "decoding_depth_exceeded"


@pytest.mark.parametrize("encoding", ["base64", "base64url", "hex"])
def test_an_embedded_run_still_decoding_at_the_depth_bound_is_refused(encoding):
    text = _TOKEN
    for _ in range(credential_scan.MAX_DECODE_DEPTH + 1):
        text = ENCODINGS[encoding](text)
    assert credential_scan.scan(_stdin(body=f"see {text} here")) is not None


def test_encoded_clean_text_within_the_bound_passes():
    text = "plain words"
    for _ in range(3):
        text = _pct(text)
    assert credential_scan.scan(_stdin(body=text)) is None


# ── Values in an explicit credential context ─────────────────────────────────

_CONTEXT_LABELS = ["password", "passphrase", "secret", "token", "api_key", "api key",
                   "private_key", "key", "bearer", "authorization", "connection_string",
                   "connection string", "DB_PASSWORD", "githubToken"]
_SEPARATORS = [": ", "=", " = ", ":\n  "]
_VALUES = {
    "lower_letters": _j("qwer", "tyui", "op"),
    "upper_letters": _j("QWER", "TYUI", "OP"),
    "digits": _j("4815", "1623", "42"),
    "mixed": _j("Qz7v", "Lm2R", "t9x"),
    "symbols": _j("a!b@", "c#d$", "e%f"),
}


@pytest.mark.parametrize("separator", _SEPARATORS, ids=["colon", "equals", "spaced_equals",
                                                        "next_line"])
@pytest.mark.parametrize("label", _CONTEXT_LABELS)
@pytest.mark.parametrize("kind", sorted(_VALUES))
def test_a_value_of_any_class_after_a_credential_label_is_found(label, separator, kind):
    assert credential_scan.scan(f"brief\n{label}{separator}{_VALUES[kind]}\n") is not None


@pytest.mark.parametrize("quote", ['"', "'", "`"])
@pytest.mark.parametrize("label", ["password", "token", "key"])
def test_a_short_quoted_value_after_a_credential_label_is_found(label, quote):
    assert credential_scan.scan(f"{label}: {quote}{_j('ab', 'c')}{quote}") is not None


@pytest.mark.parametrize("label", ["password", "token", "secret", "bearer"])
@pytest.mark.parametrize("kind", ["digits", "mixed"])
def test_an_opaque_value_after_a_credential_word_and_whitespace_is_found(label, kind):
    assert credential_scan.scan(f"the {label} {_VALUES[kind]} is attached") is not None


def test_an_authorization_scheme_value_of_letters_only_is_found():
    assert credential_scan.scan(
        _j("Authorization: Bas", "ic ", _VALUES["lower_letters"])) is not None


@pytest.mark.parametrize("label", ["password", "token", "secret", "api_key", "key"])
@pytest.mark.parametrize("scheme", [_j("Bea", "rer"), _j("Bas", "ic")])
def test_scheme_words_are_values_under_other_credential_labels(label, scheme):
    finding = credential_scan.scan(f"{label}: {scheme}")
    assert finding is not None and finding.rule == "labelled_value"


def test_credential_assignment_value_after_crlf_is_found():
    finding = credential_scan.scan(_j("pass", "word:\r\n  q", "7"))
    assert finding is not None and finding.rule == "labelled_value"


@pytest.mark.parametrize("scheme", [_j("Bea", "rer"), _j("Bas", "ic")])
def test_authorization_scheme_word_alone_is_not_a_value(scheme):
    assert credential_scan.scan(f"Authorization: {scheme}") is None


@pytest.mark.parametrize("entry", [
    _j("machine host.test login deploy pass", "word "),
    _j("default login deploy pass", "word "),
    _j("default pass", "word "),
])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_netrc_password_on_a_later_line_is_found(entry, newline):
    text = entry.replace(" password ", f"{newline}password ") + _j("q", "7")
    finding = credential_scan.scan(text)
    assert finding is not None and finding.rule == "netrc_password"


@pytest.mark.parametrize("placeholder", [
    "redacted", "REDACTED", "none", "null", "example", "required", "your-token-here",
    "GH_TOKEN", "NEOTOMA_BEARER_TOKEN", "${GH_TOKEN}", "$API_KEY", "<your token>",
    "{{ secrets.TOKEN }}", "****", "op://vault/item/field", '""',
])
@pytest.mark.parametrize("label", ["password", "token", "api_key", "key"])
def test_an_allowed_placeholder_after_a_credential_label_is_not_found(label, placeholder):
    assert credential_scan.scan(f"Set {label}: {placeholder} before running.") is None


def test_the_allow_list_is_small_and_named():
    assert len(credential_scan.ALLOWED_PLACEHOLDER_WORDS) <= 20
    assert credential_scan.is_allowed_placeholder("GH_TOKEN")
    assert not credential_scan.is_allowed_placeholder(_VALUES["lower_letters"])
    assert not credential_scan.is_allowed_placeholder(_VALUES["upper_letters"])


@pytest.mark.parametrize("text", [
    "Use idempotency_key: task-abc-2026-12-21 for the write.",
    "Retry the token refresh once on a 401.",
    "the token `test_plan` is the gate identifier",
    "Credential Extraction: see the script",
])
def test_ordinary_prose_around_credential_words_is_not_found(text):
    assert credential_scan.scan(text) is None


@pytest.mark.parametrize("marker", ["<x>", "{a}", "(", "()"])
def test_a_value_with_a_template_or_call_marker_attached_is_still_found(marker):
    assert credential_scan.scan(f"password={_VALUES['mixed']}{marker}") is not None
    assert credential_scan.scan(f"token: {_VALUES['lower_letters']}{marker}") is not None


@pytest.mark.parametrize("text", [
    "the idempotency key update_plan_todos_2026_12_21_run4 is reused",
    "Use idempotency_key: `update-plan-<field>-<YYYY-MM-DD>`.",
    "credential = os.getenv(\"SERVICE_API_TOKEN\")",
    "Turn key: `conversation-{conversation_id}-{turn_id}`",
])
def test_identifiers_templates_and_calls_after_credential_words_are_not_found(text):
    assert credential_scan.scan(text) is None


# ── Explicit credential contexts: two-character minimum ─────────────────────
#
# Each context form rejects one-character values and finds two-character
# values unless they are allow-listed. Values are built from fragments.
_ONE_CHAR, _ONE_DIGIT, _TWO_CHAR, _SHORT_MIXED = "q", "7", _j("q", "7"), _j("a", "B", "3")
CONTEXT_FORMS = {
    "label_colon": "pass" "word: {v}",
    "label_equals": "pass" "word={v}",
    "label_space_netrc": "machine host.test login deploy pass" "word {v}",
    "label_fat_arrow": "'pass" "word' => '{v}'",
    "json_key": '{{"pass' 'word":"{v}"}}',
    "yaml_key": "db:\n  pass" "word: {v}\n",
    "flag_space": "tool --tok" "en {v}",
    "flag_equals": "tool --pass" "word={v}",
    "user_flag": "curl " + "-" + "u deploy:{v} https://example.test",
    "export_statement": "export API_TOK" "EN={v}",
    "environment_line": "API_TOK" "EN={v}",
    "set_statement": "set -x API_TOK" "EN {v}",
    "setenv_statement": "setenv DB_PASS" "WORD {v}",
    "authorization_header": "Author" "ization: Basic {v}",
    "authorization_bearer": "Author" "ization: Bearer {v}",
    "url_userinfo": "https://deploy:{v}@db.example.test/x",
    "connection_string": "Server=db;User Id=app;Pass" "word={v};",
    "connection_string_pwd": "Server=db;Uid=app;Pw" "d={v};",
}
ALLOWED_PLACEHOLDERS = ("redacted", "<redacted>", "[REDACTED]", "${DB_PASS}", "$DB_PASS",
                        "DB_PASSWORD", "***", "example", "placeholder", "null", "none")


@pytest.mark.parametrize("value", [_ONE_CHAR, _ONE_DIGIT, ")", "'", '"'])
@pytest.mark.parametrize("form", sorted(CONTEXT_FORMS))
def test_a_one_character_value_in_an_explicit_credential_context_is_not_found(form, value):
    text = CONTEXT_FORMS[form].format(v=value)
    assert credential_scan.scan(text) is None, (form, value)


@pytest.mark.parametrize("value", [_TWO_CHAR, _SHORT_MIXED])
@pytest.mark.parametrize("form", sorted(CONTEXT_FORMS))
def test_a_two_character_value_in_an_explicit_credential_context_is_found(form, value):
    text = CONTEXT_FORMS[form].format(v=value)
    assert credential_scan.scan(text) is not None, (form, value)


@pytest.mark.parametrize("form", sorted(CONTEXT_FORMS))
def test_a_two_character_allowed_placeholder_is_not_found(form):
    text = CONTEXT_FORMS[form].format(v="$X")
    assert credential_scan.scan(text) is None, form


@pytest.mark.parametrize("form", sorted(CONTEXT_FORMS))
def test_an_allowed_placeholder_in_an_explicit_credential_context_is_not_found(form):
    text = CONTEXT_FORMS[form].format(v="<redacted>")
    assert credential_scan.scan(text) is None, form


@pytest.mark.parametrize("placeholder", ALLOWED_PLACEHOLDERS)
def test_every_named_placeholder_is_allowed(placeholder):
    assert credential_scan.scan(CONTEXT_FORMS["label_colon"].format(v=placeholder)) is None


@pytest.mark.parametrize("mask", ["**", "xx"])
def test_fewer_than_three_mask_characters_are_a_value(mask):
    assert credential_scan.scan(CONTEXT_FORMS["label_colon"].format(v=mask)) is not None


@pytest.mark.parametrize("flag", [_j("--tok", "en"), _j("--pass", "word"),
                                 _j("--api-", "key"), _j("--sec", "ret")])
@pytest.mark.parametrize("value", [_j("-", "ab", "12"), _j("--", "x9"),
                                   _j("--ver", "bose")])
def test_hyphen_led_value_after_a_credential_flag_is_found(flag, value):
    # Even a following option name is the next token in this explicit context.
    finding = credential_scan.scan(f"tool {flag} {value}")
    assert finding is not None and finding.rule == "flag_value"


def test_references_stay_allowed_when_a_hyphen_led_flag_value_is_present():
    references = ("${GH_TOKEN}", "$API_KEY", "{{ secrets.TOKEN }}")
    for reference in references:
        assert credential_scan.scan(f"Set password: {reference} before running.") is None
        assert credential_scan.scan(f"Set password: {reference}.") is None
    for reference in (references[0], references[2]):
        finding = credential_scan.scan(f"Set password: {reference}suffix")
        assert finding is not None and finding.rule == "labelled_value"

    text = " ".join(f"Set password: {reference} before running." for reference in references)
    text += f" tool --token {_j('-', 'Qz7v', 'Lm2R', 't9x')}"
    finding = credential_scan.scan(text)
    assert finding is not None and finding.rule == "flag_value"
    assert finding.offset == text.index("--token")


@pytest.mark.parametrize("flag", [_j("--tok", "en"), _j("--pass", "word"),
                                 _j("--api-", "key"), _j("--sec", "ret")])
def test_named_placeholder_after_a_credential_flag_is_allowed(flag):
    assert credential_scan.scan(f"tool {flag} {_j('red', 'acted')}") is None


@pytest.mark.parametrize("value", [_j("<", ">"),
                                   _j("${", "TOKEN"), _j("your", "-"),
                                   _j("-", "here"), _j("{{", "}}"),
                                   _j("os.", "getenv(")])
def test_incomplete_placeholder_or_punctuation_is_a_credential_value(value):
    finding = credential_scan.scan(f"password={value}")
    assert finding is not None and finding.rule == "labelled_value"


def test_complete_code_call_remains_an_allowed_credential_reference():
    assert credential_scan.scan(_j('credential = os.', 'getenv("SERVICE_API_TOKEN")')) is None


# ── The length threshold applies only to the context-free detector ───────────


def test_a_short_opaque_token_with_no_context_is_not_found():
    assert credential_scan.scan(f"see {_VALUES['mixed']} in the log") is None


def test_the_same_short_token_in_a_context_is_found():
    assert credential_scan.scan(CONTEXT_FORMS["label_colon"].format(v=_VALUES["mixed"])) \
        is not None
