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

A script can hold such a call too, so a command that names one needs the same prefix. Any word
of the command that is the path of an existing script counts, whatever the command does with it:
how a shell reaches a file is not followed. A script counts when its text mentions Gmail together
with a send, or an update or deletion of a draft, or when it names the override. One prefix covers
one script. A script that is the same as on the repository's main branch is reviewed code and does not
count. One that was changed or only added since does.

Shell names are not followed. Every existing folder that the command mentions is a place where a
script it names can be, and so is the start of the disk. Behind a name or a substitution only the
rest of the path is looked up. So a script of the same name in another folder of the command can
count too.

Not seen: a path that holds a glob, or a name inside the file name; a folder that only a substitution
or an earlier command knows; a path with `;`, `|` or `&&` in it; a script found by its name alone through PATH; a script that starts
another one or puts its call together from parts; a script the same command writes first; a file with
another ending than a script's, and a file over 1 MB.

Fail-open: any error or unparseable input → exit 0 (never block a session on our
own bug).
"""
import functools
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import read_hook_input  # noqa: E402

OVERRIDE_ENV = "ATELES_ALLOW_GMAIL_SEND"

# The words of each gated call, in order, with anything between them. They are searched
# one after the other in a whitespace-normalized segment: one pattern joined with `.*`
# takes minutes on a long command that repeats the first words.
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
        ("gws", "gmail", "users", "drafts", "send"),
        "drafts send",
        "This delivers the draft.",
    ),
    (
        ("gws", "gmail", "users", "drafts", "delete"),
        "drafts delete",
        "The draft does not go to the trash and cannot be restored.",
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

SEGMENT_SPLIT = re.compile(r"&&|[;\n|]")

# One word of a command: without quotes, and with them as in "in out"/mail.py.
PLAIN = r"""\\.|\$\{\w+\}|[^\s'"`;|&<>(){}=,\\]"""
QUOTED = r""""(?:\\.|[^"\\])*"|'[^']*'"""
SHELL_WORD = rf"(?:{QUOTED}|{PLAIN})+"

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
    rf"^(?:git(?:\s+(?:-C\s+{SHELL_WORD}|-P|--no-pager))*\s+(?:commit|tag|notes|add|status|diff|show|log|blame)|echo|printf|grep|rg|"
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

# The words of a command that can be a path, and what the command itself says about folders and names.
WORD_FORMS = [re.compile(form) for form in (
    SHELL_WORD, rf"(?:{QUOTED}|{PLAIN}|[=,])+", rf"(?:{PLAIN})+", r'"[^"]*"', "'[^']*'")]
FIRST_MOVE = re.compile(rf"\s*cd\s+({SHELL_WORD})\s*(?:&&|;|\n)")
MOVE = re.compile(r"(?<![\w-])(?:cd|pushd|popd)\b")
QUOTE_OR_ESCAPE = re.compile(r""""((?:\\.|[^"\\])*)"|'([^']*)'|\\(.)""")
ESCAPE_IN_QUOTES = re.compile(r"""\\([$`"\\])""")
UNKNOWN_START = re.compile(r"^(?:.*\$(?:\{\w+\}|\w+))?(?:\.{0,2}/)*", re.DOTALL)

SCRIPT_ENDINGS = (".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl")
SCRIPT_LIMIT = 1024 * 1024
# A send, or an update or deletion of a draft, as a gws call, a REST route or a client library writes it.
SCRIPT_CALL = re.compile(
    r"\bdrafts?\b\W{0,12}(?:update|delete|send)\b|\bmessages?\b\W{0,12}send\b"
    r"|\+(?:send|reply-all|reply|forward)\b"
)
LINE_COMMENT = re.compile(r"(?:#|//).*")
DRAFT_ROUTE = re.compile(r"\bdrafts/")
ROUTE_WRITE = re.compile(r"\b(?:DELETE|PUT)\b|\.(?:delete|put)\(")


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


def _reviewed(path: str) -> bool:
    """Whether the file is the same as on main now, as far as this checkout knows it. No answer counts as no."""
    folder, name = os.path.split(os.path.realpath(path))

    def git(*words):
        return subprocess.run(["git", "-C", folder, *words], capture_output=True, text=True, timeout=5,
                              check=True).stdout.strip()

    try:
        return git("rev-parse", f"origin/main:./{name}") == git("hash-object", "--", name)
    except (OSError, subprocess.SubprocessError):
        return False


def _bare(word: str) -> str:
    """The word as the shell passes it on, without its quotes and escapes."""
    return QUOTE_OR_ESCAPE.sub(lambda m: ESCAPE_IN_QUOTES.sub(r"\1", m[1] or "") or m[2] or m[3] or "", word)


def _without_comments(text: str) -> str:
    """The text on one line and without its comments: one can stand in the middle of a call."""
    first, *rest = text.split("/*")
    text = first + "".join(part.split("*/", 1)[-1] for part in rest)
    return " ".join(LINE_COMMENT.sub("", text).split())


def _is_mail_script(path: str) -> bool:
    """Whether this is a script, other than a reviewed one, whose text can send mail or change a draft."""
    ending = path.endswith(SCRIPT_ENDINGS)
    if not ending and "." in os.path.basename(path):
        return False
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > SCRIPT_LIMIT:
            return False
        with open(path, errors="replace") as file:
            if not ending and file.read(2) != "#!":
                return False
            text = file.read()
    except OSError:
        return False
    call = "gmail" in text.lower() and (
        SCRIPT_CALL.search(text) or SCRIPT_CALL.search(_without_comments(text))
        or DRAFT_ROUTE.search(text) and ROUTE_WRITE.search(text))
    return bool(call or OVERRIDE_ENV in text) and not _reviewed(path)


def _candidates(text: str) -> set:
    """What the words of a text can mean as a path: as written, with the names of the environment filled in,
    and only the part behind the last name, `/` or `../` it starts with, because the folder before it is not known."""
    words = {_bare(word) for form in WORD_FORMS for word in form.findall(text)}
    words |= {os.path.expandvars(word) for word in words if "$" in word}
    return {os.path.expanduser(word) for word in words} | {UNKNOWN_START.sub("", word) for word in words}


@functools.lru_cache(maxsize=None)
def _is_empty(folder: str) -> bool:
    try:
        return not os.listdir(folder)
    except OSError:
        return False


def _can_exist(path: str) -> bool:
    """Not below a top folder that holds nothing: a lookup there can be slow, as under `/home` on a Mac."""
    top, _, rest = path.lstrip("/").partition("/")
    return not rest or not _is_empty(f"/{top}")


class _Scripts:
    """The mail scripts that parts of one command name. Every folder the command mentions is a place to look."""

    def __init__(self, command: str, cwd: str):
        first = FIRST_MOVE.match(command)
        if first and "OLDPWD" not in command and len(MOVE.findall(command)) == 1:
            # the rest of the command runs there
            folder = os.path.join(cwd, os.path.expanduser(_bare(first[1])))
            cwd = folder if _can_exist(folder) and os.path.isdir(folder) else cwd
        self.places, seen = [os.path.abspath(cwd)], {os.path.realpath(cwd)}
        if os.path.realpath("/") not in seen:
            self.places.append("/")
            seen.add(os.path.realpath("/"))
        words = _candidates(command)
        for place in self.places:  # grows on the way: a folder can be named from another one
            for word in words:
                folder = os.path.normpath(os.path.join(place, word))
                if _can_exist(folder) and os.path.isdir(folder) and (real := os.path.realpath(folder)) not in seen:
                    seen.add(real)
                    self.places.append(folder)
        self.known = {}

    def named_in(self, segment: str) -> list:
        found = set()
        for word in _candidates(segment):
            for place in self.places:
                path = os.path.normpath(os.path.join(place, word))
                if path not in self.known:
                    self.known[path] = _can_exist(path) and _is_mail_script(path)
                if self.known[path]:
                    found.add(path)
        return sorted(found)


def find_sending_call(command: str, cwd: str = "."):
    """Return (label, why) for the first unapproved gated segment, or None.

    The override is evaluated PER SEGMENT: it must prefix the sending segment
    itself. An override prefixing some earlier, unrelated segment does not
    vouch for a later send — otherwise
    `ATELES_ALLOW_GMAIL_SEND=1 echo ok && gws gmail ... send` would smuggle a
    send past the gate.
    """
    bracket = False
    command = _join_line_continuations(command)
    scripts = _Scripts(command, cwd)
    for segment in SEGMENT_SPLIT.split(command):
        opened, bracket = bracket, bracket or "(" in segment
        started = ""  # what a text-bearing command runs in plain substitutions
        segment = segment.strip()
        if not segment:
            continue
        # A segment led by git-commit/echo/grep/etc. carries the pattern as
        # TEXT (a commit message, a search, a heredoc) and invokes nothing.
        # This is not a bypass: the leader must be the first token, so a real
        # invocation cannot hide behind it — `echo x && gws ... ` splits into
        # two segments and the sending one is still judged on its own. What
        # the segment itself can start, such as `$(...)`, is judged as well.
        if TEXT_BEARING_LEADERS.match(segment):
            start = _runs_from(segment, opened)
            text, segment = (segment[:start], segment[start:]) if start >= 0 else (segment, "")
            started = " ".join(plain[0][2:-1] for plain in PLAIN_SUBSTITUTION.finditer(text))
            if not segment and not started:
                continue
        normalized = " ".join((segment or started).split())
        calls = [(end, label, why) for words, label, why in GATED_CALLS if (end := _end(normalized, words))]
        named = scripts.named_in(f"{started} {segment}")
        if named and (calls or len(named) > 1 or not OVERRIDE_PREFIX.match(normalized)):
            listed = ", ".join(f"`{path}`" for path in named[:5])
            further = f", and {len(named) - 5} more" if len(named) > 5 else ""
            split = " Each needs a command of its own." if len(named) > 1 or calls else ""
            return "mail script", (
                f"Scripts this command may name: {listed}{further}. They were found by looking in every folder "
                "the command mentions, so a file you did not mean can be listed. "
                f"The override covers one script or one call.{split} "
                "To only read the file, use the Read tool. For the tests of a script you changed, name their folder.")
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
    hit = find_sending_call(command, payload.get("cwd") or ".")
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
