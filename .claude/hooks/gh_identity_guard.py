#!/usr/bin/env python3
"""PreToolUse Bash tripwires for empty gh tokens and PR review writes.

An empty inline GH_TOKEN/GITHUB_TOKEN on a mutating gh call can fall back to
the operator's ambient keyring login. The older check below catches that
literal shape. The review check additionally refuses `gh pr review`, review
REST writes, review GraphQL mutations, and `gh pr merge` unless the invocation
explicitly selects the ateles-agent token. It reads local GraphQL input files
only to classify them; it never runs the command or prints a token or query.

This is a shell-command tripwire, not an identity boundary. The live identity
check remains execution/scripts/verify_gh_identity.py. Malformed hook input
fails open; classification and refusal-log errors do not allow a known write.
Successful refusal logging records only a path label in
.claude/.session_state/gh_review_refusals.log.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import read_hook_input, state_dir  # noqa: E402

# Matches GH_TOKEN="" / GH_TOKEN='' / GH_TOKEN= (nothing) / GITHUB_TOKEN
# equivalents, optionally after `env `, immediately followed by whitespace
# then a `gh` invocation somewhere later in the same segment.
EMPTY_TOKEN_PREFIX = re.compile(
    r"(?:^|(?<=[\s;&|]))"
    r"(?:env\s+)?"
    r"(GH_TOKEN|GITHUB_TOKEN)="
    r"(?:\"\"|''|)(?=[\s]|$)"
)

# Mutating gh subcommands worth gating. Reads (view/list/status) are allowed —
# an empty-token READ under the wrong identity is not a delivered side effect,
# and gating it too would make every `gh pr view` sensitive to this hook.
MUTATING_GH = re.compile(
    r"\bgh\b.*\b(?:"
    r"pr\s+(?:create|merge|close|edit|comment|review)|"
    r"issue\s+(?:create|close|comment|edit)|"
    r"release\s+(?:create|delete|edit)|"
    r"api\s+.*(?:-X\s*(?:POST|PATCH|PUT|DELETE)|--method\s*(?:POST|PATCH|PUT|DELETE))"
    r")\b"
)

SEGMENT_SPLIT = re.compile(r"&&|\|\||[;\n|&]")

# These patterns inspect the command Claude is about to execute; the hook
# never runs the command or resolves a token. Shell escapes/quotes are folded
# only for classification, leaving the original command untouched.
REVIEW_CLI = re.compile(
    r"\bgh\b\s+(?:(?:-[\w-]+(?:=\S+)?\s+)(?:\S+\s+)?)*"
    r"pr\s+(?:(?:-[\w-]+(?:=\S+)?\s+)(?:\S+\s+)?)?(?:review|merge)\b",
    re.IGNORECASE,
)
GH_API = re.compile(r"\bgh\b\s+(?:(?:-[\w-]+(?:=\S+)?\s+)(?:\S+\s+)?)*api\b", re.IGNORECASE)
REVIEW_REST = re.compile(
    r"/(?:pulls/[^/\s?'\"]+/(?:reviews(?:/[^/\s?'\"]+(?:/(?:events|dismissals))?)?|pending[_-]reviews(?:/[^/\s?'\"]+)?)|reviews/[^/\s?'\"]+/(?:events|dismissals))\b",
    re.IGNORECASE,
)
REVIEW_GRAPHQL = re.compile(
    r"\b(?:addPullRequestReviewThread|addPullRequestReview|submitPullRequestReview|"
    r"updatePullRequestReview|dismissPullRequestReview)\b",
    re.IGNORECASE,
)
METHOD_GET = re.compile(r"(?:-X\s*GET\b|--method(?:=|\s+)GET\b)", re.IGNORECASE)
METHOD_WRITE = re.compile(r"(?:-X\s*(?:POST|PATCH|PUT|DELETE)\b|--method(?:=|\s+)(?:POST|PATCH|PUT|DELETE)\b)", re.IGNORECASE)
API_FIELDS = re.compile(r"(?:^|\s)(?:-f|-F|--field|--raw-field|--input)(?:\s|=)")
AGENT_PREFIX = re.compile(
    r"^(?:env\s+)?GH_TOKEN=\$\(\s*gh\s+auth\s+token\s+--user(?:=|\s+)ateles-agent\s*\)\s+",
    re.IGNORECASE,
)
TEXT_LEADER = re.compile(r"^(?:git\s+(?:commit|tag|notes)|echo|printf|grep|rg)\b")
FILE_ARGUMENT = re.compile(r"(?:query=@|--input(?:=|\s+)|<\s*|\bcat\s+)([^\s|;&]+)")


def log(msg: str) -> None:
    try:
        print(f"[gh_identity_guard] {msg}", file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass


def deny(reason: str) -> int:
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


def guidance(var_name: str) -> str:
    return (
        f"Refused: this command prefixes a `gh` call with an EMPTY "
        f"{var_name} (`{var_name}=\"\"` or `{var_name}=` with nothing after it).\n\n"
        f"`gh` treats an empty-but-set {var_name} the same as unset and "
        f"silently falls back to whatever account is active in the shared "
        f"keyring session — this is the exact failure that opened a PR under "
        f"the operator's own account instead of the intended agent's, with "
        f"no error anywhere in the path.\n\n"
        f"Fix: select the ateles-agent token on this command segment with\n"
        f"  GH_TOKEN=\"$(gh auth token --user ateles-agent)\" <command>\n"
        f"or run\n"
        f"  python3 execution/scripts/verify_gh_identity.py --expect-login <agent>\n"
        f"first to confirm what identity you actually have. Never let a `gh` "
        f"mutating call proceed on an empty token."
    )


def find_violation(command: str):
    for segment in SEGMENT_SPLIT.split(command):
        normalized = segment.strip()
        if not normalized or "gh" not in normalized:
            continue
        m = EMPTY_TOKEN_PREFIX.search(normalized)
        if m and MUTATING_GH.search(normalized):
            return m.group(1)
    return None


def _projection(command: str) -> str:
    command = re.sub(r"\\[ \t]*\n", " ", command)
    command = re.sub(r"\\(.)", r"\1", command, flags=re.DOTALL)
    return command.replace("'", "").replace('"', "")


def _graphql_file_text(command: str, cwd: str | None) -> str:
    """Inspect local GraphQL inputs without ever printing their contents."""
    parts = []
    for match in FILE_ARGUMENT.finditer(command):
        candidate = match.group(1).strip("'\"`)")
        if candidate == "-" or not candidate:
            continue
        path = Path(candidate)
        if not path.is_absolute():
            path = Path(cwd or Path.cwd()) / path
        try:
            if path.is_file() and path.stat().st_size <= 1024 * 1024:
                parts.append(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            # An unreadable input cannot establish that this is a read.
            return "__unknown_review_input__"
    return "\n".join(parts)


def _invocation_prefix(command: str, position: int) -> str:
    """Return the shell clause reaching a gh invocation, including nested shells."""
    prefix = command[:position]
    boundary = max((match.end() for match in SEGMENT_SPLIT.finditer(prefix)), default=0)
    # A parent assignment does not reach a command substitution executed while
    # that assignment is still being expanded. The same applies to backticks.
    substitutions = []
    for match in re.finditer(r"\$\(|\)|`", prefix):
        if match.group() == "$(":
            substitutions.append(match.end())
        elif match.group() == ")" and substitutions:
            substitutions.pop()
        elif match.group() == "`":
            if substitutions and substitutions[-1] < 0:
                substitutions.pop()
            else:
                substitutions.append(-match.end())
    if substitutions:
        boundary = max(boundary, abs(substitutions[-1]))
    return prefix[boundary:].lstrip()


def _text_is_executed(command: str) -> bool:
    return bool(re.search(r"\|\s*(?:bash|sh|zsh|eval)\b|\beval\b|\b(?:bash|sh|zsh)\s+-c\s+\$\(", command))


def find_review_violation(command: str, cwd: str | None = None):
    projected = _projection(command)
    flattened = re.sub(r"[\[\],]", " ", projected)
    graphql_in_command = REVIEW_GRAPHQL.search(projected)
    graphql_in_file = None
    if GH_API.search(flattened) and re.search(r"\bgraphql\b", flattened, re.IGNORECASE):
        graphql_in_file = REVIEW_GRAPHQL.search(_graphql_file_text(command, cwd))

    for match in REVIEW_CLI.finditer(flattened):
        prefix = _invocation_prefix(flattened, match.start())
        if TEXT_LEADER.match(prefix) and not _text_is_executed(flattened) and "$(" not in prefix and "`" not in prefix:
            continue
        if not AGENT_PREFIX.match(prefix):
            return "gh pr merge" if re.search(r"\bmerge\b", match.group(), re.IGNORECASE) else "gh pr review"
    for match in GH_API.finditer(flattened):
        prefix = _invocation_prefix(flattened, match.start())
        if TEXT_LEADER.match(prefix) and not _text_is_executed(flattened) and "$(" not in prefix and "`" not in prefix:
            continue
        # A text producer's token selection does not reach the shell consuming
        # its output through a pipe.
        if AGENT_PREFIX.match(prefix) and not (TEXT_LEADER.search(prefix) and _text_is_executed(flattened)):
            continue
        normalized = " ".join(flattened[match.start():].split())
        if re.search(r"\bgraphql\b", normalized, re.IGNORECASE):
            if graphql_in_command or graphql_in_file:
                return "GraphQL pull-request review mutation"
            # Unknown redirected input is not proof of a read. No request is
            # sent until an agent identity is explicitly selected.
            if ("--input" in normalized or "<" in normalized or "query=@" in normalized or "|" in projected or "__unknown_review_input__" in str(graphql_in_file)):
                return "GraphQL review input of unknown contents"
        if REVIEW_REST.search(normalized):
            if METHOD_GET.search(normalized):
                continue
            if METHOD_WRITE.search(normalized) or API_FIELDS.search(normalized):
                return "review REST endpoint"
    # A shell consuming generated text may execute a review or merge command
    # that does not appear as contiguous words in the submitted command text.
    for sink in re.finditer(r"\|\s*(?:bash|sh|zsh|eval)\b", flattened):
        source = flattened[:sink.start()]
        if re.search(r"\b(?:printf|echo|cat|sed|awk|rg|grep)\b", source):
            return "generated shell command of unknown contents"
    for sink in re.finditer(r"\b(?:bash|sh|zsh|eval)\s+(?:-c\s+)?\$\(", flattened):
        if not AGENT_PREFIX.match(_invocation_prefix(flattened, sink.start())):
            return "generated shell command of unknown contents"
    return None


def review_guidance(path: str) -> str:
    return (
        f"Refused: {path} can perform a pull-request write "
        "under the ambient GitHub login. Use GH_TOKEN=\"$(gh auth token --user "
        "ateles-agent)\" on this command segment, or use "
        "execution/scripts/approve_pr_as_app.py for a gated approval."
    )


def log_refusal(path: str) -> None:
    with (state_dir() / "gh_review_refusals.log").open("a", encoding="utf-8") as handle:
        handle.write(f"refused {path}\n")


def main() -> int:
    payload = read_hook_input()
    if payload.get("tool_name") != "Bash":
        return 0

    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str):
        return 0

    var_name = find_violation(command)
    if var_name is not None:
        try:
            log_refusal(f"empty {var_name} mutating gh")
        except Exception as exc:  # noqa: BLE001 - a log error cannot undo refusal
            log(f"refusal log unavailable: {type(exc).__name__}")
        log(f"blocking empty {var_name} on a mutating gh call")
        return deny(guidance(var_name))

    try:
        review_path = find_review_violation(command, payload.get("cwd"))
    except Exception as exc:  # noqa: BLE001 - uncertain review input fails closed
        log(f"review classification unavailable: {type(exc).__name__}")
        review_path = "review input of unknown contents" if "gh" in command else None
    if review_path is not None:
        try:
            log_refusal(review_path)
        except Exception as exc:  # noqa: BLE001 - a log error cannot undo refusal
            log(f"refusal log unavailable: {type(exc).__name__}")
        log(f"blocking {review_path}")
        return deny(review_guidance(review_path))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 — fail open, never break a session
        log(f"internal error, failing open: {exc}")
        sys.exit(0)
