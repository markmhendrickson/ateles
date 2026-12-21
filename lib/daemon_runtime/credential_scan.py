"""Credential containment for the complete input a Fly job is sent.

A Fly job's stdin carries the prompt and whatever task-derived text the
dispatcher put in it (title, body, notes, context). Redaction upstream is
defence in depth; this scan is the control: one pass over the one assembled
string, just before launch, and any hit refuses the launch.

The rules reuse the credential shapes the repository already detects
elsewhere: ``.gitleaks.toml`` (labelled assignments, AWS keys, private-key
blocks, GitHub tokens, Telegram bot tokens), ``lib/notify/neotoma_sink.py``
(provider prefixes, JSON web tokens, bearer values, URI userinfo) and
``execution/scripts/fly_lens_review.py`` (Fly tokens, authorization labels).

A finding names the rule and an offset, never the matched text.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from urllib.parse import unquote

_VALUE = r"[A-Za-z0-9._~+/=%!@#$^&*\-]"

# Rules whose match alone is a credential.
_SHAPE_RULES: tuple[tuple[str, re.Pattern], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("provider_secret_key", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}")),
    ("slack_token", re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("fly_token", re.compile(r"\b(?:FlyV1\s+)?fm[12][a-z]?_[A-Za-z0-9+/=_-]{16,}")),
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("json_web_token", re.compile(
        r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}")),
    ("uri_userinfo", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+@")),
)

# A credential word, then a separator, then a value; the value is judged below.
_LABEL_WORDS = (r"secret|password|passwd|passphrase|token|credential|api[_-]?key|"
                r"private[_-]?key|access[_-]?key|client[_-]?secret|authorization|"
                r"mnemonic|nonce|jwk|_pat(?![A-Za-z])")
_LABELLED = re.compile(
    rf"(?i)(?P<label>(?:{_LABEL_WORDS})[A-Za-z0-9_-]*)[\"']?\s*[:=]\s*[\"']?"
    r"(?P<value>[^\s\"',;}]+)")
_SCHEME_VALUE = re.compile(
    rf"(?i)\b(?:bearer|basic|flyv1)(?:\s|%20|\+)+(?P<value>{_VALUE}{{8,}})")
# NAME=value at the start of a line, for a name that reads as a secret
# (the same names skill_runner redacts from a child's environment).
_ENV_LINE = re.compile(
    r"(?m)^[ \t]*(?:export[ \t]+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)=(?P<value>[^\s]+)")
_SECRET_NAME = re.compile(
    r"(TOKEN|SECRET|BEARER|PASSWORD|PASSWD|API_?KEY|_PAT$|^PAT$|PRIVATE_?KEY|CREDENTIAL|JWK|MNEMONIC)",
    re.I)
_NON_SECRET_NAME_SUFFIXES = ("_PATH", "_DIR", "_HOME", "_FILE", "_URL", "_SUB", "_ISS", "_NAME", "_ID")
# A long opaque run right after a credential word (only spacing, quoting or a
# separator between them).
_NEAR_WORD = re.compile(
    r"(?i)(?:secret|password|passwd|token|credential|key|bearer|auth)"
    r"[\s\"'`:=(]{1,6}(?P<value>[A-Za-z0-9+/=_-]{20,})")
_ENTROPY_THRESHOLD = 4.0  # bits per character; no hex string can exceed it

_PLACEHOLDER = re.compile(r"^(?:<[^>]*>?|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\{\{.*\}\}|\*+|x+|\.\.\.+)$",
                          re.I)
# Example values and secret-store references (``op://vault/item``), not secrets.
_EXAMPLE_VALUE = re.compile(r"(?i)^(?:your|my|example|sample|placeholder)[_-]|[_-]here$|^op://")


@dataclass(frozen=True)
class Finding:
    rule: str
    offset: int


def _entropy(value: str) -> float:
    counts = Counter(value)
    total = len(value)
    return -sum(n / total * math.log2(n / total) for n in counts.values())


def _looks_like_name(value: str) -> bool:
    """An identifier, a call or a placeholder: text that names a value, not a value.

    ``GH_TOKEN``, ``aauth_sub``, ``read_token()``, ``token[1:-1]``,
    ``your-token-here``.
    """
    if _PLACEHOLDER.match(value) or _EXAMPLE_VALUE.search(value):
        return True
    if re.match(r"[A-Za-z_][\w.]*[(\[]", value):
        return True
    if re.fullmatch(r"[a-z]+(?:[_.-][a-z]+)+", value):  # snake, kebab or dotted words
        return True
    return "_" in value and bool(re.fullmatch(r"[A-Z][A-Z0-9_|\\]*", value))


def _value_shaped(value: str) -> bool:
    """A value of any secret shape: eight or more characters that do not name
    a value and are not a single plain word (a digit, a symbol or mixed case)."""
    if _looks_like_name(value):
        return False
    value = value.strip("\"'`.,;)(*")
    if len(value) < 8 or _looks_like_name(value):
        return False
    return not (value.isalpha() and (value.islower() or value.isupper()))


def _views(text: str) -> list[str]:
    """The text as written, and once escapes are decoded and compatibility forms folded."""
    folded = unicodedata.normalize("NFKC", unquote(text))
    return [text] if folded == text else [text, folded]


def _scan_view(text: str) -> Finding | None:
    for name, pattern in _SHAPE_RULES:
        match = pattern.search(text)
        if match:
            return Finding(name, match.start())
    for match in _LABELLED.finditer(text):
        if match.group("label").upper().endswith(_NON_SECRET_NAME_SUFFIXES):
            continue
        if _value_shaped(match.group("value")):
            return Finding("labelled_value", match.start())
    for match in _SCHEME_VALUE.finditer(text):
        value = match.group("value")
        if _value_shaped(value) and any(c.isdigit() for c in value):
            return Finding("authorization_value", match.start())
    for match in _ENV_LINE.finditer(text):
        name = match.group("name").upper()
        value = match.group("value").strip("\"'")
        if (_SECRET_NAME.search(name) and not name.endswith(_NON_SECRET_NAME_SUFFIXES)
                and value and not _looks_like_name(value)):
            return Finding("secret_environment_line", match.start())
    for match in _NEAR_WORD.finditer(text):
        value = match.group("value")
        if (_entropy(value) > _ENTROPY_THRESHOLD and any(c.isdigit() for c in value)
                and not re.fullmatch(r"[a-z0-9_]+", value)):
            return Finding("high_entropy_near_credential_word", match.start("value"))
    return None


def scan(payload: bytes | str) -> Finding | None:
    """The first credential found in *payload*, or None when it is clean.

    Undecodable bytes are a finding: what cannot be read cannot be shown clean.
    """
    if isinstance(payload, bytes):
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            return Finding("undecodable_input", exc.start)
    else:
        text = payload
    for view in _views(text):
        finding = _scan_view(view)
        if finding is not None:
            return finding
    return None
