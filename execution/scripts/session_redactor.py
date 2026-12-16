#!/usr/bin/env python3
"""Redact agent session transcripts locally, and report counts only.

Stage 0 of session capture. Reads Claude, Cursor or Codex JSONL transcripts
(Codex also as ``.jsonl.zst``) and writes a redacted copy of each to an output
folder, plus a counts-only report. It stores nothing elsewhere, uploads
nothing and never changes the original file.

Two independent passes run over every string in every line:

* pass one replaces each pattern hit with ``[REDACTED:<kind>:<8 hex>]``, the
  hex being the start of the value's sha256, so one value always gets one
  marker;
* pass two strips the markers, then looks again with pass one's patterns and
  with a high-entropy check. Any hit there quarantines the WHOLE session: its
  partial copy is deleted and the report names only the session id and kind.

A session is also quarantined, with its copy discarded, when one of its tool
calls names a credential file (the list is read from
``.claude/hooks/credential_read_guard.py``, never copied, and each path is
judged in every alias form the guard judges: ``~`` and ``$VAR`` expanded,
normalized, links followed, and relative to the recorded working directory
or a ``cd`` target), when a line that is not valid JSON names a credential
path anywhere, or when it cannot be parsed at all.

Each run is self-contained. It writes only into a run folder it creates (or
an empty real directory it is given), and refuses any other: a folder that
holds anything, or a symbolic link. Every subfolder is created by the run and
every file (copies, partial copies, the report) is created exclusively
without following links, relative to the open folder, so no earlier copy is
reused and no planted link redirects a write. The report, ``report.json``,
is written last; a folder without one is from a run that did not finish.
A later stage must take copies from exactly one run folder.

A session that does not pass, for whatever reason (quarantined, skipped,
error, an error while closing its copy, interrupted), leaves no copy; a
``--counts-only`` run writes no copy at all, only the report.

Safety properties, each held by a test:

* nothing printed or written to the report contains transcript text or a
  session path; errors are reported by exception type only;
* files are streamed line by line, so memory stays bounded for any file size;
* the output folder may not be inside a git repository or an input folder,
  and must be new or an empty real directory;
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
import hashlib
import io
import json
import math
import os
import random
import re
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

DEFAULT_ROOT = Path("~/.ateles-work/session-capture/redacted")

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


@dataclass(frozen=True)
class Detector:
    kind: str
    pattern: re.Pattern
    group: int = 0
    check: object = None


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
            # keeps a long name full of secret words linear.
            r"(?i)"
            + _SECRET_WORDS
            + r"(?:(?!"
            + _SECRET_WORDS
            + r")[A-Za-z0-9_.-])*+"
            r"[\"']?\s*[:=]\s*(?:\"("
            + _NOT_MARKER
            + r"[^\"\r\n]{4,})\"|'("
            + _NOT_MARKER
            + r"[^'\r\n]{4,})'"
            r"|(" + _NOT_MARKER + r"[^\s\"',;}{)]{4,}))"
        ),
        -1,
    ),
    Detector(
        "seed_phrase",
        re.compile(
            r"(?i)\b(?:seed|mnemonic|recovery)\b[^\n]{0,40}?[:=\"'\s]\s*((?-i:[a-z]{3,8})\b(?:[ ,]+(?-i:[a-z]{3,8})\b){11,})"
        ),
        1,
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
        if end - start < 4:
            continue
        if detector.check is not None and not detector.check(text[start:end]):
            continue
        yield start, end


def redact_text(text: str, counts: Counter | None = None) -> str:
    """Pass one over one string. Never logs or returns a matched value."""
    if not text or len(text) < 8:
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


def second_pass(text: str, stats: Counter | None = None) -> str | None:
    """The quarantine kind if something survived pass one, else None."""
    for detector in _detectors_for(text):
        for _ in _hits(detector, text):
            return f"residual_{detector.kind}"
    if high_entropy_run(MARKER_RE.sub(" ", text), stats):
        return "high_entropy"
    return None


# ---------------------------------------------------------------------------
# Credential-file reads in tool calls.
# ---------------------------------------------------------------------------

_TOOL_CALL_TYPES = {
    "tool_use",
    "function_call",
    "tool_call",
    "custom_tool_call",
    "server_tool_use",
}
_TOOL_INPUT_KEYS = ("input", "arguments", "args", "parameters", "params")
_TOKEN_SPLIT = re.compile(r"[\s\"'`;|&<>()=,]+")
# A line that is not valid JSON still carries its escapes and punctuation.
_RAW_TOKEN_SPLIT = re.compile(r"[\s\"'`;|&<>()=,:\\{}\[\]]+")
_JSON_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|([\"\\/bfnrt]))")
_JSON_SIMPLE_ESCAPES = {"b": " ", "f": " ", "n": "\n", "r": "\n", "t": "\t"}
# A directory a later relative operand in the same text may be read from.
_DIR_CHANGE = re.compile(r"(?:^|[\s;&|(])(?:cd|pushd)\s+[\"']?([^\s;&|)\"']+)")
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
                    if key in _CWD_KEYS and isinstance(value, str) and value:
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
        local = set(bases)
        if "cd" in text:
            for match in _DIR_CHANGE.finditer(text):
                local.update(self._absolute_bases(match.group(1), tuple(local)))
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
            is_call = obj.get("type") in _TOOL_CALL_TYPES or (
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


def _secret_value(key, value) -> bool:
    """A string stored under a secret-like key, as in ``{"DB_PASSWORD": "..."}``."""
    return (
        isinstance(key, str)
        and isinstance(value, str)
        and len(value) >= 4
        and bool(SECRET_KEY_RE.search(key))
    )


def _walk_redact(obj, counts: Counter):
    if isinstance(obj, str):
        return redact_text(obj, counts)
    if isinstance(obj, dict):
        clean = {}
        for key, value in obj.items():
            if _secret_value(key, value) and not MARKER_RE.fullmatch(value):
                counts["env_secret"] += 1
                clean[redact_text(key, counts)] = marker("env_secret", value)
            else:
                clean[redact_text(key, counts)] = _walk_redact(value, counts)
        return clean
    if isinstance(obj, list):
        return [_walk_redact(v, counts) for v in obj]
    return obj


def _residual_secret_value(obj) -> bool:
    """Pass two for structured data: a secret-like key holding anything but a marker."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if _secret_value(key, value) and not MARKER_RE.fullmatch(value):
                return True
            if _residual_secret_value(value):
                return True
    elif isinstance(obj, list):
        return any(_residual_secret_value(v) for v in obj)
    return False


def _walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_strings(v)


@dataclass
class SessionResult:
    status: str  # redacted | quarantined | skipped
    kind: str = ""
    bytes_in: int = 0
    bytes_out: int = 0
    lines: int = 0
    lines_unparsable: int = 0
    partial_left: bool = False
    redactions: Counter = field(default_factory=Counter)
    stats: Counter = field(default_factory=Counter)


PARTIAL_PREFIX = ".partial-"


def _open_sink(fd: int):
    """The binary file object a copy is written through (a seam for tests)."""
    return os.fdopen(fd, "wb")


def _create_file(dir_fd: int, name: str) -> int:
    """A new file in a run's own folder: never follows a link, never overwrites."""
    return os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=dir_fd,
    )


def _remove(dir_fd: int, name: str) -> bool:
    """Remove ``name`` from the folder; True when it is gone afterwards."""
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    except OSError:
        pass
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


@dataclass(frozen=True)
class Destination:
    """Where one session's copy goes: a name inside a folder this run created."""

    dir_fd: int
    name: str


def redact_session(
    path: Path,
    dest: Destination | None,
    matcher: CredentialMatcher,
) -> SessionResult:
    """Redact one transcript, writing its copy to ``dest`` when one is given.

    With no ``dest`` (a counts-only run) nothing is written at all. Otherwise
    the copy is written to ``.partial-<name>`` in the run's own folder and
    linked to ``<name>`` only after the whole session passed and the file
    closed cleanly. Every other outcome, including an error raised while
    flushing or closing the copy and an interruption, removes the partial and
    reports the session as not redacted. A partial that cannot be removed is
    flagged in ``partial_left`` and fails the run.
    """
    result = SessionResult(status="redacted")
    partial = None
    sink = None
    linked = False
    finished = False  # set only on the one path that ends in a pass
    try:
        if dest is not None:
            fd = _create_file(dest.dir_fd, PARTIAL_PREFIX + dest.name)
            # Named only once this run created it: cleanup never removes a
            # name the run did not create.
            partial = PARTIAL_PREFIX + dest.name
            try:
                sink = _open_sink(fd)
            except BaseException:
                os.close(fd)
                raise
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
                ending = b"\n" if raw.endswith(b"\n") else b""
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
                    clean = _walk_redact(obj, result.redactions)
                    if _residual_secret_value(clean):
                        result.status, result.kind = (
                            "quarantined",
                            "residual_env_secret",
                        )
                        return result
                    for text in _walk_strings(clean):
                        kind = second_pass(text, result.stats)
                        if kind:
                            result.status, result.kind = "quarantined", kind
                            return result
                    out = json.dumps(clean, ensure_ascii=False).encode(
                        "utf-8", "surrogatepass"
                    )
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
                    out = text.encode("utf-8", "surrogatepass")
                out += ending
                result.bytes_out += len(out)
                if sink is not None:
                    sink.write(out)
            complete = True
        finally:
            close(complete)
        if result.lines and not parsed_any:
            result.status, result.kind = "quarantined", "unparsable"
            return result
        if sink is not None:
            # Dropped before closing, so a close that raises is not retried
            # and the cleanup below still runs.
            closing, sink = sink, None
            closing.close()
            # A hard link, unlike a rename, refuses to replace an existing name.
            os.link(
                partial,
                dest.name,
                src_dir_fd=dest.dir_fd,
                dst_dir_fd=dest.dir_fd,
                follow_symlinks=False,
            )
            linked = True
        finished = True
        return result
    except (OversizedLine, DecompressError):
        result.status, result.kind = "quarantined", "unparsable"
        return result
    except Exception as exc:  # noqa: BLE001 - one bad session never stops the run
        result.status, result.kind = "quarantined", f"error_{type(exc).__name__}"
        return result
    finally:
        # Also runs on KeyboardInterrupt and SystemExit, which the handlers
        # above do not catch: the result is then not "redacted" either way.
        try:
            if sink is not None:
                closing, sink = sink, None
                closing.close()
        except Exception:  # noqa: BLE001 - the partial is removed below regardless
            finished = False
        finally:
            succeeded = finished and result.status == "redacted"
            if partial is not None and not _remove(dest.dir_fd, partial):
                result.partial_left = True
            if not succeeded:
                result.bytes_out = 0
                if result.status == "redacted":
                    result.status, result.kind = "quarantined", "interrupted"
                if linked and not _remove(dest.dir_fd, dest.name):
                    result.partial_left = True


# ---------------------------------------------------------------------------
# The run folder: created by the run, written only by it.
# ---------------------------------------------------------------------------


def inside_git_repo(path: Path) -> bool:
    probe = path.expanduser().resolve()
    for candidate in (probe, *probe.parents):
        if (candidate / ".git").exists():
            return True
    return False


def check_output_dir(output: Path, inputs: list[Path]) -> Path:
    """Refuse an output folder the run cannot own; the resolved path otherwise.

    The folder must not exist, or must be an empty real directory: never a
    link, never a folder holding anything, so no earlier run's copy can be
    mixed with this run's and no planted link can redirect a write. Checked
    before any input is read; ``RunFolder.claim`` checks again on the folder
    it actually opens.
    """
    expanded = output.expanduser()
    if os.path.islink(expanded):
        raise RedactorError("refusing to write output into a symbolic link")
    if os.path.lexists(expanded):
        if not expanded.is_dir():
            raise RedactorError("refusing to write output: it exists and is not a folder")
        try:
            with os.scandir(expanded) as entries:
                holds_anything = any(entries)
        except OSError:
            raise RedactorError(
                "refusing to write output: the folder could not be read"
            ) from None
        if holds_anything:
            raise RedactorError(
                "refusing to write output into a folder that is not empty; "
                "every run needs a new or empty folder of its own"
            )
    resolved = expanded.resolve()
    if inside_git_repo(resolved):
        raise RedactorError("refusing to write output inside a git repository")
    for item in inputs:
        root = item.expanduser().resolve()
        if root.is_dir() and (resolved == root or root in resolved.parents):
            raise RedactorError("refusing to write output inside an input folder")
    return resolved


def default_output(root: Path | None = None) -> Path:
    """A new timestamped run folder under the default root."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    base = (DEFAULT_ROOT if root is None else root).expanduser()
    return base / f"run-{stamp}-{os.urandom(3).hex()}"


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class RunFolder:
    """The one folder a run writes into, held open by descriptor.

    Every write is made relative to this descriptor: each harness subfolder is
    created by this run (``mkdir`` that fails if the name exists) and opened
    without following links, and each file is created exclusively without
    following links. A name planted after the checks therefore makes the
    write fail rather than land somewhere else.
    """

    def __init__(self, path: Path, fd: int):
        self.path = path
        self.fd = fd
        self._subfolders: dict[str, int] = {}

    @classmethod
    def claim(cls, path: Path) -> "RunFolder":
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass  # an empty real directory is allowed; checked on the descriptor
        try:
            fd = os.open(path, _DIR_FLAGS)
        except OSError:
            raise RedactorError(
                "refusing to write output: the folder could not be opened as a real directory"
            ) from None
        if os.listdir(fd):
            os.close(fd)
            raise RedactorError(
                "refusing to write output into a folder that is not empty; "
                "every run needs a new or empty folder of its own"
            )
        return cls(path, fd)

    def subfolder(self, name: str) -> int:
        fd = self._subfolders.get(name)
        if fd is None:
            try:
                os.mkdir(name, 0o700, dir_fd=self.fd)
                fd = os.open(name, _DIR_FLAGS, dir_fd=self.fd)
            except OSError:
                raise RedactorError(
                    "the output folder changed during the run; stopping"
                ) from None
            self._subfolders[name] = fd
        return fd

    def close(self) -> None:
        for fd in self._subfolders.values():
            os.close(fd)
        self._subfolders.clear()
        os.close(self.fd)


def network_modules_loaded() -> list[str]:
    return sorted(m for m in NETWORK_MODULES if m in sys.modules)


# ---------------------------------------------------------------------------
# A run and its report.
# ---------------------------------------------------------------------------

REPORT_NAME = "report.json"


def _empty_bucket() -> dict:
    return {
        "sessions_seen": 0,
        "redacted": 0,
        "quarantined": 0,
        "quarantine_kinds": {},
        "skipped": 0,
        "skip_kinds": {},
        "bytes_in": 0,
        "bytes_out": 0,
        "lines": 0,
        "lines_unparsable": 0,
        "redactions_by_kind": {},
        "hex_runs_exempted": 0,
        "wall_time_s": 0.0,
    }


def run(
    inputs: list[Path],
    output: Path,
    *,
    sample: int | None = None,
    seed: int | None = None,
    counts_only: bool = False,
) -> dict:
    """Redact every transcript under ``inputs`` into the new run folder ``output``.

    The folder holds this run's copies (none with ``counts_only``) and its
    counts-only report, ``report.json``, written last: a folder without one
    is from a run that did not finish. Returns the report.
    """
    matcher = CredentialMatcher(load_credential_globs(), load_template_suffixes())
    output = check_output_dir(output, inputs)
    paths = discover(inputs)
    if sample is not None:
        paths = random.Random(seed).sample(paths, min(sample, len(paths)))
    folder = RunFolder.claim(output)
    try:
        report = _process(paths, folder, matcher, counts_only)
        report["sample"] = sample
        write_report(report, folder)
    finally:
        folder.close()
    return report


def _process(paths, folder: RunFolder, matcher, counts_only: bool) -> dict:
    started = time.monotonic()
    report: dict = {
        "harnesses": {},
        "quarantined_sessions": [],
        "notices": [],
        "partial_copies_left": 0,
        "counts_only": counts_only,
    }
    used_names: set[str] = set()
    for path in paths:
        harness = harness_of(path)
        bucket = report["harnesses"].setdefault(harness, _empty_bucket())
        sid = session_id(path)
        dest = None
        if not counts_only:
            name = sid
            while name in used_names:
                name += "x"
            used_names.add(name)
            dest = Destination(folder.subfolder(harness), f"{name}.jsonl")
        t0 = time.monotonic()
        result = redact_session(path, dest, matcher)
        bucket["wall_time_s"] = round(bucket["wall_time_s"] + time.monotonic() - t0, 3)
        bucket["sessions_seen"] += 1
        bucket["bytes_in"] += result.bytes_in
        bucket["bytes_out"] += result.bytes_out
        bucket["lines"] += result.lines
        bucket["lines_unparsable"] += result.lines_unparsable
        bucket["hex_runs_exempted"] += result.stats["hex_runs_exempted"]
        report["partial_copies_left"] += int(result.partial_left)
        for kind, n in result.redactions.items():
            bucket["redactions_by_kind"][kind] = (
                bucket["redactions_by_kind"].get(kind, 0) + n
            )
        if result.status == "redacted":
            bucket["redacted"] += 1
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
    if report["partial_copies_left"]:
        report["notices"].append(
            "partial_copies_left: a partial copy could not be removed; do not use this run folder"
        )
    report["wall_time_s"] = round(time.monotonic() - started, 3)
    return report


def write_report(report: dict, folder: RunFolder) -> None:
    fd = _create_file(folder.fd, REPORT_NAME)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
        handle.write("\n")


def format_report(report: dict) -> str:
    lines = []
    for harness in sorted(report["harnesses"]):
        b = report["harnesses"][harness]
        lines.append(
            f"{harness}: seen={b['sessions_seen']} redacted={b['redacted']} quarantined={b['quarantined']} "
            f"skipped={b['skipped']} bytes_in={b['bytes_in']} bytes_out={b['bytes_out']} "
            f"lines={b['lines']} lines_unparsable={b['lines_unparsable']} wall_time_s={b['wall_time_s']}"
        )
        if b["quarantine_kinds"]:
            lines.append(
                f"  quarantine_kinds={json.dumps(b['quarantine_kinds'], sort_keys=True)}"
            )
        if b["redactions_by_kind"]:
            lines.append(
                f"  redactions_by_kind={json.dumps(b['redactions_by_kind'], sort_keys=True)}"
            )
    for q in report["quarantined_sessions"]:
        lines.append(f"quarantined: {q['kind']} {q['session_id']}")
    if report.get("partial_copies_left"):
        lines.append(f"partial_copies_left={report['partial_copies_left']}")
    lines.extend(f"notice: {n}" for n in report["notices"])
    lines.append(f"total wall_time_s={report['wall_time_s']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "inputs", nargs="+", type=Path, help="transcript files or folders of them"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="a new or empty folder for this run only "
        f"(default: a new run-<time> folder under {DEFAULT_ROOT})",
    )
    parser.add_argument(
        "--sample", type=int, default=None, help="process N random sessions only"
    )
    parser.add_argument("--seed", type=int, default=None, help="seed for --sample")
    parser.add_argument(
        "--counts-only",
        action="store_true",
        help="keep no redacted copies, only the report",
    )
    args = parser.parse_args(argv)
    loaded = network_modules_loaded()
    if loaded:
        print(
            f"refusing to run: network module loaded ({', '.join(loaded)})",
            file=sys.stderr,
        )
        return 2
    output = args.output if args.output is not None else default_output()
    try:
        report = run(
            args.inputs,
            output,
            sample=args.sample,
            seed=args.seed,
            counts_only=args.counts_only,
        )
    except RedactorError as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - never echo a message that might hold text
        print(f"failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(format_report(report))
    print(f"report written: {output.name}/{REPORT_NAME}")
    return 1 if report["partial_copies_left"] else 0


if __name__ == "__main__":
    sys.exit(main())
