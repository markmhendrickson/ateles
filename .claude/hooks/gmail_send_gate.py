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
  - Code run by an interpreter, or by its own path, that holds a Gmail send,
    update or delete or uses the override name. The code may be a file, stand in
    the command, or come through a heredoc, a pipe, a here-string or `<`.

Explicitly NOT covered (allowed):
  - `gws gmail users drafts create` / `get` / `list` — staging and reads.
  - All Gmail reads (`+read`, `messages list`, `messages get`, `threads get`).
  - Every non-Gmail `gws` service (calendar, drive, sheets, ...).

The original command check splits on `&&`, `;`, `|`, and newlines even inside
quotes, then checks every segment. Script launches get an additional inspection.
A script is looked up in every folder the command could be in: a `cd` may fail or
run in a subshell, so the folders before it count too.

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
unreadable files and environment files (`.env`, `x.env`, `.env.local`), which are
never opened, can escape inspection. Lists joined from parts, names
built at run time, modules launched with `-m`, and code that another program
hands over (`curl ... | bash`) are not inspected. Fail-open:
any error or unparseable input → exit 0 (never block a session on our own bug).

What is left out of a script before it is judged:
  - Python: comments, docstrings and prints of plain text.
  - Shell scripts: comments, as the shell reads them. After a `$'...'`, a `${...}`
    with more than a name, a backtick or a substitution in double quotes, the rest of the line counts.
  - JavaScript: nothing. Other languages: lines that start with `#`.
So an `echo` that quotes a sending call is refused.

The override's name anywhere else in a script counts as switching it on, except
where it is read (`$NAME`, `get(`) or cleared (`unset`, `pop(`, `env -u`). Giving it
an empty or off value, or only mentioning it in a text, is refused too.

What counts as a Gmail write in a script:
  - `gws gmail` send, reply, forward, draft update or draft delete, as text or
    as an argument list, with any options between the words or lines continued.
  - A client-library `drafts` update, delete or send, or `messages` send, with
    the resource and the action in one expression.
  - In a script that names Gmail's REST address: a `messages/send` or
    `drafts/send` path, or a path to one draft together with any DELETE or PUT
    request. That last test looks at the whole script, not at one call, so it
    does not depend on the client. A script that only reads that draft but
    deletes something else over HTTP is refused too.
"""
from __future__ import annotations  # keeps the hook loading on Python 3.9

import ast
import io
import json
import os
import re
import shlex
import sys
import tokenize
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import read_hook_input  # noqa: E402

OVERRIDE_ENV = "ATELES_ALLOW_GMAIL_SEND"
SELF_APPROVAL = "script override assignment"

# The words of each gated call, in order. The command check finds them with
# anything between them. In a script only options, each with or without a value,
# may stand between them.
GATED_CALLS = [
    (
        ("gws", "gmail", "users", "drafts", "update"),
        "drafts update",
        "`drafts update` can CONSUME the draft and send it — this is the call that "
        "delivered an unapproved reply on 2026-07-31. Operator ruling 2026-09-25: "
        "updating a staged draft in place (same id) is allowed once the operator has "
        "approved THIS message — re-run with the override prefixed inline, exactly as "
        "below. An exported/ambient override does not count.",
    ),
    (
        ("gws", "gmail", "users", "drafts", "delete"),
        "drafts delete",
        "This permanently deletes a draft.",
    ),
    (
        ("gws", "gmail", "users", "drafts", "send"),
        "drafts send",
        "This delivers the draft.",
    ),
    (
        ("gws", "gmail", "users", "messages", "send"),
        "messages send",
        "This delivers a message.",
    ),
    (
        ("gws", "gmail", "+"),
        "gmail helper send",
        "The `+send`/`+reply`/`+reply-all`/`+forward` helpers deliver mail.",
    ),
]

WORD = {word: re.compile(rf"\b{word}\b") for words, _, _ in GATED_CALLS for word in words if word != "+"}
WORD["+"] = re.compile(r"\+(?:send|reply-all|reply|forward)\b")
# What may follow each beginning of a gated call.
FOLLOWS = {
    words[:n]: [w[n] for w, _, _ in GATED_CALLS if w[:n] == words[:n]] for words, _, _ in GATED_CALLS for n in range(1, len(words))
}
# Parts of a call as a script writes it: as text, as an argument list, or
# through a `gws([...])` helper.
CALL_START = re.compile(r"\bgws\b(?:\s*\()?")
BETWEEN = re.compile(r"[\s\[\],'\"\\]+")
OPTION = re.compile(r"-[\w-]+")
SPACE = re.compile(r"[\s,]*")
VALUE_MARK = re.compile(r"\\?['\"]|\\.|[\s,()\[\]{}]")
CLOSES = {"(": ")", "[": "]", "{": "}"}
READ_LIMIT = 2_000_000
MAX_DEPTH = 30
SEGMENT_SPLIT = re.compile(r"&&|[;\n|]")


def in_order(text: str, words: tuple[str, ...]) -> bool:
    at = 0
    for word in words:
        found = WORD[word].search(text, at)
        if not found:
            return False
        at = found.end()
    return True


def _value_end(text: str, at: int, in_list: bool) -> int:
    """Where an option's value ends: at the next comma in a list, at the next space in text."""
    open_marks = []
    for found in VALUE_MARK.finditer(text, at):
        mark = found.group()
        inside = open_marks[-1] if open_marks else ""
        if inside and inside[-1] in "'\"":
            if mark == inside:
                open_marks.pop()
        elif mark[-1] in "'\"" and (len(mark) == 1 or not in_list):
            if not (open_marks or in_list or found.start() == at):
                return found.start()  # the quote that ends the whole text
            open_marks.append(mark)
        elif mark in CLOSES:
            open_marks.append(CLOSES[mark])
        elif open_marks and mark == inside:
            open_marks.pop()
        elif not open_marks and (mark in ",)]}" or (mark.isspace() and not in_list)):
            return found.start()
    return len(text)


def _next_word(text: str, at: int, begun: tuple[str, ...]):
    """The word at this place that carries the call on, and where it ends."""
    for word in FOLLOWS[begun]:
        found = WORD[word].match(text, at)
        if found:
            return word, found.end()
    return None


def script_call(text: str):
    """The first gated call in the text with only options between its words, as (label, why)."""
    seen, read = set(), 0
    for start in CALL_START.finditer(text):
        at, begun = start.end(), ("gws",)
        while (at, begun) not in seen:
            seen.add((at, begun))
            gap = BETWEEN.match(text, at)
            if not gap and text[at - 1] != "(":
                break
            at = gap.end() if gap else at
            word = _next_word(text, at, begun)
            if word:
                begun, at = (*begun, word[0]), word[1]
                if begun not in FOLLOWS:
                    return next((label, why) for words, label, why in GATED_CALLS if words == begun)
                continue
            option = OPTION.match(text, at)
            if not option:
                break
            begin, quote, after = at, text[at - 1], text[option.end():option.end() + 1]
            in_list = quote in "'\"" and after in (quote, "=")
            if in_list:
                at = _value_end(text, begin - 1, True)
            else:
                at = _value_end(text, option.end() + 1, False) if after == "=" else option.end()
            gap = BETWEEN.match(text, at)
            if gap and after != "=" and not (_next_word(text, gap.end(), begun) or OPTION.match(text, gap.end())):
                at = _value_end(text, SPACE.match(text, at).end(), in_list)
            read += at - begin
            if read > READ_LIMIT:
                return "gws call", "This script holds a gws call too tangled to follow."
    return None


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
CAT_HEREDOC = re.compile(r"\bcat[ \t]*<<-?[ \t]*(['\"]?)(\w+)\1[^\n|;&]*\n")
# Per interpreter: the option letters after which code stands, and those that take another value.
SCRIPT_RUNNERS = {
    "python": ("c", "WX"), "node": ("ep", "r"), "ruby": ("e", "rI"), "perl": ("eE", "MI"),
    "bash": ("c", "oO"), "sh": ("c", "oO"), "zsh": ("c", "oO"),
}
PYTHON = re.compile(r"python\d*(?:\.\d+)?")
HEREDOC = re.compile(r"(?<!<)<<-?[ \t]*(['\"]?)\\?([\w.-]+)\1")
STDIN = {"-", "/dev/stdin", "/dev/fd/0"}
UV_VALUE = {"--with", "--python", "-p", "--extra", "--group", "--env-file", "--project", "--directory"}
# A change of folder: `cd` or `pushd` with its options and its target, or the option of `env` or `uv`.
SHELL_WORD = r"""(?:\$\{\w+\}|"[^"]{0,1000}"|'[^']{0,1000}'|\\.|[^\s;|&<>(){}"'\\])+"""
FOLDER = re.compile(rf"(?<![\w./'\"-])(?:(cd|pushd)(?![\w./-])((?:\s+-[\w@-]*(?!\S))*)|-C|--chdir|--directory)(?:[\s=]*({SHELL_WORD}))?")
ASSIGNED = re.compile(rf"(?:^|[\s;(])([A-Za-z_]\w*)=({SHELL_WORD})")
ENV_FILE = re.compile(r"\.env(?:\.[\w-]+)*$", re.IGNORECASE)
MAX_FOLDERS, MAX_VALUE = 50, 4000
REDIRECT = re.compile(r"(?:\d*(?:<<<|<<-?|<|>>?)|&>>?)(.*)", re.DOTALL)
SCRIPT_LIMIT = 1024 * 1024
CODE_LIMIT = 5 * SCRIPT_LIMIT
LONG_COMMAND = "long command", "This command runs more code than can be inspected."
GMAIL_API = re.compile(r"gmail\.googleapis\.com|gmail/v1\b", re.IGNORECASE)
REST_SEND = re.compile(r"[/'\"`](?:messages|drafts)/send\b", re.IGNORECASE)
REST_DRAFT = re.compile(r"[/'\"`]drafts/", re.IGNORECASE)
REST_WRITE = re.compile(
    r"\.(?:delete|put)\s*\(|['\"`](?:delete|put)['\"`]"
    r"|(?:-X|--request)[\s=,'\"]*(?:delete|put)\b",
    re.IGNORECASE,
)
CLIENT_ACTION = re.compile(
    r"\bdrafts\(\s*\)\s*\.\s*(?:update|delete|send)\b"  # service.users().drafts().update(...)
    r"|\bdrafts\s*\.\s*(?:delete|send)\b"
    r"|\bmessages(?:\(\s*\))?\s*\.\s*send\b"
)
# `drafts.update(` is also how a plain dictionary is filled, so this form
# counts only on an object and in a script that mentions Gmail.
CLIENT_UPDATE = re.compile(r"\.\s*drafts\s*\.\s*update\b")
# Every use of the name counts as switching the override on, whatever value it gets,
# unless it is read or cleared: then one of these stands right before it.
OVERRIDE_NAME = re.compile(rf"{OVERRIDE_ENV}(?!\w)")
OVERRIDE_READ = re.compile(
    r"(?:\$|\$\{|\b(?:get|getenv|pop)\(\s*['\"]|\bunset[ \t]+|\benv[ \t]+-u[ \t]+)\Z"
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


def _filled_lines(text):
    """Text without blank lines, with continued lines joined."""
    return _join_line_continuations("\n".join(line for line in text.splitlines() if line.strip()))


def without_shell_lines(text):
    """Text without blank lines and `#` lines, with continued lines joined.

    Python's own comments are gone by now, so these are comment lines in a shell
    text. One with a quote in it may close the text, so it stays.
    """
    return _filled_lines("\n".join(line for line in text.splitlines() if not re.match(r"\s*#[^'\"]*\Z", line)))


HARD_QUOTES = re.compile(r"\$(?:['(]|\{(?!\w+\}))")


def without_comments(source, language):
    """Script text without blank lines and comments, for text that is not Python.

    Quotes are followed from line to line. A line that starts inside quotes, or on
    which they are hard to follow, is kept whole, so unclear text counts as code.
    """
    if language == "node":
        return _filled_lines(source)
    kept, quote = [], None
    for line in source.splitlines():
        if quote is None and line.lstrip().startswith("#"):
            continue
        at, unclear = 0, quote is not None or language != "shell"
        while at < len(line):
            char = line[at]
            if char == "\\" and quote != "'":
                at += 1
            elif quote:
                unclear = unclear or (quote == '"' and (char == "`" or HARD_QUOTES.match(line, at)))
                quote = None if char == quote else quote
            elif char == "`" or HARD_QUOTES.match(line, at) and not line.startswith("$(", at):
                unclear = True
                quote = "'" if line.startswith("$'", at) else None
                at += quote is not None
            elif char in "'\"":
                quote = char
            elif char == "#" and not unclear and line[at - 1] in " \t;&|" and line[at - 2:at - 1] != "\\":
                line = line[:at]
            at += 1
        kept.append(line)
    return _filled_lines("\n".join(kept))


def _python_comments(source):
    """Line and column of every comment in Python text."""
    readline = io.StringIO(source, newline=None).readline
    return [item.start for item in tokenize.generate_tokens(readline) if item.type == tokenize.COMMENT]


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


def active_text(source, language="python"):
    """Python text without comments, docstrings and prints of plain text.

    Python's own parser and tokenizer find them. From text they cannot read, and
    from other languages, only the comments are taken away.
    """
    if language != "python":
        return without_comments(source, language)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
        found = [node for node in ast.walk(tree) if _is_inactive(node)]
        comments = _python_comments(source) if "#" in source else []
    except (SyntaxError, ValueError, RecursionError, MemoryError, tokenize.TokenError):
        return without_comments(source, language)
    texts = re.split(r"\r\n|\r|\n", source)
    for row, column in comments:
        texts[row - 1] = texts[row - 1][:column]  # a comment ends its line, so nothing else moves
    lines = [line.encode() for line in texts]
    for node in sorted(found, key=lambda item: (item.lineno, item.col_offset), reverse=True):
        first, last = node.lineno - 1, node.end_lineno - 1
        kept = lines[first][:node.col_offset], lines[last][node.end_col_offset:]
        lines[first:last + 1] = [b"".join(kept)] + [b""] * (last - first)
    return without_shell_lines(b"\n".join(lines).decode())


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
    if label == SELF_APPROVAL:
        return (
            f"Refused: a script cannot set its own Gmail send override. Take {OVERRIDE_ENV} "
            "out of the script, also where it is only mentioned. Only an inline prefix "
            "on the command segment can record an operator-approved action."
        )
    if label.endswith("drafts delete"):
        return (
            f"Refused: `{label}` removes a draft for good, without an explicit approval."
            f"\n\n{why}\n\n"
            f"Deleting a draft for good requires a yes from the operator in chat for THIS "
            f"draft — approval for one draft never carries to the next. Once the operator "
            f"has approved this deletion, re-run the command with the override prefixed:\n"
            f"  {OVERRIDE_ENV}=1 <the same command>"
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
        for words, label, why in GATED_CALLS:
            if in_order(normalized, words):
                if OVERRIDE_PREFIX.match(normalized):
                    log(f"inline override prefixes this {label}; allowing")
                    break
                return label, why
    return None


def _segments(command: str):
    """Split at shell separators, as (start, text, whether a pipe leads into it)."""
    start = 0
    quote = None
    escaped = piped = False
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
            yield start, command[start:index], piped
            if command[index:index + 2] == "&&":
                index += 1
            piped = char == "|" != command[index - 1:index]
            start = index + (2 if command[index:index + 2] == "|&" else 1)
        index += 1
    yield start, command[start:], piped


def _closing(text: str, at: int) -> int:
    """Where the substitution that starts before `at` ends, or the end of the text."""
    open_marks = [")"]
    while at < len(text):
        char, mark = text[at], open_marks[-1]
        if char == "\\" and mark != "'":
            at += 1
        elif char == mark:
            open_marks.pop()
            if not open_marks:
                return at
        elif mark != "'":
            if char == '"' or (char == "'" and mark == ")"):
                open_marks.append(char)
            elif char == "(" and (mark == ")" or text[at - 1] == "$"):
                open_marks.append(")")
        at += 1
    return at


def _heredocs_as_text(text: str) -> str:
    """`cat <<X` texts taken out, or kept as an `echo` where the shell still expands them."""
    kept, at, unclosed = [], 0, set()
    for start in CAT_HEREDOC.finditer(text):
        word = start.group(2)
        if start.start() < at or word in unclosed:
            continue
        end = re.compile(rf"^[ \t]*{word}\b", re.MULTILINE).search(text, start.end())
        if end is None:
            unclosed.add(word)
            continue
        body = text[start.end():end.start()].replace('"', " ")
        kept += [text[at:start.start()], "cat", "" if start.group(1) else f'; echo "{body}"']
        at = end.end()
    return "".join(kept) + text[at:]


def _inner_commands(segment: str):
    """Commands a segment runs besides its own: substitutions, and what follows a lone `&`."""
    text = _heredocs_as_text(segment)
    at, quote, part = 0, None, None
    while at < len(text):
        char, pair = text[at], text[at:at + 2]
        if char == "\\" and quote != "'":
            at += 1
        elif quote == "'":
            quote = None if char == "'" else quote
        elif char == "`":
            end = re.compile(r"(?<!\\)`").search(text, at + 1)
            end = end.start() if end else len(text)
            if part is None:
                yield text[at + 1:end]
            at = end
        elif pair == "$(" or (quote is None and pair in {"<(", ">("}):
            end = _closing(text, at + 2)
            if part is None:
                yield text[at + 2:end]
            at = end
        elif char == '"':
            quote = None if quote else char
        elif quote is None and char == "'":
            quote = char
        elif quote is None and char == "&" and pair != "&>" and text[at - 1:at] not in {"<", ">"}:
            if part is not None:
                yield text[part:at]
            part = at + 1  # read as a command of its own, substitutions included
        at += 1
    if part is not None:
        yield text[part:]


def _heredocs(command: str):
    """The start, the line and the text of every heredoc."""
    found, line_end, at = [], -1, 0
    for start in HEREDOC.finditer(command):
        if line_end < start.start() < at:
            continue  # inside the text of the one before
        line_end = command.find("\n", start.end())
        if line_end < 0:
            break
        begin = max(line_end + 1, at)
        end = re.compile(rf"^[ \t]*{re.escape(start.group(2))}[ \t]*$", re.MULTILINE).search(command, begin)
        at = end.end() if end else len(command)
        line = command[command.rfind("\n", 0, start.start()) + 1:line_end]
        found.append((start.start(), line, command[begin:end.start() if end else at]))
    return found


def _language(runner: str, text: str = "") -> str:
    """The language a script runs in: python, shell, node, or other."""
    if runner not in {*SCRIPT_RUNNERS, "source", "."} and not PYTHON.fullmatch(runner):
        shebang = re.match(r"#!.*?\b(python|uv|bash|zsh|dash|ksh|sh|node)(?![a-z])", text)
        runner = "python" if runner.endswith(".py") else shebang.group(1) if shebang else ""
    if runner == "uv" or runner.startswith("python"):
        return "python"
    return "shell" if runner in {"bash", "zsh", "dash", "ksh", "sh", "source", "."} else "node" if runner == "node" else "other"


def _launched(segment: str):
    """What a segment starts, as (runner, inline code, script path).

    Without code and path, the runner reads its code from a pipe, a heredoc or a
    redirection, or the option that brings it is not known here.
    """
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
        elif re.fullmatch(r"[A-Za-z_]\w*=.*", words[0], re.DOTALL):
            words.pop(0)
        elif words[0] == "timeout" and len(words) > 1:
            words.pop(0)
            if words[:1] == ["-k"] and len(words) > 2:
                words = words[2:]
            words = words[1:]
        elif words[:2] == ["uv", "run"]:
            words = words[2:]
            while words and words[0].startswith("-") and words[0] != "-":
                words = words[2 if words[0] in UV_VALUE else 1:]
            words = ["python", *words] if words[:1] == ["-"] else words
        else:
            break
    if not words:
        return None
    runner, args = words[0] if words[0] == "." else Path(words[0]).name, iter(words[1:])
    known = SCRIPT_RUNNERS.get("python" if PYTHON.fullmatch(runner) else runner)
    if known is None:
        if runner in {"source", "."}:
            path = next(args, "")
            return runner, None, None if path in STDIN or path.startswith("<") else path
        return (runner, None, words[0]) if "/" in words[0] or runner.endswith(".py") else None
    brings_code, takes_value = known
    for arg in args:
        redirect = REDIRECT.fullmatch(arg)
        if arg.startswith("<(") or arg in STDIN or (arg == "-s" and _language(runner) == "shell"):
            break
        if redirect:
            if not redirect.group(1):
                next(args, "")
        elif arg in {"--eval", "--print"} or re.fullmatch(rf"-(?![{takes_value}])\w*[{brings_code}]", arg):
            return runner, next(args, ""), None
        elif joined := re.fullmatch(rf"(?:--(?:eval|print)=|-(?![{takes_value}])\w*?[{brings_code}])(.+)", arg, re.DOTALL):
            return runner, joined.group(1), None
        elif arg == "-m":
            return None
        elif re.fullmatch(rf"[-+]\w*[{takes_value}]", arg):
            next(args, "")
        elif not arg.startswith("-"):
            return runner, None, arg
    return runner, None, None


def _is_script(runner: str, text: str) -> bool:
    """Whether the runner is a known one or the text names its own; else a path is a program or a plain file."""
    return bool(runner in {*SCRIPT_RUNNERS, "source", "."} or PYTHON.fullmatch(runner) or runner.endswith(".py") or text.startswith("#!"))


def _read_script(path: Path, runner: str) -> str | None:
    """The first part of a script file, or None when it cannot be read, is a program or holds settings."""
    try:
        if ENV_FILE.search(path.name) or ENV_FILE.search(os.path.realpath(path)):
            return None
        with path.open("rb") as script:
            source = script.read(SCRIPT_LIMIT + 1)
    except (OSError, ValueError) as exc:
        log(f"warning: cannot read script {path}: {getattr(exc, 'strerror', None) or exc}")
        return None
    if len(source) > SCRIPT_LIMIT:
        log(f"warning: script exceeds 1 MB scan limit: {path}")
        source = source[:SCRIPT_LIMIT]
    text = source.decode("utf-8", errors="replace")
    return text if _is_script(runner, text) else None


def _expand(word: str, values: dict[str, str]) -> str:
    """The word with `~`, `$HOME`, `$PWD` and the variables this command sets filled in; others stay as written."""
    word = re.sub(r"""["'\\]""", "", word)
    word = re.sub(r"\$(?:(\w+)|\{(\w+)\})", lambda name: values.get(name.group(1) or name.group(2), name.group()), word)
    return values["HOME"] + word[1:] if re.match("~(?:/|$)", word) else word


def _follow(segment: str, folders: list[Path], values: dict[str, str]) -> list[Path]:
    """Every folder the shell can be in after this segment, the likely one first.

    Whether a `cd` succeeds, and whether it runs in a subshell, is not known here, so the earlier
    folders stay. A folder that does not exist now holds no script that could be read.
    """
    for change in FOLDER.finditer(segment):
        command, options, target = change.groups()
        if target is None and (command != "cd" or (options or "").endswith(" -")):
            continue  # `cd -` and a bare `pushd` go to a folder that is already known
        target = _expand(target or "~", values)
        reached = [Path(os.path.normpath(folder / target)) for folder in folders]
        folders = list(dict.fromkeys([*(folder for folder in reached if os.path.isdir(folder)), *folders]))
        if len(folders) > MAX_FOLDERS:
            log("warning: too many changes of folder to follow every one")
            folders = [*folders[:MAX_FOLDERS - 1], folders[-1]]
    return folders


def _sources(launched, folders: list[Path], values: dict[str, str], stages: list[str], fed):
    """The code a launch runs, as (text, language).

    `stages` are the parts of its pipe up to the launch itself. `fed` holds the line
    and the text of every heredoc, and whether it starts in this pipe, and the
    earlier parts of the command that write to a file.
    """
    runner, code, path = launched
    if code is not None:
        yield code, _language(runner)
        if "$(" not in code and "`" not in code:
            return
    if path is not None:
        path = Path(_expand(path.rstrip(")`};"), values))
        for line, text, here in fed:
            if path.name in line and not here and _is_script(runner, text):  # the command writes this script itself
                yield text, _language(runner, text)
        files = list(dict.fromkeys(folder / path for folder in folders))
        for file in [file for file in files if os.path.exists(file)] or files[:1]:
            text = _read_script(file, runner)
            if text is not None:
                yield text, _language(runner, text)
        return
    yield from ((text, _language(runner)) for _, text, here in fed if here and code is None)
    # What stands before `<` in the launch itself are its arguments, which are data.
    line = code or " | ".join([*stages[:-1], stages[-1].partition("<")[2]])
    yield line, "other"
    for word in re.findall(r"[^\s'\"<>|;&()`]+", line)[:200]:
        for file in dict.fromkeys(folder / _expand(word, values) for folder in folders):
            if len(word) < 1000 and os.path.isfile(file):
                yield _read_script(file, runner) or "", _language(runner)


def _script_hit(source: str, language: str = "python"):
    """Find self-approval or a Gmail destructive action in active script text."""
    texts = [source, re.sub(r"#[^\n]*", "", source)] if "#" in source else [source]
    if not any(_text_hit(_filled_lines(text)) for text in texts):
        return None  # parse only a script that could be refused
    return _text_hit(active_text(source, language))


def _sets_override(text: str) -> bool:
    """Whether the script uses the override's name other than to read or clear it."""
    for name in OVERRIDE_NAME.finditer(text):
        before = text[max(0, name.start() - 40):name.start()]
        if not OVERRIDE_READ.search(before) or before.endswith("${") and re.match(":?=", text[name.end():name.end() + 2]):
            return True
    return False


def _text_hit(active_lines: str):
    if _sets_override(active_lines):
        return SELF_APPROVAL, "A script cannot use the name of the send approval override."
    call = script_call(active_lines)
    if call:
        return call
    if GMAIL_API.search(active_lines) and (
        REST_SEND.search(active_lines) or (REST_DRAFT.search(active_lines) and REST_WRITE.search(active_lines))
    ):
        return "Gmail REST action", "This script can send mail, or update or delete a draft."
    if CLIENT_ACTION.search(active_lines) or (
        re.search("gmail", active_lines, re.IGNORECASE) and CLIENT_UPDATE.search(active_lines)
    ):
        return "Gmail client action", "This script can send mail, or update or delete a draft."
    return None


def find_sending_call(command: str, folders: list[Path] | None = None, values: dict[str, str] | None = None, depth: int = 0):
    """Return (label, why) for the first unapproved sending segment, or None.

    The override is evaluated PER SEGMENT: it must prefix the sending segment
    itself. An override prefixing some earlier, unrelated segment does not
    vouch for a later send — otherwise
    `ATELES_ALLOW_GMAIL_SEND=1 echo ok && gws gmail ... send` would smuggle a
    send past the gate.
    """
    if depth > MAX_DEPTH:
        return "nested command", "This command is nested too deeply to follow."
    command_hit = _command_hit(command)
    if command_hit:
        return command_hit
    folders = folders or [Path.cwd()]
    values = {"HOME": os.path.expanduser("~"), "PWD": ".", **(values or {})}
    command = _join_line_continuations(command)
    heredocs = _heredocs(command) if "<<" in command else []
    stages, begin, wrote, judged = [], 0, [], {}
    for start, segment, piped in _segments(command):
        stages, begin = ([*stages, segment], begin) if piped else ([segment], start)
        normalized = " ".join(segment.split())
        if not normalized:
            continue
        if ">" in segment or "tee " in segment:
            wrote.append((segment, " | ".join(stages), False))
        # The text of a text-bearing segment is not inspected, but what it runs is.
        for inner in _inner_commands(segment):
            hit = find_sending_call(inner, folders, values, depth + 1)
            if hit and (hit[0] == SELF_APPROVAL or not OVERRIDE_PREFIX.match(normalized)):
                return hit
        if TEXT_BEARING_LEADERS.match(normalized):
            continue
        values.update((name, _expand(value, values)[:MAX_VALUE]) for name, value in ASSIGNED.findall(segment))
        folders = _follow(segment, folders, values)
        if re.match(r"\s*(?:cd|pushd)\s", segment):
            continue  # its target is a folder, not a program
        # Additive script inspection runs after the complete command check.
        # Candidate launches may be nested inside shell grouping or control flow.
        candidates, size = [segment], 0
        for match in SCRIPT_LAUNCH.finditer(segment):
            size += len(segment) - match.start()
            if size > READ_LIMIT:
                log("warning: command too long to inspect every script launch")
                break
            candidates.append(segment[match.start():])
        for launched in map(_launched, candidates):
            if launched is None:
                continue
            fed = [(line, text, begin <= at < start + len(segment)) for at, line, text in heredocs]
            fed += [row for row in wrote if row[0] is not segment]
            for source, language in _sources(launched, folders, values, stages, fed):
                if (source, language) not in judged:
                    much = sum(len(text) for text, _ in judged) > CODE_LIMIT
                    judged[source, language] = LONG_COMMAND if much else _script_hit(source, language)
                hit = judged[source, language]
                if not hit and launched[1] is not None and language == "shell":
                    hit = find_sending_call(source, folders, values, depth + 1)  # inline shell code may start scripts itself
                if not hit:
                    continue
                if hit[0] == SELF_APPROVAL or not OVERRIDE_PREFIX.match(normalized):
                    return hit
                log(f"inline override prefixes this {hit[0]}; allowing")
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
    hit = find_sending_call(command, [cwd])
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
