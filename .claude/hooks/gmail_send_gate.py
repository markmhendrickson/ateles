#!/usr/bin/env python3
"""PreToolUse hook — block Gmail calls that send mail or delete a draft without operator approval.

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
  - `gws gmail users messages send`  — likewise.
  - `gws gmail +send` / `+reply` / `+reply-all` / `+forward` — helper wrappers
    that deliver.
  - `gws gmail users drafts delete`  — removes the draft for good.

Explicitly NOT covered (allowed):
  - `gws gmail users drafts create` / `get` / `list` — staging and reads.
  - All Gmail reads (`+read`, `messages list`, `messages get`, `threads get`).
  - Every non-Gmail `gws` service (calendar, drive, sheets, ...).

Compound commands (`&&`, `;`, `|`, newlines) are split into segments and
evaluated independently, so a send hidden after an innocuous first segment is
still caught.

Approval flow: when the operator HAS approved this specific message in chat,
prefix ATELES_ALLOW_GMAIL_SEND=1 to that one invocation, e.g.

    ATELES_ALLOW_GMAIL_SEND=1 gws gmail users messages send --params ... --json ...

That keeps the gate on by default while leaving an explicit, auditable path for
an approved send.

The override is recognised ONLY as an inline prefix on the gated segment
itself. An exported/ambient ATELES_ALLOW_GMAIL_SEND is deliberately ignored:
honouring it would let one `export` silently approve every send for the rest of
the session, which is the "approval carries forward" failure this gate exists to
close. Approval is per message, so the override is re-typed per command, and it
covers one gated call. A session has one open approval at a time; it ends with
its command, which runs in the foreground.

The gate checks the command line only. It does not read the files a command runs.

Malformed hook input and pass-recording errors remain fail-open; if the
classifier helper cannot load, relevant commands are refused.
"""
import json
import os
from datetime import datetime
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import read_hook_input  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
try:
    from gmail_gate import GATED_CALLS, ApprovalOpen, open_approval  # noqa: E402
    HELPER_ERROR = None
except Exception as exc:  # noqa: BLE001 — missing helper must refuse relevant commands
    GATED_CALLS = ()
    HELPER_ERROR = exc

OVERRIDE_ENV = "ATELES_ALLOW_GMAIL_SEND"

# The words of each gated call, in order, with anything between them. They are searched
# one after the other in a whitespace-normalized segment: one pattern joined with `.*`
# takes minutes on a long command that repeats the first words.
WORD = {word: re.compile(rf"\b{word}\b") for words, _, _ in GATED_CALLS for word in words if word != "+"}
WORD["+"] = re.compile(r"\+(?:send|reply-all|reply|forward)\b")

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
    r"gh\s+(?:pr|issue|release))(?=\s|$)"
)

# Where a command can start another one inside its segment. A text-bearing command runs what
# stands there, also in double quotes, and an override does not reach past it. Single quotes
# are not read, so a backtick in them counts too.
NESTED = re.compile(r"`|[$<>]\(|(?<![<>])&(?!>)")
# After a bracket was opened in an earlier segment, a closing one can end the text command.
NESTED_OR_CLOSED = re.compile(NESTED.pattern + r"|\)")

# A substitution of plain words, quoted or not, such as `$(date '+%F')`: it ends at its bracket,
# and what follows is text again. A `case` has closing brackets of its own, so it is not plain.
_PLAIN = r"\w\s.,:/%+=@~*?\-"
PLAIN_SUBSTITUTION = re.compile(rf"""\$\((?:[{_PLAIN}]|\$(?=\w)|'[{_PLAIN}"]*'|"[{_PLAIN}']*")*\)""")
NOT_PLAIN = re.compile(r"\b(?:gws|case)\b")

# An override must PREFIX the sending segment itself (optionally after `env`),
# which is the documented usage. Anchored at the segment start so an override
# on an unrelated earlier segment cannot vouch for a later send.
OVERRIDE_PREFIX = re.compile(
    rf"^(?:(?:\(|then\b|time\b|[A-Za-z_]\w*=\S+)\s*)*(?:env\s+)?{OVERRIDE_ENV}=1(?=\s|$)"
)


def _segments(command: str):
    """Split parts for pass counting, ignoring comments and heredoc bodies."""
    command = _join_line_continuations(command)
    lines = command.splitlines(keepends=True)
    visible = []
    delimiter = None
    quote = None
    ansi = False
    escaped = False
    for line in lines:
        if delimiter is not None:
            if line.rstrip("\n") == delimiter:
                delimiter = None
            visible.append("\n")
            continue
        cut = len(line)
        heredoc = None
        for at, char in enumerate(line):
            if escaped:
                escaped = False
            elif char == "\\" and (quote != "'" or ansi):
                escaped = True
            elif char == quote:
                quote = None
                ansi = False
            elif quote is None and char in "'\"":
                quote = char
                ansi = char == "'" and at > 0 and line[at - 1] == "$"
            elif char == "#" and quote is None and (at == 0 or line[at - 1].isspace()
                                                       or line[at - 1] in ";|&()"):
                cut = at
                break
            elif char == "<" and quote is None:
                marker = re.match(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1", line[at:])
                if marker:
                    heredoc = marker.group(2)
        head = line[:cut]
        if heredoc:
            delimiter = heredoc
        visible.append(head + ("\n" if cut < len(line) and line.endswith("\n") else ""))
    command = "".join(visible)
    start = 0
    quote = None
    ansi = False
    escaped = False
    index = 0
    while index < len(command):
        char = command[index]
        if escaped:
            escaped = False
        elif char == "\\" and (quote != "'" or ansi):
            escaped = True
        elif char == quote:
            quote = None
            ansi = False
        elif char in "'\"" and quote is None:
            quote = char
            ansi = char == "'" and index > 0 and command[index - 1] == "$"
        elif quote is None and char in ";\n|":
            yield command[start:index]
            if char == "|" and index + 1 < len(command) and command[index + 1] == "|":
                index += 1
            start = index + 1
        elif quote is None and command[index:index + 2] == "&&":
            yield command[start:index]
            index += 1
            start = index + 1
        index += 1
    yield command[start:]


def _is_background(segment: str) -> bool:
    """A bare shell ampersand backgrounds a command, including before another command."""
    quote = None
    escaped = False
    for index, char in enumerate(segment):
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif char == quote:
            quote = None
        elif char in "'\"" and quote is None:
            quote = char
        elif (char == "&" and quote is None and
              (index == 0 or segment[index - 1] not in "&<>") and
              (index + 1 == len(segment) or segment[index + 1] not in "&>")):
            return True
    return False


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
    if label == "drafts delete":
        return (
            f"Refused: `{label}` removes a draft for good, without an explicit approval."
            f"\n\n{why}\n\n"
            f"Deleting a draft requires a yes from the operator in chat for THIS draft — "
            f"approval for one draft never carries to the next. Once the operator has "
            f"approved this deletion, re-run the command with the override prefixed:\n"
            f"  {OVERRIDE_ENV}=1 <the same command>"
        )
    return (
        f"Refused: `{label}` can send mail on the operator's behalf without an "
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


def _end(text: str, words: tuple, at: int = 0) -> int:
    """Where the words end that stand in the text in this order, with anything between them, or 0."""
    for word in words:
        found = WORD[word].search(text, at)
        if not found:
            return 0
        at = found.end()
    return at


def _runs_from(text: str, opened: bool) -> int:
    """Where a text-bearing command's segment can start another command, or -1 if nowhere."""
    at = 0
    while nested := (NESTED_OR_CLOSED if opened else NESTED).search(text, at):
        plain = PLAIN_SUBSTITUTION.match(text, nested.start())
        if not plain or NOT_PLAIN.search(plain[0]):
            return nested.start()
        at = plain.end()
    return -1


def find_sending_call(command: str):
    """Return (label, why) for the first unapproved gated segment, or None.

    The override is evaluated PER SEGMENT: it must prefix the sending segment
    itself. An override prefixing some earlier, unrelated segment does not
    vouch for a later send — otherwise
    `ATELES_ALLOW_GMAIL_SEND=1 echo ok && gws gmail ... send` would smuggle a
    send past the gate.
    """
    bracket = False
    for segment in re.split(r"&&|[;\n|]", _join_line_continuations(command)):
        opened, bracket = bracket, bracket or "(" in segment
        normalized = " ".join(segment.split())
        if not normalized:
            continue
        # A segment led by git-commit/echo/grep/etc. carries the pattern as
        # TEXT (a commit message, a search, a heredoc) and invokes nothing.
        # This is not a bypass: the leader must be the first token, so a real
        # invocation cannot hide behind it — `echo x && gws ... ` splits into
        # two segments and the sending one is still judged on its own. What
        # the segment itself can start, such as `$(...)`, is judged as well.
        if TEXT_BEARING_LEADERS.match(normalized):
            start = _runs_from(normalized, opened)
            if start < 0:
                continue
            normalized = normalized[start:]
        calls = [(end, label, why) for words, label, why in GATED_CALLS if (end := _end(normalized, words))]
        if not calls:
            continue
        if not OVERRIDE_PREFIX.match(normalized):
            return calls[0][1:]
        end, label, why = min(calls)
        if NESTED.search(normalized, 0, end) or any(_end(normalized, words, end) for words, _, _ in GATED_CALLS):
            return label, why + (" The override covers one call, made by the command it prefixes. This part of the "
                                 "command makes another one or starts it inside: run each call as a command of its own.")
        log(f"inline override prefixes this {label}; allowing")
    return None


def main() -> int:
    payload = read_hook_input()  # shared helper; fail-open to {} on any error

    if payload.get("tool_name") != "Bash":
        return 0

    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or ("gmail" not in command and OVERRIDE_ENV not in command):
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
    if HELPER_ERROR is not None and (("gws" in command and "gmail" in command) or OVERRIDE_ENV in command):
        return deny("Refused: lib/gmail_gate.py is missing or cannot be loaded; Gmail approval cannot be checked.")
    hit = find_sending_call(command)
    if hit is not None:
        label, why = hit
        log(f"blocking {label}")
        return deny(guidance(label, why))

    parts = list(_segments(command))
    approved = any(OVERRIDE_PREFIX.match(" ".join(raw.split()))
                   and any(_end(" ".join(raw.split()), words) for words, _, _ in GATED_CALLS)
                   for raw in re.split(r"&&|[;\n|]", _join_line_continuations(command)))
    if approved and not any(OVERRIDE_PREFIX.match(" ".join(part.split())) for part in parts):
        return deny("Refused: put the approved call in a command of its own.")

    # All restrictions apply only when an approved part appears. Check the
    # whole command before opening the single window.
    approved_parts = [part for part in parts if OVERRIDE_PREFIX.match(" ".join(part.split()))]
    if not approved_parts and any(_is_background(part) for part in parts) and re.search(
            rf"(?<![&<>])&\s*{OVERRIDE_ENV}=1(?=\s|$)", command):
        return deny("Refused: run an approved call in the foreground.")
    if approved_parts:
        if command.count(OVERRIDE_ENV) > 1:
            return deny("Refused: one approval per command: run each approved call as a command of its own, and put a text that names the variable into a file.")
        if (payload.get("tool_input") or {}).get("run_in_background") or any(
                _is_background(part) for part in parts):
            return deny("Refused: run an approved call in the foreground.")
        if OVERRIDE_ENV in os.environ:
            return deny("Refused: remove the exported variable before an approved call.")
        actions = [label for words, label, _ in GATED_CALLS
                   if _end(" ".join(approved_parts[0].split()), words)]
        try:
            open_approval(payload.get("session_id"), payload.get("tool_use_id"), actions)
        except ApprovalOpen as exc:
            until = datetime.fromtimestamp(exc.ends_at).strftime("%H:%M")
            return deny("Refused: another approved command of this session is still running; "
                        f"try again when it has ended, at the latest at {until}. If it was refused or cut "
                        f"off, run python3 '{Path(__file__).with_name('gmail_pass_cleanup.py')}' --close first.")
        except Exception as exc:  # noqa: BLE001 — launcher refuses without a recorded pass
            log(f"approval could not be recorded: {exc}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 — fail open, never break a session
        log(f"internal error, failing open: {exc}")
        sys.exit(0)
