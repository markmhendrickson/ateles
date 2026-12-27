#!/usr/bin/env python3
"""PreToolUse hook — block Gmail writes that can SEND without operator approval.

The hazard (observed 2026-07-08, recurred 2026-07-31): `gws gmail users drafts
update` is NOT a safe staging operation. Re-supplying `raw` + `threadId` on an
update can consume the draft and deliver it — the message leaves without any
explicit send command. On 2026-07-31 a reply to an external contact was created
as a draft, reported to the operator as staged and unsent, and then sent by a
later `drafts update` when the operator asked for edits. The operator had given
no send approval.

The standing rule is that sending on the operator's behalf requires an explicit
per-message yes in chat. Instructions alone did not hold that line: the guidance
existed in memory (feedback_gws_draft_update_can_send) and was skipped anyway,
because the send is a side effect of an operation that reads as safe.

This hook makes the failure structurally impossible rather than
instruction-dependent. It blocks, at PreToolUse:

  - `gws gmail users drafts update`  — the misfiring call. Operator ruling
    2026-09-25: updating a staged draft in place (same id) is allowed, gated
    on this same per-message override below — that per-command approval is
    what makes the in-place edit safe, not rebuilding a new draft.
  - `gws gmail users drafts send`    — an explicit send, still operator-gated.
  - `gws gmail users drafts delete`  — permanently removes a draft.
  - `gws gmail users messages send`  — likewise.
  - `gws gmail +send` / `+reply` / `+reply-all` / `+forward` — helper wrappers
    that deliver.
  - Interpreter and executable script files containing Gmail send/delete calls
    or assignments to the override name.

Explicitly NOT covered (allowed):
  - `gws gmail users drafts create` / `get` / `list` — staging and reads.
  - All Gmail reads (`+read`, `messages list`, `messages get`, `threads get`).
  - Every non-Gmail `gws` service (calendar, drive, sheets, ...).

The original command check splits on `&&`, `;`, `|`, and newlines even inside
quotes, then checks every segment. Script launches get an additional inspection.

Approval flow: when the operator HAS approved this specific message in chat,
prefix ATELES_ALLOW_GMAIL_SEND=1 to that one invocation, e.g.

    ATELES_ALLOW_GMAIL_SEND=1 gws gmail users messages send --params ... --json ...

That keeps the gate on by default while leaving an explicit, auditable path for
an approved send.

The override is recognised ONLY as an inline prefix on the gated segment
itself. An exported/ambient ATELES_ALLOW_GMAIL_SEND is deliberately ignored:
honouring it would let one `export` silently approve every send for the rest of
the session, which is the "approval carries forward" failure this gate exists to
close. Approval is per message, so the override is re-typed per command.

This is a tripwire, not a security boundary: dynamic command construction,
aliases, sourced variables, unrecognized wrappers, files beyond the scan limit,
and unreadable files can escape inspection. Lists joined from parts, names
built at run time, and modules launched with `-m` are not inspected. Fail-open:
any error or unparseable input → exit 0 (never block a session on our own bug).
Comment lines, docstrings and prints of plain text are not inspected.
"""
from __future__ import annotations  # keeps the hook loading on Python 3.9

import ast
import json
import re
import shlex
import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import read_hook_input  # noqa: E402

OVERRIDE_ENV = "ATELES_ALLOW_GMAIL_SEND"

# Script inspection matches only consecutive words of one invocation. The
# command check below retains main's broader word-order matching.
SEP = r"[\s\[\],'\"]+"
SCRIPT_PATTERNS = [
    (
        re.compile(rf"\bgws{SEP}gmail{SEP}users{SEP}drafts{SEP}update\b"),
        "drafts update",
        "`drafts update` can CONSUME the draft and send it — this is the call that "
        "delivered an unapproved reply on 2026-07-31. Operator ruling 2026-09-25: "
        "updating a staged draft in place (same id) is allowed once the operator has "
        "approved THIS message — re-run with the override prefixed inline, exactly as "
        "below. An exported/ambient override does not count.",
    ),
    (
        re.compile(rf"\bgws{SEP}gmail{SEP}users{SEP}drafts{SEP}delete\b"),
        "drafts delete",
        "This permanently deletes a draft.",
    ),
    (
        re.compile(rf"\bgws{SEP}gmail{SEP}users{SEP}drafts{SEP}send\b"),
        "drafts send",
        "This delivers the draft.",
    ),
    (
        re.compile(rf"\bgws{SEP}gmail{SEP}users{SEP}messages{SEP}send\b"),
        "messages send",
        "This delivers a message.",
    ),
    (
        re.compile(rf"\bgws{SEP}gmail{SEP}\+(?:send|reply-all|reply|forward)\b"),
        "gmail helper send",
        "The `+send`/`+reply`/`+reply-all`/`+forward` helpers deliver mail.",
    ),
]

# Main's command patterns match these words in order, even when options or
# other text appear between them. Searching one word at a time avoids the
# pathological backtracking of chained `.*` on long commands.
COMMAND_WORDS = [
    (("gws", "gmail", "users", "drafts", "update"), "drafts update"),
    (("gws", "gmail", "users", "drafts", "delete"), "drafts delete"),
    (("gws", "gmail", "users", "drafts", "send"), "drafts send"),
    (("gws", "gmail", "users", "messages", "send"), "messages send"),
    (("gws", "gmail", "+"), "gmail helper send"),
]
WORD = {word: re.compile(rf"\b{word}\b") for words, _ in COMMAND_WORDS for word in words if word != "+"}
WORD["+"] = re.compile(r"\+(?:send|reply-all|reply|forward)\b")
COMMAND_EXPLANATIONS = {label: why for _, label, why in SCRIPT_PATTERNS}
SEGMENT_SPLIT = re.compile(r"&&|[;\n|]")


def in_order(text: str, words: tuple[str, ...]) -> bool:
    at = 0
    for word in words:
        found = WORD[word].search(text, at)
        if not found:
            return False
        at = found.end()
    return True

# Commands that merely CARRY the pattern as text rather than invoking it: a
# commit message documenting the hazard, a grep for it. Matching those blocks
# work that sends nothing — the first casualty was this hook's own commit.
#
# This list must contain ONLY commands that cannot themselves execute another
# command. Interpreters (`python -c`, `node -e`, `bash -c`, `perl -e`, `ruby
# -e`) and heredoc-consuming readers (`cat`) were in an earlier revision and
# were live bypasses: `python3 -c '<gated command>'` sailed through, because
# the leader was exempt and the pattern rode along as its argument. An
# adversarial pass caught it (see test_gmail_send_gate.py). Do not add an
# executor here.
TEXT_BEARING_LEADERS = re.compile(
    r"^(?:git\s+(?:commit|tag|notes)|echo|printf|grep|rg|"
    r"gh\s+(?:pr|issue|release))\b"
)

# An override must PREFIX the sending segment itself (optionally after `env`),
# which is the documented usage. Anchored at the segment start so an override
# on an unrelated earlier segment cannot vouch for a later send.
OVERRIDE_PREFIX = re.compile(rf"^(?:env\s+)?{OVERRIDE_ENV}=1\b")
SCRIPT_RUNNERS = {"python", "python3", "node", "ruby", "perl", "bash", "sh", "zsh"}
SCRIPT_LIMIT = 1024 * 1024
REST_ACTION = re.compile(
    r"/gmail/v1/users/[^\s'\"]+/(?:messages/send|drafts/send)\b"
    r"|/gmail/v1/users/[^\s'\"]+/drafts/[^\s'\"/?]+",
    re.IGNORECASE,
)
CLIENT_ACTION = re.compile(
    r"\.drafts\(\)\.delete\b|\.drafts\(\)\.send\b|\.messages\(\)\.send\b"
    r"|\bdrafts\.delete\b|\bmessages\.send\b"
)
OVERRIDE_ASSIGNMENT = re.compile(
    rf"(?:\b(?:os\.)?(?:environ|env)\s*\[\s*['\"]{OVERRIDE_ENV}['\"]\s*\]\s*="
    rf"|['\"]{OVERRIDE_ENV}['\"]\s*:"
    rf"|\b(?:(?:os\.)?(?:environ|env)\.update|dict)\s*\(\s*{OVERRIDE_ENV}\s*="
    rf"|\b(?:(?:os\.)?(?:environ|env)\.setdefault|(?:os\.)?putenv|setenv)\s*\(\s*['\"]{OVERRIDE_ENV}['\"]"
    rf"|\bprocess\.env\.{OVERRIDE_ENV}\s*="
    rf"|^\s*(?:(?:export|env)\s+)?{OVERRIDE_ENV}=)",
    re.MULTILINE,
)
NESTED_OVERRIDE_ASSIGNMENT = re.compile(
    rf"[\(,]\s*{OVERRIDE_ENV}\s*=\s*(?:['\"]|str\s*\()"
)
HELPER_ACTION = re.compile(
    rf"\bgws\s*\(\s*\[?\s*['\"]gmail['\"]{SEP}"
    rf"(?:['\"]users['\"]{SEP}['\"]drafts['\"]{SEP}['\"](?:send|update|delete)['\"]"
    rf"|['\"]users['\"]{SEP}['\"]messages['\"]{SEP}['\"]send['\"]"
    rf"|['\"]\+(?:send|reply-all|reply|forward)['\"])",
)
SCRIPT_LAUNCH = re.compile(
    r"(?<![\w./-])(?:python\d*(?:\.\d+)?|node|ruby|perl|bash|sh|zsh|uv|"
    r"source|timeout|caffeinate|env|nohup|time)\b"
    r"|(?<!\w)(?:\./|[\w.-]+/)[\w./-]+"
)
PLAIN_NODES = (
    ast.Constant, ast.JoinedStr, ast.FormattedValue, ast.Name, ast.Attribute,
    ast.Load, ast.keyword,
)


def without_comments(source):
    """Script text without blank lines and lines that hold only a comment."""
    return "\n".join(line for line in source.splitlines() if line.strip() and not line.lstrip().startswith("#"))


def _is_inactive(node):
    """Whether a statement is a docstring, or a print of plain text and names."""
    if not isinstance(node, ast.Expr):
        return False
    value = node.value
    if isinstance(value, ast.Constant):
        return isinstance(value.value, str)
    return (
        isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "print"
        and all(isinstance(part, PLAIN_NODES) for item in [*value.args, *value.keywords] for part in ast.walk(item))
    )


def active_text(source):
    """Python text without comment lines, docstrings and prints of plain text.

    Python's own parser finds them. Text it cannot parse, such as a shell
    script, is inspected whole apart from its comment lines.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
        found = [node for node in ast.walk(tree) if _is_inactive(node)]
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return without_comments(source)
    lines = [line.encode() for line in re.split(r"\r\n|\r|\n", source)]
    for node in sorted(found, key=lambda item: (item.lineno, item.col_offset), reverse=True):
        first, last = node.lineno - 1, node.end_lineno - 1
        kept = lines[first][:node.col_offset], lines[last][node.end_col_offset:]
        lines[first:last + 1] = [b"".join(kept)] + [b""] * (last - first)
    return without_comments(b"\n".join(lines).decode())


def log(msg: str) -> None:
    """Local rather than imported: the shared helper's `log` hardcodes a
    `[session-integrity]` prefix, which would mislabel this gate's diagnostics
    as coming from a different subsystem. `read_hook_input` IS shared (see the
    import above) since its stdin/fail-open semantics are identical."""
    try:
        print(f"[gmail_send_gate] {msg}", file=sys.stderr)
    except Exception:  # noqa: BLE001 — logging must never block
        pass


def deny(reason: str) -> int:
    """Emit a PreToolUse deny and block."""
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        )
    )
    return 2


def guidance(label: str, why: str) -> str:
    if label == "script override assignment":
        return (
            "Refused: a script cannot set its own Gmail send override. "
            "Remove the assignment. Only an inline prefix on the command "
            "segment can record an operator-approved action."
        )
    return (
        f"Refused: `{label}` can send mail or permanently delete a draft without an "
        f"explicit approval.\n\n{why}\n\n"
        f"Sending requires a per-message yes from the operator in chat — approval for "
        f"one message never carries to the next. Once the operator has approved THIS "
        f"message, re-run the command with the override prefixed:\n"
        f"  {OVERRIDE_ENV}=1 <the same command>\n\n"
        f"Background: ateles memory `feedback_gws_draft_update_can_send` "
        f"(hazard 2026-07-08, recurred 2026-07-31)."
    )


def _join_line_continuations(command: str) -> str:
    r"""Fold `\<newline>` sequences so a continued command stays ONE segment.

    Without this, `gws gmail users messages \<newline> send ...` splits on the
    newline into two segments, neither of which matches — a live bypass found
    by an adversarial pass. A backslash-newline is shell line continuation, not
    a command separator.
    """
    return re.sub(r"\\[ \t]*\n", " ", command)


def _command_hit(command: str):
    """Apply main's command gate before inspecting any script launches."""
    for segment in SEGMENT_SPLIT.split(_join_line_continuations(command)):
        normalized = " ".join(segment.split())
        if not normalized or TEXT_BEARING_LEADERS.match(normalized):
            continue
        for words, label in COMMAND_WORDS:
            if in_order(normalized, words):
                if OVERRIDE_PREFIX.match(normalized):
                    log(f"inline override prefixes this {label}; allowing")
                    break
                return label, COMMAND_EXPLANATIONS[label]
    return None


def _segments(command: str):
    """Split shell separators to locate script launches."""
    command = _join_line_continuations(command)
    start = 0
    quote = None
    escaped = False
    index = 0
    while index < len(command):
        char = command[index]
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif char in {"'", '"'}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
        elif quote is None and (char in ";\n|" or command[index:index + 2] == "&&"):
            yield command[start:index]
            if command[index:index + 2] == "&&":
                index += 1
            start = index + 1
        index += 1
    yield command[start:]


def _script_source(segment: str, cwd: Path) -> str | None:
    """Return inline code or a bounded script file for an interpreter segment."""
    try:
        words = shlex.split(segment)
    except ValueError:
        return None
    while words:
        if words[0] in {"env", "nohup", "time", "caffeinate"}:
            words.pop(0)
            if words and words[0] == "-u" and len(words) > 1:
                words = words[2:]
            while words and words[0] in {"-i", "-d", "-s", "-w"}:
                words.pop(0)
        elif re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]):
            words.pop(0)
        elif words[0] == "timeout" and len(words) > 1:
            words.pop(0)
            if words[:1] == ["-k"] and len(words) > 2:
                words = words[2:]
            words = words[1:]
        elif words[:2] == ["uv", "run"]:
            words = words[2:]
        else:
            break
    if not words:
        return None
    runner = words[0] if words[0] == "." else Path(words[0]).name
    args = words[1:]
    if runner in SCRIPT_RUNNERS or re.fullmatch(r"python\d+(?:\.\d+)?", runner):
        index = 0
        while index < len(args):
            arg = args[index]
            if arg in {"-c", "-e"}:
                return args[index + 1] if index + 1 < len(args) else None
            if arg == "-m":
                return None
            if arg in {"-W", "-X"}:
                index += 2
                continue
            if arg.startswith("-"):
                index += 1
                continue
            if arg == "--":
                index += 1
                continue
            path = cwd / arg.rstrip(")`};")
            break
        else:
            return None
    elif runner in {"source", "."} and args:
        path = cwd / args[0].rstrip(")`};")
    elif runner.endswith(".py") and len(words) > 0:
        path = cwd / words[0].rstrip(")`};")
    elif "/" in words[0]:
        path = cwd / words[0].rstrip(")`};")
    else:
        return None
    try:
        with path.open("rb") as script:
            source = script.read(SCRIPT_LIMIT + 1)
        if len(source) > SCRIPT_LIMIT:
            log(f"warning: script exceeds 1 MB scan limit: {path}")
            source = source[:SCRIPT_LIMIT]
        text = source.decode("utf-8", errors="replace")
        if runner not in SCRIPT_RUNNERS and not re.fullmatch(r"python\d+(?:\.\d+)?", runner) and runner not in {"source", "."} and not runner.endswith(".py") and not text.startswith("#!"):
            return None
        return text
    except OSError as exc:
        log(f"warning: cannot read script {path}: {exc.strerror or exc}")
        return None


def _script_hit(source: str):
    """Find self-approval or a Gmail destructive action in active script text."""
    if _text_hit(without_comments(source)) is None:
        return None  # parse only a script that would be refused
    return _text_hit(active_text(source))


def _text_hit(active_lines: str):
    if OVERRIDE_ASSIGNMENT.search(active_lines) or NESTED_OVERRIDE_ASSIGNMENT.search(active_lines):
        return "script override assignment", "A script cannot set its own send approval override."
    if re.search(r"\bgws\b", active_lines) and HELPER_ACTION.search(active_lines):
        return "Gmail helper call", "This script can send mail or delete a draft."
    for pattern, label, why in SCRIPT_PATTERNS:
        if pattern.search(active_lines):
            return label, why
    for match in REST_ACTION.finditer(active_lines):
        route = match.group().lower()
        call_starts = list(re.finditer(
            r"(?:requests\.\w+|urllib\.request\.Request|Request)\s*\(",
            active_lines[max(0, match.start() - 500):match.start()], re.IGNORECASE,
        ))
        call_start = max(0, match.start() - 500) + call_starts[-1].start() if call_starts else -1
        call_end = active_lines.find(")", match.end())
        call = active_lines[call_start:call_end + 1] if call_start >= 0 and call_end >= 0 else ""
        if route.endswith("/send") or re.match(r"requests\.delete\s*\(", call, re.IGNORECASE) or (
            call and re.search(r"(?:\bmethod\s*=\s*|\(\s*)['\"]DELETE['\"]", call, re.IGNORECASE)
        ):
            return "Gmail REST action", "This script can send mail or delete a draft."
    if CLIENT_ACTION.search(active_lines):
        return "Gmail client action", "This script can send mail or delete a draft."
    return None


def find_sending_call(command: str, cwd: Path | None = None):
    """Return (label, why) for the first unapproved sending segment, or None.

    The override is evaluated PER SEGMENT: it must prefix the sending segment
    itself. An override prefixing some earlier, unrelated segment does not
    vouch for a later send — otherwise
    `ATELES_ALLOW_GMAIL_SEND=1 echo ok && gws gmail ... send` would smuggle a
    send past the gate.
    """
    command_hit = _command_hit(command)
    if command_hit:
        return command_hit
    cwd = cwd or Path.cwd()
    for segment in _segments(command):
        normalized = " ".join(segment.split())
        if not normalized:
            continue
        # Script inspection keeps the text-bearing allowance for this segment.
        if TEXT_BEARING_LEADERS.match(normalized):
            continue
        cd_match = re.fullmatch(r"\s*cd\s+(.+?)\s*", segment)
        if cd_match:
            try:
                cwd = cwd / shlex.split(cd_match.group(1))[0]
            except (ValueError, IndexError):
                pass
            continue
        # Additive script inspection runs after the complete command check.
        # Candidate launches may be nested inside shell grouping or control flow.
        candidates = [segment]
        candidates.extend(segment[match.start():] for match in SCRIPT_LAUNCH.finditer(segment))
        for candidate in candidates:
            source = _script_source(candidate, cwd)
            if source is None:
                continue
            hit = _script_hit(source)
            if hit:
                label = hit[0]
                if label == "script override assignment":
                    return hit
                if OVERRIDE_PREFIX.match(normalized):
                    log(f"inline override prefixes this {label}; allowing")
                    break
                return hit
    return None


def main() -> int:
    payload = read_hook_input()  # shared helper; fail-open to {} on any error

    if payload.get("tool_name") != "Bash":
        return 0

    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str):
        return 0

    # The inline form (ATELES_ALLOW_GMAIL_SEND=1 gws ...) is the ONLY approval
    # path, evaluated per segment inside find_sending_call so it vouches solely
    # for the segment it prefixes.
    #
    # Deliberately absent: an ambient `os.environ[OVERRIDE_ENV]` check. That
    # would let a single `export` silently approve every send for the rest of
    # the session — the exact "approval carries forward" failure this gate
    # exists to close (see ateles#387). Approval is per message; the override
    # must be re-typed per command.
    cwd_value = payload.get("cwd")
    cwd = Path(cwd_value) if isinstance(cwd_value, str) and cwd_value else Path.cwd()
    hit = find_sending_call(command, cwd)
    if hit is None:
        return 0

    label, why = hit
    log(f"blocking {label}")
    return deny(guidance(label, why))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 — fail open, never break a session
        log(f"internal error, failing open: {exc}")
        sys.exit(0)
