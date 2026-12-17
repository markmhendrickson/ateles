#!/usr/bin/env python3
"""Count what redaction would find in agent session transcripts; write nothing.

Stage 0 of session capture, in counts-only form. Reads Claude, Cursor or Codex
JSONL transcripts (Codex also as ``.jsonl.zst``), streaming line by line, and
runs redaction and its independent check in memory only, to count. It writes
nothing to disk at all: no redacted copy, no report file, no folder, no
temporary file. It uploads nothing and never changes the original file. The
counts report is printed as JSON on standard output: counts and session ids,
no matched text and no transcript paths.

Two independent passes run over every string in every line:

* pass one replaces each pattern hit with ``[REDACTED:<kind>:<8 hex>]`` in
  memory and counts it by kind;
* pass two strips the markers, then looks again with pass one's patterns and
  with a high-entropy check. Any hit there quarantines the WHOLE session, and
  the report names only the session id and kind.

Under a secret-like name (a name holding KEY, TOKEN, SECRET, PASSWORD, ...
anywhere) any non-empty value counts as a secret whatever its length, string
or number, both in structured data (each such value inside a list or object
stored there too) and in ``NAME=value`` text; booleans and null do not.

Nothing is exempt by default. Each exemption is one row of an explicit list
naming the harness the file comes from, the record type (and block type)
the harness writes, the field, and the shape the whole value must have:

* ``USAGE_COUNTS``: a token count the harness writes in its usage block
  (Claude's ``message.usage`` on an assistant record, Codex's
  ``payload.info.total_token_usage`` on a ``token_count`` event) is not
  counted as a secret, when it is a non-negative integer. A usage-shaped
  object anywhere else, under any other name, is judged as before.
* ``STRUCTURAL_IDS``: an id the harness writes skips pass two's
  high-entropy check; pass one's patterns still run on it. Claude: an
  assistant's ``requestId``, message ``id`` and the ``id`` of a
  ``tool_use``, ``server_tool_use`` or ``mcp_tool_use`` block; a user
  record's ``tool_result`` ``tool_use_id`` and ``sourceToolUseID``; a
  ``progress`` record's ``toolUseID``; an ``attachment``'s ``toolUseID``,
  ``requestId``, ``shell.toolUseId`` and ``toolInputCopies[].id`` (at the
  record's top level or inside its ``attachment`` object); a
  ``data-flow-records`` entry's ``tool_use_id``, ``response_id`` and each
  id in ``listed``; a ``bridge-session``'s ``bridgeSessionId``; an
  ``api-request-blob``'s tool block ``id`` and tool result ``tool_use_id``
  in ``message.content``; an ``api-request``'s
  ``thread.previous_message_id``. Codex: a ``session_meta``'s
  ``creator_user_id`` (``user-`` or ``user_``), a ``reasoning`` item's
  ``id``, the ``call_id`` of a tool call or its output, in a
  ``response_item`` or in a ``replacement_history`` or
  ``guardian_history`` list under a payload, and an ``event_msg``'s
  ``payload.item.id`` of the ``call_`` shape. A row may instead name an
  object whose KEYS are ids (Claude's ``wireToolInputs``, keyed by
  tool_use id): only a key of that shape is exempt there, and the values
  under it are judged as before.

Some fields are provider-opaque or binary and are never kept: before pass
one, their value is replaced with a fixed placeholder and counted as
``omitted``, and the placeholder is not checked for entropy. A value is
omitted only when both its place and its shape show it is one; the same
name anywhere else, inside tool input or output, or in text, is judged as
before. Claude, in the blocks of ``message.content`` only: a ``thinking``
or ``redacted_thinking`` block's ``signature`` in an assistant or
api-request-blob record, when it is a long unbroken base64 string; an
``image`` or ``document`` block's ``source.data`` in an assistant, user or
api-request-blob record, when ``source.type`` is ``base64`` and the data
decodes to an image (PNG, JPEG, GIF, WebP) or PDF header respectively.
Codex, on a ``response_item`` payload or an item in a history list under
it: a ``reasoning`` or ``compaction`` item's ``encrypted_content``, when it
is a long unbroken base64 or base64url string, and a ``message`` item's
``input_image`` ``image_url``, when it is a ``data:image/...;base64,`` URL
whose payload decodes to an image header. The credential-read check runs
on the original line first.

A session is also quarantined when one of its tool calls names a credential
file (the list is read from ``.claude/hooks/credential_read_guard.py``, never
copied, and each path is judged in every alias form the guard judges: ``~``
and ``$VAR`` expanded, normalized, links followed, and relative to the
recorded working directory or a ``cd``/``pushd`` target), when a line that is
not valid JSON names a credential path anywhere, or when it cannot be parsed
at all. Like the guard it mirrors, this matcher is a best-effort tripwire,
not a boundary: since nothing is written or published, a credential path it
misses changes only a count.

Safety properties, each held by a test:

* nothing printed contains transcript text or a transcript path; errors are
  reported by exception type only;
* nothing is written: a run leaves the filesystem unchanged;
* files are streamed line by line, so memory stays bounded for any file size;
* ``main`` refuses to run when a network module is already imported, and this
  module imports none.

Seed phrases use the generic rule (a run of twelve or more lowercase words
right after "seed", "mnemonic" or "recovery phrase") rather than an embedded
word list: a subset of the 2048-word list misses phrases using the other
words, and the whole list is a large copy to keep in step.
"""

from __future__ import annotations

import argparse
import ast
import base64
import binascii
import hashlib
import io
import json
import math
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import time
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CREDENTIAL_GUARD = REPO_ROOT / ".claude" / "hooks" / "credential_read_guard.py"
CREDENTIAL_TEMPLATES = REPO_ROOT / "lib" / "credential_templates.py"

# A line longer than this is not parsed: the session is quarantined instead,
# so one runaway line cannot take memory with it.
MAX_LINE_BYTES = 32 * 1024 * 1024
READ_CHUNK = 1024 * 1024

NETWORK_MODULES = (
    "socket",
    "ssl",
    "http",
    "http.client",
    "urllib.request",
    "requests",
    "httpx",
)


class RedactorError(Exception):
    """A refusal the caller should see; its message never holds transcript text."""


# ---------------------------------------------------------------------------
# Credential paths, read from their single source without executing it: the
# guard module imports network code, which this tool must never load.
# ---------------------------------------------------------------------------


def _literal_assignment(path: Path, name: str):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        for target in targets:
            if isinstance(target, ast.Name) and target.id == name:
                return ast.literal_eval(node.value)
    raise RedactorError(f"{name} not found in {path.name}")


def load_credential_globs(path: Path = CREDENTIAL_GUARD) -> tuple[str, ...]:
    """The guard's CREDENTIAL_PATH_GLOBS. Fails closed: no list, no run."""
    try:
        globs = _literal_assignment(path, "CREDENTIAL_PATH_GLOBS")
    except (OSError, SyntaxError, ValueError) as exc:
        raise RedactorError(
            f"credential path list unreadable ({type(exc).__name__})"
        ) from None
    # Only a list or tuple: a bare string would iterate as one-character
    # globs, and a set or mapping is not the guard's shape either.
    if (
        not isinstance(globs, (list, tuple))
        or not globs
        or not all(isinstance(g, str) and g for g in globs)
    ):
        raise RedactorError("credential path list is empty or malformed")
    return tuple(globs)


def load_template_suffixes(path: Path = CREDENTIAL_TEMPLATES) -> tuple[str, ...]:
    """Placeholder-template suffixes; on any failure none, the restrictive branch."""
    try:
        suffixes = _literal_assignment(path, "PLACEHOLDER_TEMPLATE_SUFFIXES")
    except Exception:  # noqa: BLE001 - fail closed, like the guard itself
        return ()
    # Each suffix exempts a path, so any doubt about the shape exempts none:
    # a bare string would iterate as one-character suffixes, and a lone "."
    # would exempt every path that ends in a dot.
    if not isinstance(suffixes, (list, tuple)) or not all(
        isinstance(s, str) and len(s) > 1 and s.startswith(".") for s in suffixes
    ):
        return ()
    return tuple(suffixes)


# ---------------------------------------------------------------------------
# Pass one: pattern scrubbing.
# ---------------------------------------------------------------------------

MARKER_RE = re.compile(r"\[REDACTED:[a-z_]+:[0-9a-f]{8}\]")
_NOT_MARKER = r"(?!\[REDACTED:)"
_SECRET_WORDS = r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|MNEMONIC|SEED)"
# An unquoted value that is only a boolean or null is not a secret.
_UNQUOTED = r"[^\s\"',;}{)]"
_NOT_LITERAL = r"(?!(?i:true|false|null|none)(?!" + _UNQUOTED + r"))"


@dataclass(frozen=True)
class Detector:
    kind: str
    pattern: re.Pattern
    group: int = 0
    check: object = None
    # Shorter values are not counted. A secret-like name makes any non-empty
    # value a secret, so that pattern takes one character.
    min_len: int = 4


def _luhn_ok(text: str) -> bool:
    digits = [int(c) for c in text if c.isdigit()]
    # Card networks issue from 2-6; a leading 1 is most often a timestamp.
    if (
        not 13 <= len(digits) <= 19
        or len(set(digits)) == 1
        or digits[0] not in (2, 3, 4, 5, 6)
    ):
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _iban_ok(text: str) -> bool:
    compact = re.sub(r"\s", "", text).upper()
    if not 15 <= len(compact) <= 34:
        return False
    moved = compact[4:] + compact[:4]
    try:
        number = int("".join(str(int(c, 36)) for c in moved))
    except ValueError:
        return False
    return number % 97 == 1


def _base58_mixed(text: str) -> bool:
    return (
        any(c.isdigit() for c in text)
        and any(c.isupper() for c in text)
        and any(c.islower() for c in text)
    )


DETECTORS: tuple[Detector, ...] = (
    Detector(
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
            re.DOTALL,
        ),
    ),
    Detector(
        "url_credentials",
        re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]{1,20}://([^\s/@:\"'<>]+:[^\s/@\"'<>]+)@"),
        1,
    ),
    Detector(
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ),
    Detector(
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_-]{20,}|github_pat_[A-Za-z0-9_-]{20,})"),
    ),
    Detector(
        "cloud_key",
        re.compile(
            r"\b(?:(?:AKIA|ASIA|AGPA|AIDA|AROA)[A-Z0-9-]{16,}|AIza[0-9A-Za-z_-]{30,})"
        ),
    ),
    Detector(
        "slack_token",
        re.compile(
            r"\b(?:xox[abposr]-[A-Za-z0-9-]{10,}|hooks\.slack\.com/services/[A-Za-z0-9_/-]{10,})"
        ),
    ),
    Detector(
        "stripe_key",
        re.compile(r"\b(?:sk|pk|rk|whsec)_(?:live|test)_[A-Za-z0-9_-]{12,}"),
    ),
    Detector("ai_api_key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}")),
    Detector(
        "auth_header",
        re.compile(
            r"(?i)\b(?:proxy-)?authorization\b[\"']?\s*[:=]\s*[\"']?"
            r"(?:(?:bearer|basic|token|digest|bot)\s+)?("
            + _NOT_MARKER
            + r"[^\s\"',;]{8,})"
        ),
        1,
    ),
    Detector(
        "cookie_header",
        re.compile(
            r"(?i)\b(?:set-)?cookie\b[\"']?\s*:\s*("
            + _NOT_MARKER
            + r"[^\s\"'][^\r\n\"']*)"
        ),
        1,
    ),
    Detector(
        "bearer_token",
        re.compile(r"(?i)\bbearer\s+(" + _NOT_MARKER + r"[A-Za-z0-9._~+/=-]{16,})"),
        1,
    ),
    # Before the secret-name pattern, which would otherwise take the first
    # word after "seed:" as a value and leave too few words for this one.
    Detector(
        "seed_phrase",
        re.compile(
            r"(?i)\b(?:seed|mnemonic|recovery)\b[^\n]{0,40}?[:=\"'\s]\s*((?-i:[a-z]{3,8})\b(?:[ ,]+(?-i:[a-z]{3,8})\b){11,})"
        ),
        1,
    ),
    Detector(
        "env_secret",
        re.compile(
            # A name of any length holding a secret word anywhere, so
            # run-together and camel-case names ("APIKEY", "apiKey") count;
            # so do "monkey" and "keyboard", the accepted over-redaction.
            # Starts only at a secret word: starting at every name was the
            # slowest pattern by far. The rest of the name is taken
            # possessively and stops at the next secret word, so the match
            # starts at the LAST one and no character is scanned twice, which
            # keeps a long name full of secret words linear. Any non-empty
            # value counts, however short; an unquoted true, false or null
            # does not.
            r"(?i)" + _SECRET_WORDS + r"(?:(?!" + _SECRET_WORDS + r")[A-Za-z0-9_.-])*+"
            r"[\"']?\s*[:=]\s*(?:\"("
            + _NOT_MARKER
            + r"[^\"\r\n]+)\"|'("
            + _NOT_MARKER
            + r"[^'\r\n]+)'"
            r"|(" + _NOT_MARKER + _NOT_LITERAL + _UNQUOTED + r"+))"
        ),
        -1,
        min_len=1,
    ),
    Detector(
        "iban",
        re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b"),
        0,
        _iban_ok,
    ),
    Detector(
        "card_number",
        re.compile(r"(?<![\d.])\d(?:[ -]?\d){12,18}(?![\d.])"),
        0,
        _luhn_ok,
    ),
    Detector(
        "crypto_address",
        re.compile(
            r"\b(?:bc1[ac-hj-np-z02-9]{25,87}|0x[a-fA-F0-9]{40}|[13][a-km-zA-HJ-NP-Z1-9]{25,34})\b"
        ),
        0,
        lambda t: t[0] not in "13" or _base58_mixed(t),
    ),
)

# Lowercase substrings, one of which every match of that kind contains. A
# string holding none of them skips the pattern: a speed filter only, since a
# skipped pattern could not have matched. Kinds without hints always run.
HINTS: dict[str, tuple[str, ...]] = {
    "private_key": ("private key",),
    "url_credentials": ("://",),
    "jwt": ("eyj",),
    "github_token": ("gh", "github_pat"),
    "cloud_key": ("akia", "asia", "agpa", "aida", "aroa", "aiza"),
    "slack_token": ("xox", "hooks.slack"),
    "stripe_key": ("_live_", "_test_"),
    "ai_api_key": ("sk-",),
    "auth_header": ("authorization",),
    "cookie_header": ("cookie",),
    "bearer_token": ("bearer",),
    "env_secret": ("key", "token", "secret", "pass", "mnemonic", "seed"),
    "seed_phrase": ("seed", "mnemonic", "recovery"),
}


def _detectors_for(text: str):
    lowered = text.lower()
    for detector in DETECTORS:
        hints = HINTS.get(detector.kind)
        if hints is None or any(h in lowered for h in hints):
            yield detector


def marker(kind: str, value: str) -> str:
    return f"[REDACTED:{kind}:{hashlib.sha256(value.encode('utf-8', 'surrogatepass')).hexdigest()[:8]}]"


def _value_span(detector: Detector, match: re.Match) -> tuple[int, int] | None:
    if detector.group == -1:  # the first alternative group that matched
        for i in range(1, (match.re.groups or 0) + 1):
            if match.group(i) is not None:
                return match.span(i)
        return None
    if match.group(detector.group) is None:
        return None
    return match.span(detector.group)


def _hits(detector: Detector, text: str):
    """(start, end) of each value ``detector`` finds, outside existing markers.

    A value that begins inside a marker is clipped to start after it, so a
    marker never becomes, or hides, a value: ``[REDACTED:x_token:1a2b3c4d]``
    reads as a name and a value to the secret-assignment pattern otherwise.
    """
    markers = (
        [m.span() for m in MARKER_RE.finditer(text)] if "[REDACTED:" in text else []
    )
    starts = [m[0] for m in markers]
    for match in detector.pattern.finditer(text):
        span = _value_span(detector, match)
        if span is None:
            continue
        start, end = span
        if markers:
            k = bisect_right(starts, match.start()) - 1
            if k >= 0 and match.start() < markers[k][1]:
                continue  # the match begins inside a marker: marker text, not a value
            i = bisect_right(starts, start) - 1
            if i >= 0 and start < markers[i][1]:
                start = markers[i][1]
            j = bisect_right(starts, end - 1) - 1
            if j >= 0 and end <= markers[j][1] and markers[j][0] < end:
                end = markers[j][0]
        if end - start < detector.min_len:
            continue
        if detector.check is not None and not detector.check(text[start:end]):
            continue
        yield start, end


def redact_text(text: str, counts: Counter | None = None) -> str:
    """Pass one over one string. Never logs or returns a matched value."""
    # "key=x" is the shortest text any pattern can match.
    if not text or len(text) < 5:
        return text
    for detector in list(_detectors_for(text)):
        pieces: list[str] = []
        last = 0
        for start, end in _hits(detector, text):
            if start < last:
                continue
            pieces.append(text[last:start])
            pieces.append(marker(detector.kind, text[start:end]))
            last = end
            if counts is not None:
                counts[detector.kind] += 1
        if pieces:
            pieces.append(text[last:])
            text = "".join(pieces)
    return text


# ---------------------------------------------------------------------------
# Pass two: independent detectors over the redacted output.
# ---------------------------------------------------------------------------

_TOKEN_RUN = re.compile(r"[A-Za-z0-9+=_-]{20,}")
_HEX_ONLY = re.compile(r"[0-9a-fA-F_-]+")


def _entropy(text: str) -> float:
    n = len(text)
    return -sum(c / n * math.log2(c / n) for c in Counter(text).values())


def high_entropy_run(text: str, stats: Counter | None = None) -> bool:
    """A 20+ character token run that reads as random rather than as words.

    Runs of hex alone (commit ids, digests, entity ids, UUIDs) are exempt and
    counted: they fill every transcript, and a hex secret beside a secret-like
    name is caught by pass one. Paths are split on ``/`` so they are not one
    long run. The threshold scales with length: random base62 clears it, and
    identifiers made of words do not.
    """
    for match in _TOKEN_RUN.finditer(text):
        run = match.group(0)
        if _HEX_ONLY.fullmatch(run):
            if stats is not None:
                stats["hex_runs_exempted"] += 1
            continue
        if not (
            any(c.isdigit() for c in run)
            and any(c.isupper() for c in run)
            and any(c.islower() for c in run)
        ):
            continue
        if _entropy(run) >= 0.85 * math.log2(min(len(run), 64)):
            return True
    return False


def second_pass(
    text: str, stats: Counter | None = None, *, structural_id: bool = False
) -> str | None:
    """The quarantine kind if something survived pass one, else None.

    A ``structural_id`` (a ``STRUCTURAL_IDS`` row) skips only the
    high-entropy check: pass one's patterns still run on it.
    """
    for detector in _detectors_for(text):
        for _ in _hits(detector, text):
            return f"residual_{detector.kind}"
    if structural_id:
        if stats is not None:
            stats["structural_ids_exempted"] += 1
        return None
    if high_entropy_run(MARKER_RE.sub(" ", text), stats):
        return "high_entropy"
    return None


# ---------------------------------------------------------------------------
# Exemptions: an explicit list, by harness, record or block type, field and
# value shape. Nothing outside the list is exempt.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Exemption:
    """One field the harness writes, at one place, with one value shape.

    ``record`` holds (path, value) pairs the line must carry, such as
    ``(("type",), "assistant")``. ``container`` is the path from the line to
    the object holding ``field``; with ``block_type`` set it is a list of
    blocks instead, and only blocks of that ``type`` hold the field; with
    ``each_item`` set it is a list and every object in it holds the field.
    With ``keys`` set, ``field`` holds an object and ``shape`` is judged on
    that object's keys, not on any value: a key of the shape is exempt.
    With ``items`` set, ``field`` holds a list and each string in it of the
    shape is exempt. With ``history`` set, the holders are the items of type
    ``block_type`` in a Codex history list (``_CODEX_HISTORY_KEYS``) found
    under ``container`` at any depth, outside tool input and output. A
    ``record`` value that is a type is matched by ``isinstance``.
    """

    harness: str
    record: tuple
    container: tuple
    block_type: str | None
    field: str
    shape: object
    each_item: bool = False
    keys: bool = False
    items: bool = False
    history: bool = False


def _provider_id(prefix: str) -> re.Pattern:
    # The prefix the provider writes and alphanumerics: req_011C..., and with
    # a second segment as Claude on Vertex or Bedrock writes them: msg_vrtx_...
    return re.compile(re.escape(prefix) + r"_(?:[a-z]{2,8}_)?[A-Za-z0-9]{8,64}")


def _full(pattern: re.Pattern, min_len: int = 0):
    def shape(value) -> bool:
        return (
            isinstance(value, str)
            and len(value) >= min_len
            and bool(pattern.fullmatch(value))
        )

    return shape


def _count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


_CLAUDE_ASSISTANT = ((("type",), "assistant"),)
_CLAUDE_USER = ((("type",), "user"),)
_CLAUDE_PROGRESS = ((("type",), "progress"),)
_CLAUDE_ATTACHMENT = ((("type",), "attachment"),)
_CLAUDE_DATA_FLOW = ((("type",), "data-flow-records"),)
_CLAUDE_BRIDGE = ((("type",), "bridge-session"),)
_CLAUDE_API_REQUEST = ((("type",), "api-request"),)
_CLAUDE_API_REQUEST_BLOB = ((("type",), "api-request-blob"),)
_CODEX_ITEM = ((("type",), "response_item"),)
_CODEX_SESSION_META = ((("type",), "session_meta"),)
_CODEX_EVENT = ((("type",), "event_msg"),)
_CODEX_TOKEN_COUNT = ((("type",), "event_msg"), (("payload", "type"), "token_count"))
# Any Codex record with a payload object: the history rows are placed by the
# list that holds the item, not by the record type around it.
_CODEX_ANY_PAYLOAD = ((("payload",), dict),)
_CONTENT = ("message", "content")

# Claude tool blocks that carry an id, and the blocks answering them by
# tool_use_id. Server and MCP tool ids carry their own prefix.
_CLAUDE_TOOL_CALL_BLOCKS = ("tool_use", "server_tool_use", "mcp_tool_use")
_CLAUDE_TOOL_RESULT_BLOCKS = (
    "tool_result",
    "mcp_tool_result",
    "web_search_tool_result",
    "web_fetch_tool_result",
    "code_execution_tool_result",
    "bash_code_execution_tool_result",
    "text_editor_code_execution_tool_result",
)
_TOOL_ID = re.compile(r"(?:toolu|srvtoolu|mcptoolu)_(?:[a-z]{2,8}_)?[A-Za-z0-9]{8,64}")
_TOOL_OR_MESSAGE_ID = re.compile(
    r"(?:toolu|srvtoolu|mcptoolu|msg)_(?:[a-z]{2,8}_)?[A-Za-z0-9]{8,64}"
)
# Codex writes creator_user_id as "user-" and alphanumerics.
_CODEX_USER_ID = re.compile(r"user[-_][A-Za-z0-9]{8,64}")
# Codex response items that carry a call_id.
_CODEX_CALL_ITEMS = (
    "function_call",
    "function_call_output",
    "custom_tool_call",
    "custom_tool_call_output",
    "local_shell_call",
)
# Lists of response items Codex keeps under a payload: the history a
# compaction replaces, and the guardian reviewer's history.
_CODEX_HISTORY_KEYS = ("replacement_history", "guardian_history")

STRUCTURAL_IDS: tuple[Exemption, ...] = (
    Exemption("claude", _CLAUDE_ASSISTANT, (), None, "requestId", _full(_provider_id("req"))),
    Exemption("claude", _CLAUDE_ASSISTANT, ("message",), None, "id", _full(_provider_id("msg"))),
    Exemption("claude", _CLAUDE_ASSISTANT, _CONTENT, "tool_use", "id", _full(_provider_id("toolu"))),
    *(
        Exemption("claude", _CLAUDE_ASSISTANT, _CONTENT, block, "id", _full(_TOOL_ID))
        for block in ("server_tool_use", "mcp_tool_use")
    ),
    Exemption("claude", _CLAUDE_USER, _CONTENT, "tool_result", "tool_use_id", _full(_provider_id("toolu"))),
    Exemption("claude", _CLAUDE_USER, (), None, "sourceToolUseID", _full(_TOOL_ID)),
    Exemption("claude", _CLAUDE_PROGRESS, (), None, "toolUseID", _full(_provider_id("toolu"))),
    # The keys of wireToolInputs are tool_use ids; the inputs under them are
    # not exempt.
    *(
        Exemption(
            "claude", _CLAUDE_ASSISTANT, container, None, "wireToolInputs",
            _full(_provider_id("toolu")), keys=True,
        )
        for container in ((), ("message",))
    ),
    # An attachment record carries these at its top level and inside its
    # "attachment" object.
    *(
        row
        for container in ((), ("attachment",))
        for row in (
            Exemption("claude", _CLAUDE_ATTACHMENT, container, None, "toolUseID", _full(_TOOL_ID)),
            Exemption("claude", _CLAUDE_ATTACHMENT, container, None, "requestId", _full(_provider_id("req"))),
            Exemption(
                "claude", _CLAUDE_ATTACHMENT, (*container, "shell"), None, "toolUseId",
                _full(_TOOL_ID),
            ),
            Exemption(
                "claude", _CLAUDE_ATTACHMENT, (*container, "toolInputCopies"), None, "id",
                _full(_TOOL_ID), each_item=True,
            ),
        )
    ),
    Exemption(
        "claude", _CLAUDE_DATA_FLOW, ("records",), None, "tool_use_id",
        _full(_provider_id("toolu")), each_item=True,
    ),
    Exemption(
        "claude", _CLAUDE_DATA_FLOW, ("records",), None, "response_id",
        _full(_provider_id("msg")), each_item=True,
    ),
    # Each string in a record's "listed" list is an id.
    Exemption(
        "claude", _CLAUDE_DATA_FLOW, ("records",), None, "listed",
        _full(_TOOL_OR_MESSAGE_ID), each_item=True, items=True,
    ),
    Exemption("claude", _CLAUDE_BRIDGE, (), None, "bridgeSessionId", _full(_provider_id("cse"))),
    *(
        Exemption("claude", _CLAUDE_API_REQUEST_BLOB, _CONTENT, block, "id", _full(_TOOL_ID))
        for block in _CLAUDE_TOOL_CALL_BLOCKS
    ),
    *(
        Exemption("claude", _CLAUDE_API_REQUEST_BLOB, _CONTENT, block, "tool_use_id", _full(_TOOL_ID))
        for block in _CLAUDE_TOOL_RESULT_BLOCKS
    ),
    Exemption(
        "claude", _CLAUDE_API_REQUEST, ("thread",), None, "previous_message_id",
        _full(_provider_id("msg")),
    ),
    Exemption(
        "codex", _CODEX_SESSION_META, ("payload",), None, "creator_user_id",
        _full(_CODEX_USER_ID),
    ),
    Exemption(
        "codex",
        _CODEX_ITEM + ((("payload", "type"), "reasoning"),),
        ("payload",), None, "id", _full(_provider_id("rs")),
    ),
    *(
        Exemption(
            "codex",
            _CODEX_ITEM + ((("payload", "type"), item),),
            ("payload",), None, "call_id", _full(_provider_id("call")),
        )
        for item in _CODEX_CALL_ITEMS
    ),
    # The same items kept in a history list under the payload.
    *(
        Exemption(
            "codex", _CODEX_ANY_PAYLOAD, ("payload",), item, "call_id",
            _full(_provider_id("call")), history=True,
        )
        for item in _CODEX_CALL_ITEMS
    ),
    Exemption(
        "codex", _CODEX_EVENT, ("payload", "item"), None, "id", _full(_provider_id("call")),
    ),
)

_CLAUDE_USAGE_FIELDS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)
_CLAUDE_CACHE_CREATION_FIELDS = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
_CODEX_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)

# Codex names its usage blocks with "token" in them, so the two block names
# below are themselves secret-like: they are exempt only at this exact path
# from the line, which no other secret-like name can sit above.
USAGE_COUNTS: tuple[Exemption, ...] = (
    *(
        Exemption("claude", _CLAUDE_ASSISTANT, ("message", "usage"), None, f, _count)
        for f in _CLAUDE_USAGE_FIELDS
    ),
    *(
        Exemption(
            "claude", _CLAUDE_ASSISTANT, ("message", "usage", "cache_creation"), None, f, _count
        )
        for f in _CLAUDE_CACHE_CREATION_FIELDS
    ),
    *(
        Exemption("codex", _CODEX_TOKEN_COUNT, ("payload", "info", block), None, f, _count)
        for block in ("total_token_usage", "last_token_usage")
        for f in _CODEX_USAGE_FIELDS
    ),
)


def _at(obj, path: tuple):
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


# Stand in for a field name in an exemption map: the shape a held object's
# keys, or a held list's strings, must have.
_KEYS = object()
_ITEMS = object()


def _record_matches(obj, record: tuple) -> bool:
    for path, value in record:
        found = _at(obj, path)
        if isinstance(value, type):
            if not isinstance(found, value):
                return False
        elif found != value:
            return False
    return True


# Tool input and output are never searched for a history list: a list of
# that name there is tool data, judged as before.
_NOT_HISTORY_KEYS = frozenset(
    ("input", "arguments", "args", "parameters", "params", "action", "output", "content")
)


def _history_items(place):
    """Each object in a Codex history list under ``place``, at any depth."""
    stack = [place]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                if key in _CODEX_HISTORY_KEYS and isinstance(value, list):
                    for entry in value:
                        if isinstance(entry, dict):
                            yield entry
                            stack.append(entry)
                elif key not in _NOT_HISTORY_KEYS and isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(item, list):
            stack.extend(v for v in item if isinstance(v, (dict, list)))


def exemptions_for(obj, harness: str, table: tuple[Exemption, ...]) -> dict:
    """``{id(object): {field: shape}}`` for the rows of ``table`` this line holds.

    A row applies only when the file is from its harness, the line carries
    its record type, and (for a block) the block carries its type. A
    ``keys`` row maps the object under its field to ``{_KEYS: shape}``. The
    ids are of objects inside ``obj``, so the map is only good for ``obj``.
    """
    found: dict[int, dict] = {}
    if not isinstance(obj, dict):
        return found
    for row in table:
        if row.harness != harness:
            continue
        if not _record_matches(obj, row.record):
            continue
        place = _at(obj, row.container)
        if row.history:
            holders = [b for b in _history_items(place) if b.get("type") == row.block_type]
        elif row.each_item:
            holders = (
                [b for b in place if isinstance(b, dict)] if isinstance(place, list) else []
            )
        elif row.block_type is None:
            holders = [place] if isinstance(place, dict) else []
        elif isinstance(place, list):
            holders = [
                b for b in place if isinstance(b, dict) and b.get("type") == row.block_type
            ]
        else:
            holders = []
        for holder in holders:
            if row.keys:
                keyed = holder.get(row.field)
                if isinstance(keyed, dict):
                    found.setdefault(id(keyed), {})[_KEYS] = row.shape
            elif row.items:
                held = holder.get(row.field)
                if isinstance(held, list):
                    found.setdefault(id(held), {})[_ITEMS] = row.shape
            else:
                found.setdefault(id(holder), {})[row.field] = row.shape
    return found


def _exempt(exempt: dict | None, holder, key, value) -> bool:
    if not exempt:
        return False
    shape = exempt.get(id(holder), {}).get(key)
    return shape is not None and shape(value)


# ---------------------------------------------------------------------------
# Omission: provider-opaque and binary fields that no copy may hold.
# ---------------------------------------------------------------------------

# Stands in for an omitted value, so a later writer has nothing to emit.
OMITTED = "[OMITTED:opaque]"

# A value is omitted only when both its place and its shape show it is a
# provider blob or a binary attachment. Any other value under the same name,
# and any value inside tool input, tool output or text, is judged as before.

# The records Claude writes model turns to, and the request record that
# carries those turns back to the provider.
_CLAUDE_TURN_RECORDS = ("assistant", "api-request-blob")
_CLAUDE_MEDIA_RECORDS = ("assistant", "user", "api-request-blob")
_CLAUDE_THINKING_BLOCKS = ("thinking", "redacted_thinking")
# Codex response items that carry provider-encrypted reasoning or a
# compaction ("compaction_summary" is the older name of "compaction").
_CODEX_ENCRYPTED_ITEMS = ("reasoning", "compaction", "compaction_summary")

# A long unbroken base64 (or, for Codex, base64url) string: no space, dot,
# colon or other separator a credential or prose would carry.
_BLOB_MIN = 128
_BASE64 = re.compile(r"[A-Za-z0-9+/]{%d,}={0,2}" % _BLOB_MIN)
_BASE64URL = re.compile(r"[A-Za-z0-9_-]{%d,}={0,2}" % _BLOB_MIN)
# Any length: a media payload is judged by the file header it decodes to.
_MEDIA_BASE64 = re.compile(r"(?:[A-Za-z0-9+/]{4})+(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?")
_IMAGE_DATA_URL = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,", re.IGNORECASE)

_PDF_HEADERS = (b"%PDF-",)
_IMAGE_HEADERS = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
)


def _is_image(head: bytes) -> bool:
    if head.startswith(_IMAGE_HEADERS):
        return True
    return head[:4] == b"RIFF" and head[8:12] == b"WEBP"


def _decodes_to(data, headers) -> bool:
    """True when ``data`` is whole base64 whose bytes start with a header."""
    if not isinstance(data, str) or not _MEDIA_BASE64.fullmatch(data):
        return False
    try:
        head = base64.b64decode(data[:16], validate=True)
    except (binascii.Error, ValueError):
        return False
    return headers(head)


def _image_bytes(data) -> bool:
    return _decodes_to(data, _is_image)


def _pdf_bytes(data) -> bool:
    return _decodes_to(data, lambda head: head.startswith(_PDF_HEADERS))


def _image_data_url(value) -> bool:
    if not isinstance(value, str):
        return False
    prefix = _IMAGE_DATA_URL.match(value)
    return bool(prefix) and _image_bytes(value[prefix.end():])


def _omit(holder: dict, key: str, stats: Counter) -> None:
    holder[key] = OMITTED
    stats["omitted"] += 1


def _omit_claude_blocks(blocks, record: str, stats: Counter) -> None:
    # Only the blocks of message.content itself: a block nested in a tool
    # result is tool output and is judged.
    if not isinstance(blocks, list):
        return
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind in _CLAUDE_THINKING_BLOCKS:
            if record in _CLAUDE_TURN_RECORDS and _full(_BASE64)(block.get("signature")):
                _omit(block, "signature", stats)
        elif kind in ("image", "document"):
            source = block.get("source")
            if not isinstance(source, dict) or source.get("type") != "base64":
                continue
            shape = _image_bytes if kind == "image" else _pdf_bytes
            if shape(source.get("data")):
                _omit(source, "data", stats)


def _omit_codex_item(item: dict, stats: Counter) -> None:
    kind = item.get("type")
    if kind in _CODEX_ENCRYPTED_ITEMS:
        value = item.get("encrypted_content")
        if _full(_BASE64)(value) or _full(_BASE64URL)(value):
            _omit(item, "encrypted_content", stats)
    elif kind == "message" and isinstance(item.get("content"), list):
        for block in item["content"]:
            if (
                isinstance(block, dict)
                and block.get("type") == "input_image"
                and _image_data_url(block.get("image_url"))
            ):
                _omit(block, "image_url", stats)


def omit_opaque(obj, harness: str, stats: Counter) -> None:
    """Replace, in place, each opaque or binary value with ``OMITTED``.

    Claude, in the blocks of ``message.content`` (never in a block nested in
    a tool result): a ``thinking`` or ``redacted_thinking`` block's
    ``signature`` in an assistant or api-request-blob record, when it is a
    long unbroken base64 string; an ``image`` or ``document`` block's
    ``source.data`` in an assistant, user or api-request-blob record, when
    ``source.type`` is ``base64`` and the data decodes to an image (PNG,
    JPEG, GIF, WebP) or a PDF header respectively. Codex, on a
    ``response_item`` payload or an item in a history list under the
    payload: a ``reasoning`` or ``compaction`` item's ``encrypted_content``
    when it is a long unbroken base64 or base64url string, and an
    ``input_image`` block's ``image_url`` in a ``message`` item when it is a
    ``data:image/...;base64,`` URL whose payload decodes to an image header.
    Each is counted as ``omitted``. Only text is removed: the caller runs the
    credential-read check on the line first.
    """
    if not isinstance(obj, dict):
        return
    if harness == "claude":
        record = obj.get("type")
        if record in _CLAUDE_MEDIA_RECORDS:
            _omit_claude_blocks(_at(obj, _CONTENT), record, stats)
    elif harness == "codex":
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            return
        if obj.get("type") == "response_item":
            _omit_codex_item(payload, stats)
        for item in list(_history_items(payload)):
            _omit_codex_item(item, stats)


# ---------------------------------------------------------------------------
# Credential-file reads in tool calls.
# ---------------------------------------------------------------------------

_TOOL_CALL_TYPES = {
    "tool_use",
    "function_call",
    "tool_call",
    "custom_tool_call",
    "server_tool_use",
    "local_shell_call",
}
# "action" holds a Codex local_shell_call's command.
_TOOL_INPUT_KEYS = ("input", "arguments", "args", "parameters", "params", "action")
_TOKEN_SPLIT = re.compile(r"[\s\"'`;|&<>()=,]+")
# A line that is not valid JSON still carries its escapes and punctuation.
_RAW_TOKEN_SPLIT = re.compile(r"[\s\"'`;|&<>()=,:\\{}\[\]]+")
_JSON_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|([\"\\/bfnrt]))")
_JSON_SIMPLE_ESCAPES = {"b": " ", "f": " ", "n": "\n", "r": "\n", "t": "\t"}
# A directory change, as ``credential_read_guard._track_directory_change``
# judges one: ``cd`` or ``pushd`` (``popd``, ``cd -`` and a ``pushd`` with no
# directory or a ``+N`` only return to a directory already entered). The
# command word may follow a quote or backtick, as in ``bash -lc 'cd x && ...'``;
# group 2 is the rest of that simple command, redirections included
# (``2>&1``, ``&>/dev/null``), since they may come before the directory.
_DIR_CHANGE = re.compile(
    r"(?:^|[\s;&|(){}\"'`])(cd|pushd)(?=[\s;&|)}\"'`<>]|$)"
    r"((?:[<>]&|&>|[^;&|)}\n])*)"
)
_STACK_ROTATION = re.compile(r"\+\d+")
# A redirection word; with nothing after the operator, the next word is its target.
_REDIRECTION = re.compile(r"(?:\d+|&)?(?:>>|<<|>&|<&|>|<)(.*)", re.DOTALL)
# Keys that record a session's or a call's working directory.
_CWD_KEYS = ("cwd", "workdir", "working_directory")
# Each directory adds up to three forms (as written, normalized, links followed).
MAX_BASES = 256
_FORM_CACHE_LIMIT = 100_000


def _unescape_json(text: str) -> str:
    def sub(match: re.Match) -> str:
        if match.group(1):
            return chr(int(match.group(1), 16))
        char = match.group(2)
        return _JSON_SIMPLE_ESCAPES.get(char, char)

    return _JSON_ESCAPE.sub(sub, text)


def _dir_change_target(command: str, rest: str) -> str | None:
    """The directory ``command`` (``cd`` or ``pushd``) enters, or None.

    None when it only returns to a directory already entered (``-``, a
    ``pushd`` with no directory or a ``+N`` rotation) or names one that cannot
    be read from the text (a backtick). Options and redirections are skipped,
    as the guard, which parses them apart, skips them; a bare ``cd`` enters
    the home directory.
    """
    try:
        words = shlex.split(rest)
    except ValueError:  # a quote closed outside this command, as in sh -c '...'
        words = [w.strip("\"'") for w in rest.split()]
    operands = []
    skip_next = False
    for word in words:
        if skip_next:
            skip_next = False
            continue
        redirection = _REDIRECTION.fullmatch(word)
        if redirection:
            skip_next = not redirection.group(1)
            continue
        if word and (not word.startswith("-") or word == "-"):
            operands.append(word)
    if not operands:
        return "~" if command == "cd" else None
    target = operands[0]
    if target == "-" or "`" in target or _STACK_ROTATION.fullmatch(target):
        return None
    return target


class TooManyDirectories(Exception):
    """A text enters more directories than MAX_BASES; the session is quarantined."""


class CredentialMatcher:
    """Whether a tool call reads a credential file, judged as the guard does.

    Each operand is matched in every form a reader would open, as
    ``credential_read_guard._path_forms`` does: as written, with ``~`` and
    ``$VAR`` expanded, lexically normalized, with symbolic links followed, and,
    when relative, against every directory it may be read from: the working
    directory the transcript records (``cwd``/``workdir``) and each
    ``cd``/``pushd`` target in the same text. Any form that is a credential
    path counts, so an innocuous link name cannot hide its target and a
    template-looking name cannot launder one.
    """

    def __init__(self, globs: tuple[str, ...], template_suffixes: tuple[str, ...]):
        self.globs = globs
        self.template_suffixes = tuple(s.lower() for s in template_suffixes)
        self.home = os.path.expanduser("~")
        self._forms_cache: dict[str, tuple[str, ...]] = {}

    # -- path forms -----------------------------------------------------------

    def _expand(self, token: str) -> str:
        if "$" in token:
            token = token.replace("${HOME}", self.home).replace("$HOME", self.home)
            token = os.path.expandvars(token)
        return os.path.expanduser(token).replace("\\", "/")

    def _own_forms(self, token: str) -> tuple[str, ...]:
        cached = self._forms_cache.get(token)
        if cached is not None:
            return cached
        expanded = self._expand(token)
        forms = [token, expanded, os.path.normpath(expanded)]
        try:
            forms.append(os.path.realpath(expanded))
        except (OSError, ValueError):
            pass
        if not expanded.startswith("/"):
            # A bare or relative name (read after a ``cd``) has no directory
            # in front of it for a glob like ``*/.claude.json`` to match.
            forms.append(os.path.normpath("/" + expanded))
        result = tuple(dict.fromkeys(f.replace("\\", "/") for f in forms if f))
        if len(self._forms_cache) >= _FORM_CACHE_LIMIT:
            self._forms_cache.clear()
        self._forms_cache[token] = result
        return result

    def _forms(self, token: str, bases) -> list[str]:
        forms = list(self._own_forms(token))
        expanded = self._expand(token)
        if not expanded.startswith("/"):
            for base in bases:
                joined = os.path.normpath(os.path.join(base, expanded))
                forms.extend(self._own_forms(joined))
        return forms

    def _matches(self, form: str) -> bool:
        if self.template_suffixes and form.lower().endswith(self.template_suffixes):
            return False
        base = form.rsplit("/", 1)[-1]
        return any(fnmatch(form, g) or fnmatch(base, g) for g in self.globs)

    def is_credential_path(self, token: str, bases=()) -> bool:
        if not token or len(token) > 4096 or "\x00" in token:
            return False
        return any(self._matches(form) for form in self._forms(token, bases))

    # -- working directories --------------------------------------------------

    def _absolute_bases(self, target: str, bases) -> list[str]:
        expanded = self._expand(target)
        if expanded.startswith("/"):
            return list(self._own_forms(expanded))
        return [os.path.normpath(os.path.join(b, expanded)) for b in bases] + [
            os.path.normpath("/" + expanded)
        ]

    def bases_from(self, obj) -> set[str]:
        """Working directories recorded anywhere in a parsed line."""
        found: set[str] = set()
        stack = [obj]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                for key, value in item.items():
                    if (
                        isinstance(key, str)
                        and key in _CWD_KEYS
                        and isinstance(value, str)
                        and value
                    ):
                        found.update(self._absolute_bases(value, ()))
                    elif isinstance(value, (dict, list)):
                        stack.append(value)
            elif isinstance(item, list):
                stack.extend(v for v in item if isinstance(v, (dict, list)))
        return found

    def add_bases(self, bases: set[str], obj) -> bool:
        """Add a line's working directories to a session's.

        False once the session holds more than MAX_BASES forms: none is ever
        dropped, since a dropped directory would let a later relative read
        through, so the caller quarantines instead.
        """
        bases.update(self.bases_from(obj))
        return len(bases) <= MAX_BASES

    def _text_bases(self, text: str, bases) -> set[str]:
        """``bases`` plus every directory a ``cd`` or ``pushd`` in ``text`` enters.

        Order is not tracked, as in the guard: a later change widens the set
        for earlier commands too, which can only add matches. A relative
        target is joined to every directory so far, so each one can double
        the set: past MAX_BASES new forms this raises TooManyDirectories
        rather than drop any, as ``add_bases`` does for a session.
        """
        local = set(bases)
        limit = len(local) + MAX_BASES
        # "pushd" holds no "cd", so each word is looked for on its own.
        if "cd" in text or "pushd" in text:
            for match in _DIR_CHANGE.finditer(text):
                target = _dir_change_target(match.group(1), match.group(2))
                if target is not None:
                    local.update(self._absolute_bases(target, tuple(local)))
                    if len(local) > limit:
                        raise TooManyDirectories()
        return local

    # -- tool calls -----------------------------------------------------------

    def _strings(self, value):
        if isinstance(value, str):
            yield value
            stripped = value.strip()
            if stripped[:1] in "{[":
                try:
                    yield from self._strings(json.loads(stripped))
                except (ValueError, RecursionError):
                    pass
        elif isinstance(value, dict):
            for item in value.values():
                yield from self._strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from self._strings(item)

    def _tool_inputs(self, obj):
        if isinstance(obj, dict):
            # "type" can be a list or an object (a JSON schema fragment),
            # which a set membership test would raise on. A "type" that is
            # present and not a string fails closed: the record is treated
            # as a possible tool call, so its inputs are still checked.
            kind = obj.get("type", "")
            is_call = (
                not isinstance(kind, str) or kind in _TOOL_CALL_TYPES
            ) or (
                "name" in obj
                and any(k in obj for k in _TOOL_INPUT_KEYS)
                and "content" not in obj
            )
            if is_call:
                for key in _TOOL_INPUT_KEYS:
                    if key in obj:
                        yield obj[key]
            for key, item in obj.items():
                if key not in _TOOL_INPUT_KEYS or not is_call:
                    yield from self._tool_inputs(item)
        elif isinstance(obj, list):
            for item in obj:
                yield from self._tool_inputs(item)

    def _call_bases(self, tool_input, bases) -> set[str]:
        """The session's directories plus any the call itself names (``workdir``)."""
        local = set(bases)
        if isinstance(tool_input, (dict, list)):
            local.update(self.bases_from(tool_input))
        for value in self._strings(tool_input):
            stripped = value.strip()
            if stripped[:1] == "{":
                try:
                    local.update(self.bases_from(json.loads(stripped)))
                except (ValueError, RecursionError):
                    pass
        return local

    def reads_credential(self, obj, bases=()) -> bool:
        for tool_input in self._tool_inputs(obj):
            call_bases = self._call_bases(tool_input, bases)
            for text in self._strings(tool_input):
                local = self._text_bases(text, call_bases)
                for token in _TOKEN_SPLIT.split(text):
                    if self.is_credential_path(token, local):
                        return True
        return False

    def mentions_credential(self, raw: bytes, bases=()) -> bool:
        """Whether a line that is not valid JSON names a credential path anywhere.

        Its shape cannot show whether it is a tool call, so any mention counts:
        a truncated call, one with escaped slashes or ``\\u`` escapes, and one
        with bytes that are not UTF-8 all still name their path here.
        """
        text = raw.decode("utf-8", "replace")
        for candidate in (text, _unescape_json(text)):
            local = self._text_bases(candidate, bases)
            for split in (_TOKEN_SPLIT, _RAW_TOKEN_SPLIT):
                for token in split.split(candidate):
                    if self.is_credential_path(token, local):
                        return True
        return False


# ---------------------------------------------------------------------------
# Input discovery and streaming.
# ---------------------------------------------------------------------------


def harness_of(path: Path) -> str:
    text = path.as_posix()
    if "/.claude/projects/" in text:
        return "claude"
    if "/agent-transcripts/" in text or "/.cursor/" in text:
        return "cursor"
    if "/.codex/" in text or path.name.startswith("rollout-"):
        return "codex"
    return "unknown"


def is_transcript(path: Path) -> bool:
    return path.name.endswith(".jsonl") or path.name.endswith(".jsonl.zst")


def discover(inputs: list[Path]) -> list[Path]:
    found: list[Path] = []
    for item in inputs:
        item = item.expanduser()
        if item.is_file():
            found.append(item)
        elif item.is_dir():
            for root, dirs, files in os.walk(item):
                dirs.sort()
                found.extend(
                    Path(root) / f for f in sorted(files) if is_transcript(Path(f))
                )
        else:
            raise RedactorError("an input path does not exist")
    return found


def session_id(path: Path) -> str:
    stem = path.name.removesuffix(".zst").removesuffix(".jsonl")
    digest = hashlib.sha256(
        str(path.resolve()).encode("utf-8", "surrogatepass")
    ).hexdigest()
    if re.fullmatch(r"[A-Za-z0-9_-]{8,100}", stem):
        return f"{stem}-{digest[:8]}"
    return f"h-{digest[:16]}"


class ZstdUnavailable(Exception):
    pass


def _zstd_stream(path: Path):
    """A binary stream of the decompressed file, and a closer."""
    try:
        from compression import zstd  # Python 3.14+

        stream = zstd.open(path, "rb")
        return stream, lambda complete: stream.close()
    except ImportError:
        pass
    try:
        import zstandard  # type: ignore[import-not-found]

        raw = open(path, "rb")  # noqa: SIM115 - closed by the returned closer
        # The raw decompression reader has no readline; buffer it.
        stream = io.BufferedReader(zstandard.ZstdDecompressor().stream_reader(raw))

        def close(complete):
            stream.close()
            raw.close()

        return stream, close
    except ImportError:
        pass
    binary = shutil.which("zstd")
    if binary is None:
        raise ZstdUnavailable()
    proc = subprocess.Popen(
        [binary, "-dc", "--", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )

    def close(complete):
        if not complete:  # stopped early: zstd's exit status says nothing
            proc.kill()
        proc.stdout.close()
        if proc.wait() != 0 and complete:
            raise DecompressError()

    return proc.stdout, close


def open_stream(path: Path):
    if path.name.endswith(".zst"):
        return _zstd_stream(path)
    stream = open(path, "rb")  # noqa: SIM115 - closed by the returned closer
    return stream, lambda complete: stream.close()


class OversizedLine(Exception):
    pass


class DecompressError(Exception):
    pass


def iter_lines(stream):
    """Yield raw lines without ever holding more than MAX_LINE_BYTES of one."""
    while True:
        line = stream.readline(MAX_LINE_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_LINE_BYTES and not line.endswith(b"\n"):
            raise OversizedLine()
        yield line


# ---------------------------------------------------------------------------
# One session.
# ---------------------------------------------------------------------------


# Anywhere in the key, as in the text pattern: "apiKey", "DBPASSWORD".
SECRET_KEY_RE = re.compile(r"(?i)" + _SECRET_WORDS)


def _secret_name(key) -> bool:
    return isinstance(key, str) and bool(SECRET_KEY_RE.search(key))


def _secret_scalar(value) -> bool:
    """Any non-empty string or any number; never a boolean, null or a marker."""
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return value != "" and not MARKER_RE.fullmatch(value)
    return isinstance(value, (int, float))


def _redact_all(value, counts: Counter, exempt: dict | None = None):
    """Everything under a secret-like key: each scalar in it is a secret."""
    if _secret_scalar(value):
        counts["env_secret"] += 1
        return marker("env_secret", str(value))
    if isinstance(value, dict):
        return {
            redact_text(k, counts): v
            if _exempt(exempt, value, k, v)
            else _redact_all(v, counts, exempt)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_all(v, counts, exempt) for v in value]
    return value


def _holds_secret(value, exempt: dict | None = None) -> bool:
    if _secret_scalar(value):
        return True
    if isinstance(value, dict):
        return any(
            _holds_secret(v, exempt)
            for k, v in value.items()
            if not _exempt(exempt, value, k, v)
        )
    if isinstance(value, list):
        return any(_holds_secret(v, exempt) for v in value)
    return False


def _walk_redact(obj, counts: Counter, harness: str = "unknown"):
    """Pass one over a parsed line, in memory: a copy with every hit replaced.

    Under a secret-like key (``{"DB_PASSWORD": ...}``) any non-empty value is
    a secret whatever its length, string or number, and so is every such
    value inside a list or object stored there. Booleans, null and empty
    strings are not, and neither is a ``USAGE_COUNTS`` row for ``harness``.
    """
    return _walk(obj, counts, exemptions_for(obj, harness, USAGE_COUNTS))


def _walk(obj, counts: Counter, exempt: dict):
    if isinstance(obj, str):
        return redact_text(obj, counts)
    if isinstance(obj, dict):
        clean = {}
        for key, value in obj.items():
            if _exempt(exempt, obj, key, value):
                clean[redact_text(key, counts)] = value
            elif _secret_name(key):
                clean[redact_text(key, counts)] = _redact_all(value, counts, exempt)
            else:
                clean[redact_text(key, counts)] = _walk(value, counts, exempt)
        return clean
    if isinstance(obj, list):
        return [_walk(v, counts, exempt) for v in obj]
    return obj


def _residual_secret_value(obj, harness: str = "unknown") -> bool:
    """Pass two for structured data: a secret-like key holding anything but markers."""
    return _residual(obj, exemptions_for(obj, harness, USAGE_COUNTS))


def _residual(obj, exempt: dict) -> bool:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if _exempt(exempt, obj, key, value):
                continue
            if _secret_name(key) and _holds_secret(value, exempt):
                return True
            if _residual(value, exempt):
                return True
    elif isinstance(obj, list):
        return any(_residual(v, exempt) for v in obj)
    return False


def _structural_strings(obj, harness: str = "unknown"):
    """Every string in a parsed line, each with whether it is a structural id.

    A value is a structural id only when a ``STRUCTURAL_IDS`` row for
    ``harness`` names its record type, block type and field, and the whole
    value has that row's shape. A key is one only when a ``keys`` row names
    the object holding it and the whole key has that row's shape.
    """
    exempt = exemptions_for(obj, harness, STRUCTURAL_IDS)
    stack = [obj]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item, False
        elif isinstance(item, dict):
            for k, v in item.items():
                yield k, _exempt(exempt, item, _KEYS, k)
                if _exempt(exempt, item, k, v):
                    yield v, True
                else:
                    stack.append(v)
        elif isinstance(item, list):
            shape = exempt.get(id(item), {}).get(_ITEMS) if exempt else None
            for v in item:
                if shape is not None and shape(v):
                    yield v, True
                else:
                    stack.append(v)


@dataclass
class SessionResult:
    status: str  # passed | quarantined | skipped
    kind: str = ""
    bytes_in: int = 0
    lines: int = 0
    lines_unparsable: int = 0
    redactions: Counter = field(default_factory=Counter)
    stats: Counter = field(default_factory=Counter)


def count_session(path: Path, matcher: CredentialMatcher) -> SessionResult:
    """Run both passes over one transcript in memory and count what they find.

    Nothing is written: each line is read, judged and dropped. The session
    passes only when every line has been read and no check quarantined it.
    """
    result = SessionResult(status="passed")
    harness = harness_of(path)
    try:
        try:
            stream, close = open_stream(path)
        except ZstdUnavailable:
            result.status, result.kind = "skipped", "zstd_unavailable"
            return result
        bases: set[str] = set()
        parsed_any = False
        complete = False
        try:
            for raw in iter_lines(stream):
                result.bytes_in += len(raw)
                if not raw.strip():
                    continue
                result.lines += 1
                obj = None
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    result.lines_unparsable += 1
                if obj is not None or raw.strip() == b"null":
                    parsed_any = True
                    if not matcher.add_bases(bases, obj):
                        result.status, result.kind = (
                            "quarantined",
                            "too_many_working_directories",
                        )
                        return result
                    if matcher.reads_credential(obj, bases):
                        result.status, result.kind = (
                            "quarantined",
                            "credential_file_read",
                        )
                        return result
                    omit_opaque(obj, harness, result.stats)
                    clean = _walk_redact(obj, result.redactions, harness)
                    if _residual_secret_value(clean, harness):
                        result.status, result.kind = (
                            "quarantined",
                            "residual_env_secret",
                        )
                        return result
                    for text, structural_id in _structural_strings(clean, harness):
                        if text == OMITTED:
                            continue
                        kind = second_pass(
                            text, result.stats, structural_id=structural_id
                        )
                        if kind:
                            result.status, result.kind = "quarantined", kind
                            return result
                else:
                    # Not parsable, so its shape cannot show whether it is a
                    # tool call: any credential path in it quarantines.
                    if matcher.mentions_credential(raw, bases):
                        result.status, result.kind = (
                            "quarantined",
                            "credential_path_unparsable_line",
                        )
                        return result
                    text = redact_text(
                        raw.decode("utf-8", "replace").rstrip("\r\n"), result.redactions
                    )
                    kind = second_pass(text, result.stats)
                    if kind:
                        result.status, result.kind = "quarantined", kind
                        return result
            complete = True
        finally:
            close(complete)
        if result.lines and not parsed_any:
            result.status, result.kind = "quarantined", "unparsable"
        return result
    except TooManyDirectories:
        result.status, result.kind = "quarantined", "too_many_working_directories"
        return result
    except (OversizedLine, DecompressError):
        result.status, result.kind = "quarantined", "unparsable"
        return result
    except Exception as exc:  # noqa: BLE001 - one bad session never stops the run
        result.status, result.kind = "quarantined", f"error_{type(exc).__name__}"
        return result


# ---------------------------------------------------------------------------
# Process-level safety.
# ---------------------------------------------------------------------------


def network_modules_loaded() -> list[str]:
    return sorted(m for m in NETWORK_MODULES if m in sys.modules)


# ---------------------------------------------------------------------------
# A run and its report.
# ---------------------------------------------------------------------------


def _empty_bucket() -> dict:
    return {
        "sessions_seen": 0,
        "passed": 0,
        "quarantined": 0,
        "quarantine_kinds": {},
        "skipped": 0,
        "skip_kinds": {},
        "bytes_in": 0,
        "lines": 0,
        "lines_unparsable": 0,
        "redactions_by_kind": {},
        "hex_runs_exempted": 0,
        "structural_ids_exempted": 0,
        "omitted": 0,
        "wall_time_s": 0.0,
    }


def run(
    inputs: list[Path],
    *,
    sample: int | None = None,
    seed: int | None = None,
) -> dict:
    """Count every transcript under ``inputs`` and return the report.

    Writes nothing: no file, no folder, no temporary name. The caller prints
    the report.
    """
    matcher = CredentialMatcher(load_credential_globs(), load_template_suffixes())
    paths = discover(inputs)
    if sample is not None:
        paths = random.Random(seed).sample(paths, min(sample, len(paths)))
    report = _process(paths, matcher)
    report["sample"] = sample
    return report


def _process(paths, matcher) -> dict:
    started = time.monotonic()
    report: dict = {"harnesses": {}, "quarantined_sessions": [], "notices": []}
    for path in paths:
        harness = harness_of(path)
        bucket = report["harnesses"].setdefault(harness, _empty_bucket())
        sid = session_id(path)
        t0 = time.monotonic()
        result = count_session(path, matcher)
        bucket["wall_time_s"] = round(bucket["wall_time_s"] + time.monotonic() - t0, 3)
        bucket["sessions_seen"] += 1
        bucket["bytes_in"] += result.bytes_in
        bucket["lines"] += result.lines
        bucket["lines_unparsable"] += result.lines_unparsable
        bucket["hex_runs_exempted"] += result.stats["hex_runs_exempted"]
        bucket["structural_ids_exempted"] += result.stats["structural_ids_exempted"]
        bucket["omitted"] += result.stats["omitted"]
        for kind, n in result.redactions.items():
            bucket["redactions_by_kind"][kind] = (
                bucket["redactions_by_kind"].get(kind, 0) + n
            )
        if result.status == "passed":
            bucket["passed"] += 1
        elif result.status == "quarantined":
            bucket["quarantined"] += 1
            bucket["quarantine_kinds"][result.kind] = (
                bucket["quarantine_kinds"].get(result.kind, 0) + 1
            )
            report["quarantined_sessions"].append(
                {"harness": harness, "session_id": sid, "kind": result.kind}
            )
        else:
            bucket["skipped"] += 1
            bucket["skip_kinds"][result.kind] = (
                bucket["skip_kinds"].get(result.kind, 0) + 1
            )
    if any(
        b["skip_kinds"].get("zstd_unavailable") for b in report["harnesses"].values()
    ):
        report["notices"].append(
            "zstd_unavailable: .zst transcripts were skipped; install the zstd binary or the zstandard module"
        )
    report["wall_time_s"] = round(time.monotonic() - started, 3)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "inputs", nargs="+", type=Path, help="transcript files or folders of them"
    )
    parser.add_argument(
        "--sample", type=int, default=None, help="process N random sessions only"
    )
    parser.add_argument("--seed", type=int, default=None, help="seed for --sample")
    args = parser.parse_args(argv)
    loaded = network_modules_loaded()
    if loaded:
        print(
            f"refusing to run: network module loaded ({', '.join(loaded)})",
            file=sys.stderr,
        )
        return 2
    try:
        report = run(args.inputs, sample=args.sample, seed=args.seed)
    except RedactorError as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - never echo a message that might hold text
        print(f"failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
