"""Credential containment for the complete input a Fly job is sent.

A Fly job's stdin carries the prompt and whatever task-derived text the
dispatcher put in it (title, body, notes, context). Redaction upstream is
defence in depth; this scan is the control: one pass over the one assembled
string, just before launch, and any hit refuses the launch. Every view of
the text is scanned: as written, decoded to a fixed point (percent escapes,
HTML entities, backslash escapes, embedded base64, base64url and hex), within
a bounded depth.

The rules reuse the credential shapes the repository already detects
elsewhere: ``.gitleaks.toml`` (labelled assignments, AWS keys, private-key
blocks, GitHub tokens, Telegram bot tokens), ``lib/notify/neotoma_sink.py``
(provider prefixes, JSON web tokens, bearer values, URI userinfo) and
``execution/scripts/fly_lens_review.py`` (Fly tokens, authorization labels).

A finding names the rule and an offset, never the matched text.

Explicit credential contexts flag values of two or more characters unless
allow-listed. One-character values are outside this scanner's current scope.

This module sits beside its sole consumer, the Fly launch path in this
directory, because the scan encodes Fly launch policy; ``lib/daemon_runtime``
holds only shared SSE, agent loading and AAuth mechanics.
"""

from __future__ import annotations

import base64
import binascii
import html
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from urllib.parse import unquote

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
)


@dataclass(frozen=True)
class Finding:
    rule: str
    offset: int


def _entropy(value: str) -> float:
    counts = Counter(value)
    total = len(value)
    return -sum(n / total * math.log2(n / total) for n in counts.values())


# ── Values in an explicit credential context ─────────────────────────────────
#
# After a credential label and a ``:`` or ``=`` the next token is a value, and
# a value of at least MIN_EXPLICIT_VALUE_LEN characters is a hit unless it is
# on this allow list. The same floor applies to every explicit-context matcher.
MIN_EXPLICIT_VALUE_LEN = 2
ALLOWED_PLACEHOLDER_WORDS = frozenset({
    "redacted", "none", "null", "nil", "undefined", "example", "placeholder",
    "required", "optional", "unset", "empty", "missing", "true", "false", "n/a",
    "your-token-here",
})
_ALLOWED_PLACEHOLDER_FORMS = (
    re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?:\\?\|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)*"),  # NAME(s)
    re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})"),  # $NAME / ${NAME}
    re.compile(r"<[^<>]+>"),                                 # <your token>
    re.compile(r"\[[A-Za-z _-]+\]"),                         # [REDACTED]
    re.compile(r"\{\{[^{}]+\}\}"),                          # {{ template }}
    re.compile(r"\*{3,}|x{3,}|X{3,}|•{3,}|#{3,}|\.{3,}|…"),  # a mask: three or more
    re.compile(r"op://\S+"),                                # a secret-store reference
    # A template: lower-case words joined by separators, around {name} or <slot>.
    re.compile(r"(?:(?:[a-z]+[-_.:/])*(?:\{[A-Za-z_][\w.]*\}|<[^<>]+>)[-_.:/]?)+(?:[a-z]+)?"),
    re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ][\d:.]+Z?)?"),        # a date
    re.compile(r"[a-z]+(?:[_.][a-z]+)+\([^()\n]*\)"),       # a code call: os.getenv("TOKEN")
    re.compile(r"(?i)your[-_][a-z_-]+|[a-z_-]+[-_]here"),    # an example placeholder
)
# Words that open an explicit credential context. Each starts a word, or
# follows ``_``, ``-`` or a lower-to-upper case change (``db_password``,
# ``githubToken``); the bare word ``key`` only starts a word of its own, so
# ``idempotency_key`` and ``Object.keys`` are not contexts.
_WORD_START = r"(?:(?<![A-Za-z0-9])|(?<=[_-])|(?-i:(?<=[a-z])(?=[A-Z])))"
_CONTEXT_WORDS = (
    rf"{_WORD_START}(?:secret|password|passwd|passphrase|token|credential|api[_-]?key|"
    r"private[_ -]?key|access[_-]?key|client[_-]?secret|authorization|"
    r"connection[_ -]?string|mnemonic|nonce|jwk|bearer|pwd|pat(?![A-Za-z]))"
    r"|(?<![A-Za-z0-9_-])key")
_ASSIGNED = re.compile(
    rf"(?i)(?P<label>(?:{_CONTEXT_WORDS})[A-Za-z0-9_-]*)[\"'`]?[ \t]*(?:=>|:=|[:=])[ \t]*(?:\r?\n[ \t]*)?"
    r"(?:(?P<q>[\"'`])(?P<quoted>[^\"'`\n]*)(?P=q)|"
    r"(?P<value>(?:\$\{[^{}\s]+\}|\{\{[^{}\n]+\}\})[^\s\"'`,;\]]*|"
    r"<[^<>\n]*>|\[[^\[\]\n]*\]|"
    r"[a-z]+(?:[_.][a-z]+)+\([^()\n]*\)|[^\s\"'`,;}\]]+))")
# The value after an Authorization scheme word.
_SCHEME_WORDS = frozenset({
    "basic", "bearer", "token", "flyv1", "digest", "negotiate", "ntlm", "hoba", "mutual",
    "apikey"})
_SCHEME = re.compile(
    r"(?i)authorization[\"'`]?\s*[:=]\s*[\"'`]?"
    rf"(?:{'|'.join(sorted(_SCHEME_WORDS))})"
    r"(?:\s|%20|\+)+(?P<value>[^\s\"'`,;]+)")
# Whitespace-separated explicit contexts: a command-line flag (``--token V``,
# ``--password=V``, ``-u user:V``), a shell ``export``/``set``/``setenv``
# statement, and a netrc ``password V`` entry. The next token is a hit
# when it has at least MIN_EXPLICIT_VALUE_LEN characters and is not allowed.
_FLAG = re.compile(
    rf"(?i)(?<![A-Za-z0-9_-])--?(?P<label>[A-Za-z0-9_-]*?(?:{_CONTEXT_WORDS})[A-Za-z0-9_-]*)"
    r"(?:[ \t]+|=)[\"'`]?(?P<value>[^\s\"'`]+)")
_USER_FLAG = re.compile(
    r"(?<![A-Za-z0-9_-])(?:-u|--user)(?:[ \t]+|=)[\"'`]?[^\s\"'`:]*:(?P<value>[^\s\"'`]+)")
_SET_STATEMENT = re.compile(
    r"(?im)(?:^|[;&|(]|\b(?:then|do)\b)[ \t]*(?:export|set|setx|setenv|declare|readonly|local)"
    r"(?:[ \t]+-{1,2}[A-Za-z]+)*[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]+[\"'`]?(?P<value>[^\s\"'`]+)")
_NETRC = re.compile(
    r"(?i)\b(?:(?:machine|login|account)\s+\S+|default)\s+"
    r"(?:(?:login|account)\s+\S+\s+)*(?:password|passwd)\s+(?P<value>\S+)")
# URL userinfo: the password part of ``scheme://user:password@host``.
_USERINFO = re.compile(r"(?<=://)[^/\s:@]*:(?P<value>[^/\s@]+)@")
# A credential word and whitespace inside running prose is not an explicit
# context (prose follows these words): there the context-free opaque-token
# detector judges the token, with its length and shape threshold.
# The bare words ``key`` and ``pat`` open an assignment context only.
_SPACED_WORDS = (
    rf"{_WORD_START}(?:secret|password|passwd|passphrase|token|credential|api[_-]?key|"
    r"private[_ -]?key|access[_-]?key|client[_-]?secret|authorization|"
    r"connection[_ -]?string|mnemonic|bearer)")
_SPACED = re.compile(
    rf"(?i)(?:{_SPACED_WORDS})s?[ \t]+[\"'`]?(?P<value>[^\s\"'`,;]+)")
_ENV_LINE = re.compile(
    r"(?m)^[ \t]*(?:export[ \t]+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)=(?P<value><[^<>\n]*>|[^\s]*)")
_SECRET_NAME = re.compile(
    r"(TOKEN|SECRET|BEARER|PASSWORD|PASSWD|PASSPHRASE|API_?KEY|_PAT$|^PAT$|PRIVATE_?KEY|"
    r"CREDENTIAL|JWK|MNEMONIC|CONNECTION_?STRING)", re.I)
_NON_SECRET_NAME_SUFFIXES = ("_PATH", "_DIR", "_HOME", "_FILE", "_URL", "_SUB", "_ISS", "_NAME", "_ID",
                             "_AT", "_KIND", "_TYPE", "_COUNT", "_STATUS")
_NEAR_WORD = re.compile(
    r"(?i)(?:secret|password|passwd|token|credential|key|bearer|auth)"
    r"[\s\"'`:=(]{1,6}(?P<value>[A-Za-z0-9+/=_-]{20,})")
_ENTROPY_THRESHOLD = 4.0  # bits per character; no hex string can exceed it
_EDGE = ".,;:()[]{}!?*~"


def is_allowed_placeholder(value: str) -> bool:
    """True only for a token on the explicit allow list above."""
    value = value.strip()
    if value.lower() in ALLOWED_PLACEHOLDER_WORDS:
        return True
    return any(form.fullmatch(value) for form in _ALLOWED_PLACEHOLDER_FORMS)


def _assigned_value_is_hit(value: str, quoted: bool) -> bool:
    """A value in an explicit context is a hit at the minimum length unless allowed."""
    if len(value) < MIN_EXPLICIT_VALUE_LEN or is_allowed_placeholder(value):
        return False
    if not quoted:
        # Check each punctuation boundary so closing braces in a reference are
        # preserved. Punctuation alone is still a value.
        while value and value[-1] in _EDGE:
            value = value[:-1]
            if is_allowed_placeholder(value):
                return False
    return True


def _non_secret_label(label: str) -> bool:
    return label.upper().replace("-", "_").endswith(_NON_SECRET_NAME_SUFFIXES)


_TOKEN_CHARS = re.compile(r"[A-Za-z0-9+/=_.~-]+")


def _spaced_value_is_hit(value: str) -> bool:
    value = value.strip(_EDGE)
    if len(value) < 8 or is_allowed_placeholder(value) or not _TOKEN_CHARS.fullmatch(value):
        return False
    return (any(c.isdigit() for c in value)
            or (any(c.islower() for c in value) and any(c.isupper() for c in value[1:])))


# ── Decoded views ────────────────────────────────────────────────────────────

MAX_DECODE_DEPTH = 8
_UNICODE_ESCAPE = re.compile(r"\\+u([0-9a-fA-F]{4})")
_BYTE_ESCAPE = re.compile(r"\\+x([0-9a-fA-F]{2})")
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/_-]{12,}={0,2}")
_HEX_RUN = re.compile(r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{2}){6,}(?![0-9a-fA-F])")


def _decode_round(text: str) -> str:
    """One round of every text-level decoding: percent escapes, HTML entities,
    backslash-u and backslash-x escapes, then compatibility forms folded."""
    text = unquote(text)
    text = html.unescape(text)
    text = _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = _BYTE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)
    return unicodedata.normalize("NFKC", text)


def _printable(raw: bytes) -> str | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text or not all(c.isprintable() or c in "\n\r\t" for c in text):
        return None
    return text


def _embedded_decodings(text: str) -> list[str]:
    """Base64, base64url and hex runs in *text* that decode to readable text."""
    out = []
    for match in _BASE64_RUN.finditer(text):
        run = match.group(0).rstrip("=")
        padded = run + "=" * (-len(run) % 4)
        for alt in ((b"-_", b"+/"),) if ("-" in run or "_" in run) else ((None, None),):
            try:
                raw = base64.b64decode(padded, altchars=alt[0], validate=False) if alt[0] \
                    else base64.b64decode(padded, validate=True)
            except (binascii.Error, ValueError):
                continue
            decoded = _printable(raw)
            if decoded is not None:
                out.append(decoded)
    for match in _HEX_RUN.finditer(text):
        decoded = _printable(bytes.fromhex(match.group(0)))
        if decoded is not None:
            out.append(decoded)
    return out


def _views(text: str) -> tuple[list[str], bool]:
    """Every view of *text* to scan: as written, after each decoding round up
    to a fixed point, and every embedded base64/hex run decoded the same way.

    The second value is True when the depth bound was reached while the text
    was still changing: what cannot be decoded to the end cannot be shown clean.
    """
    views: list[str] = []
    seen: set[str] = set()
    pending = [(text, 0)]
    exceeded = False
    while pending:
        current, depth = pending.pop()
        while True:
            if current not in seen:
                seen.add(current)
                views.append(current)
                embedded = _embedded_decodings(current)
                if depth < MAX_DECODE_DEPTH:
                    pending.extend((d, depth + 1) for d in embedded)
                elif embedded:
                    exceeded = True
            if depth >= MAX_DECODE_DEPTH:
                if _decode_round(current) != current:
                    exceeded = True
                break
            decoded = _decode_round(current)
            if decoded == current:
                break
            current, depth = decoded, depth + 1
    return views, exceeded


# ── Scanning ─────────────────────────────────────────────────────────────────

def _scan_view(text: str) -> Finding | None:
    for name, pattern in _SHAPE_RULES:
        match = pattern.search(text)
        if match:
            return Finding(name, match.start())
    for match in _USERINFO.finditer(text):
        if _assigned_value_is_hit(match.group("value"), False):
            return Finding("uri_userinfo", match.start())
    for match in _ASSIGNED.finditer(text):
        if _non_secret_label(match.group("label")):
            continue
        quoted = match.group("q") is not None
        value = match.group("quoted") if quoted else match.group("value")
        if not quoted and match.group("label").lower() == "authorization" and value.lower() in _SCHEME_WORDS:
            continue  # an Authorization scheme word: the scheme rule judges its value
        if _assigned_value_is_hit(value, quoted):
            return Finding("labelled_value", match.start())
    for match in _SCHEME.finditer(text):
        if _assigned_value_is_hit(match.group("value"), False):
            return Finding("authorization_value", match.start())
    for match in _FLAG.finditer(text):
        value = match.group("value")
        if (not _non_secret_label(match.group("label"))
                and _assigned_value_is_hit(value, False)):
            return Finding("flag_value", match.start())
    for match in _USER_FLAG.finditer(text):
        if _assigned_value_is_hit(match.group("value"), False):
            return Finding("flag_value", match.start())
    for match in _SET_STATEMENT.finditer(text):
        name = match.group("name")
        if (_SECRET_NAME.search(name) and not _non_secret_label(name)
                and _assigned_value_is_hit(match.group("value"), False)):
            return Finding("secret_set_statement", match.start())
    for match in _NETRC.finditer(text):
        if _assigned_value_is_hit(match.group("value"), False):
            return Finding("netrc_password", match.start())
    for match in _SPACED.finditer(text):
        if _spaced_value_is_hit(match.group("value")):
            return Finding("value_after_credential_word", match.start())
    for match in _ENV_LINE.finditer(text):
        name = match.group("name").upper()
        value = match.group("value").strip("\"'")
        if (_SECRET_NAME.search(name) and not name.endswith(_NON_SECRET_NAME_SUFFIXES)
                and _assigned_value_is_hit(value, False)):
            return Finding("secret_environment_line", match.start())
    for match in _NEAR_WORD.finditer(text):
        value = match.group("value")
        if (_entropy(value) > _ENTROPY_THRESHOLD and any(c.isdigit() for c in value)
                and not re.fullmatch(r"[a-z0-9_]+", value)):
            return Finding("high_entropy_near_credential_word", match.start("value"))
    return None


def scan(payload: bytes | str) -> Finding | None:
    """The first credential found in *payload*, or None when it is clean.

    Undecodable bytes are a finding, and so is text still changing when the
    decoding depth bound is reached: what cannot be read cannot be shown clean.
    """
    if isinstance(payload, bytes):
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            return Finding("undecodable_input", exc.start)
    else:
        text = payload
    views, exceeded = _views(text)
    for view in views:
        finding = _scan_view(view)
        if finding is not None:
            return finding
    if exceeded:
        return Finding("decoding_depth_exceeded", 0)
    return None
