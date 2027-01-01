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
covers one gated call: the one its own command makes.

For an approved command this hook opens the session's one approval (lib/gmail_approval.py),
which the launcher in front of gws asks for; gmail_pass_cleanup.py closes it when the command
ends. So that it ends there, three things are refused: two approvals in one command, an
approved command in the background, and an approval while another is open or while the
override is set for the whole session.

The gate checks the command line only. It does not read the files a command runs; the
launcher checks the calls themselves.

Fail-open: any error or unparseable input → exit 0 (never block a session on our
own bug). One exception: while the list of gated calls cannot be loaded, commands that
name gws and gmail, or the override, are refused.
"""
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import read_hook_input  # noqa: E402


def _patterns(calls):
    """The pattern of each word of the gated calls. An error if this is not such a list."""
    if not calls:
        raise ValueError("GATED_CALLS in lib/gmail_calls.py is not a list of calls")
    for words, label, why in calls:
        if not isinstance(words, tuple) or not words or not all(isinstance(text, str) and text for text in (*words, label, why)):
            raise ValueError("an entry of GATED_CALLS in lib/gmail_calls.py is damaged")
    found = {word: re.compile(rf"\b{word}\b") for words, _, _ in calls for word in words if word != "+"}
    found["+"] = re.compile(r"\+(?:send|reply-all|reply|forward)\b")
    return found


# The words of each gated call stand in lib/gmail_calls.py, in order, with anything between them.
# They are searched one after the other in a whitespace-normalized segment: one pattern joined
# with `.*` takes minutes on a long command that repeats the first words.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
try:
    from gmail_approval import ANY_ACTION, ApprovalOpen, open_approval  # noqa: E402
    from gmail_calls import GATED_CALLS  # noqa: E402
    WORD, BROKEN = _patterns(GATED_CALLS), None
    if not callable(open_approval) or not issubclass(ApprovalOpen, Exception):
        raise ValueError("lib/gmail_approval.py is damaged")
except (Exception, SystemExit) as exc:  # noqa: BLE001 — without the list no call can be told apart
    GATED_CALLS, WORD, BROKEN = (), {}, f"{type(exc).__name__}: {exc}"

OVERRIDE_ENV = "ATELES_ALLOW_GMAIL_SEND"

SEGMENT_SPLIT = re.compile(r"&&|[;\n|]")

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
OVERRIDE_PREFIX = re.compile(rf"^(?:env\s+)?{OVERRIDE_ENV}=1\b")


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
    for segment in SEGMENT_SPLIT.split(_join_line_continuations(command)):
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


OVERRIDE = f"{OVERRIDE_ENV}=1"
PUNCTUATION = "();<>|&\n"
HEREDOC = re.compile(r"(?<!<)<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1")
# What may stand before the override where a command starts.
BEFORE = re.compile(r"env|time|then|else|do|!|\{|[A-Za-z_]\w*=.*", re.DOTALL)
BACKGROUND = re.compile(r"(?<![&|<>])&(?![&>])")
SHELLS = frozenset(("bash", "sh", "zsh", "dash", "ksh"))  # what these run may stand in a quoted text or a heredoc
DETACH = frozenset(("at", "batch", "coproc", "launchctl", "nohup", "screen", "setsid", "tmux"))  # made to let a command outlive this one
# The builtins of bash and zsh. They run in the shell itself, so the override in front of one can
# stay set after it, as with `export`, and a later command would use the approval.
BUILTINS = frozenset("""
- . : [ alias autoload bg bind bindkey break builtin bye caller cd chdir command compadd comparguments compcall compctl
compdescribe compfiles compgen compgroups complete compopt compquote compset comptags comptry compvalues continue declare
dirs disable disown echo echotc echoti emulate enable eval exec exit export false fc fg float functions getln getopts hash
help history integer jobs kill let limit local log logout mapfile nocorrect noglob popd print printf private pushd pushln
pwd r read readarray readonly rehash return sched set setopt shift shopt source suspend test times trap true ttyctl type
typeset ulimit umask unalias unfunction unhash unlimit unset unsetopt vared wait whence where which zcompile zformat zle
zmodload zparseopts zregexparse zstyle
""".split())


def _without_heredocs(command: str) -> str:
    """The command without the texts it hands over as heredocs, or as it is if one has no end."""
    kept, end = [], None
    for line in command.split("\n"):
        if end is not None:
            end = None if line.strip() == end else end
            continue
        kept.append(line)
        found = HEREDOC.search(line)
        end = found[2] if found else None
    return command if end is not None else "\n".join(kept)


def _tokens(command: str) -> list:
    """The command's words without their quotes, and the punctuation between them.

    Quotes that do not pair up, as with an apostrophe in a comment, count as no quotes: more is refused then.
    """
    text = _without_heredocs(_join_line_continuations(command))
    lexer = shlex.shlex(text, posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace, lexer.commenters, lexer.whitespace_split = " \t\r", "", True
    try:
        return list(lexer)
    except ValueError:
        return re.findall(rf"[{PUNCTUATION}]+|[^\s{PUNCTUATION}]+", text)


def _starts_program(word, tokens: list) -> bool:
    """Whether this word starts a program, which takes the override with it when it ends."""
    if word is None or word.isdigit() or set(word) <= set(PUNCTUATION) or word.startswith("{"):  # nothing, or a redirection first
        return False
    functions = {name for name, following in zip(tokens, tokens[1:]) if following.startswith("()")}
    functions |= {name for before, name in zip(tokens, tokens[1:]) if before == "function"}
    return word not in BUILTINS and word not in functions


def _approved_part(tokens: list):
    """The words of the first part that starts with the override and then a program, or None."""
    part = []
    for token in [*tokens, "\n"]:
        if set(token) <= set(PUNCTUATION) and not {"<", ">"} & set(token):  # a redirection ends no command
            start = next((at for at, word in enumerate(part) if not BEFORE.fullmatch(word)), len(part))
            if OVERRIDE in part[:start] and _starts_program(next(iter(part[start:]), None), tokens):
                return part
            part = []
        else:
            part.append(token)
    return None


def _stays_behind(command: str, tokens: list, part: list) -> bool:
    """Whether this command starts something in the background, also in what a shell runs for it."""
    words = {word.rsplit("/", 1)[-1] for word in part}
    if words & SHELLS and BACKGROUND.search(command):
        return True
    return bool(words & DETACH) or any(set(token) <= set(PUNCTUATION) and BACKGROUND.search(token) for token in tokens)


def note(text: str) -> int:
    """Let the command run, and tell the session what to expect."""
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}))
    return 0


def open_for(payload: dict, command: str) -> int:
    """Open the one approval of this session if this command starts with the override, or refuse with advice."""
    if OVERRIDE not in command:
        return 0
    tokens = _tokens(command)
    part = _approved_part(tokens)
    if part is None:
        return note(f"No approval was opened: {OVERRIDE} does not stand directly in front of a program here. It opens nothing alone, before a "
                    "shell builtin such as `export`, or before a function of this command, because it could outlive them. If this command makes a "
                    f"Gmail call that needs an approval, the call is refused; then put {OVERRIDE} in front of the program that makes it.")
    if _without_heredocs(command).count(f"{OVERRIDE_ENV}=") > 1:
        return deny("Refused: two approvals in one command. Run each approved call as a command of its own. "
                    f"If a text in the command names {OVERRIDE_ENV}=, put that text into a file.")
    if (payload.get("tool_input") or {}).get("run_in_background") or _stays_behind(command, tokens, part):
        return deny("Refused: an approval ends with its command, so an approved command does not run in the background and starts nothing there. "
                    "Run it in the foreground, without `&` or a program such as `nohup`. If the `&` belongs to a text, put that text into a file.")
    if OVERRIDE_ENV in os.environ:
        return deny(f"Refused: {OVERRIDE_ENV} is set for this whole session, so an approval would not end with its command. "
                    "Remove it where it is set (the shell profile or the settings), then start a new session.")
    text = " ".join(" ".join(part).split())
    shown = [label for words, label, _ in GATED_CALLS if _end(text, words)]
    try:
        open_approval(payload.get("session_id"), payload.get("tool_use_id"), shown or [ANY_ACTION])
    except ApprovalOpen as exc:
        until = time.strftime("%H:%M", time.localtime(exc.ends_at + 60))  # the next full minute
        close = f"`python3 {shlex.quote(str(Path(__file__).resolve().with_name('gmail_pass_cleanup.py')))} --close`"
        if exc.damaged:
            return deny(f"Refused: the approval record of this session is damaged. Run this command again at {until}. "
                        f"Or, if no approved command of this session is running, close the record with {close} and run this command again.")
        return deny("Refused: the approval of an earlier command of this session is still open. Run this command again when that one has ended, "
                    f"or at {until}. If it was refused or cut off, close its approval with {close} and run this command again.")
    except Exception as exc:  # noqa: BLE001 — the launcher refuses without a record
        return note(f"This approval could not be recorded ({exc}). Where the Gmail launcher is installed, the call is refused.")
    return 0


def main() -> int:
    payload = read_hook_input()  # shared helper; fail-open to {} on any error

    if payload.get("tool_name") != "Bash":
        return 0

    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or ("gmail" not in command and OVERRIDE_ENV not in command):
        return 0
    if BROKEN is not None:
        if "gws" not in command and OVERRIDE_ENV not in command:
            return 0
        return deny(f"Refused: the list of Gmail calls that need an approval cannot be loaded ({BROKEN}), so this command "
                    "cannot be checked. Repair lib/gmail_calls.py and lib/gmail_approval.py in the checkout of this session.")

    # The inline form (ATELES_ALLOW_GMAIL_SEND=1 gws ...) is the ONLY approval
    # path, evaluated per segment inside find_sending_call so it vouches solely
    # for the segment it prefixes.
    #
    # Deliberately absent: an ambient `os.environ[OVERRIDE_ENV]` check. That
    # would let a single `export` silently approve every send for the rest of
    # the session — the exact "approval carries forward" failure this gate
    # exists to close (see ateles#387). Approval is per message; the override
    # must be re-typed per command.
    hit = find_sending_call(command)
    if hit is None:
        return open_for(payload, command)

    label, why = hit
    log(f"blocking {label}")
    return deny(guidance(label, why))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 — fail open, never break a session
        log(f"internal error, failing open: {exc}")
        sys.exit(0)
