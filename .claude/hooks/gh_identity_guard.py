#!/usr/bin/env python3
"""Refuse GitHub pull-request and issue writes without a verified swarm identity.

This PreToolUse hook judges Bash commands before the shared gh keyring can
silently supply the operator's login. Identity lookup is read-only. An unknown
identity is a refusal for the covered write actions.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import read_hook_input  # noqa: E402

PR_ACTIONS = {"merge", "review", "close", "reopen", "comment", "edit", "ready", "create"}
ISSUE_ACTIONS = {"create", "comment", "edit", "close", "reopen", "delete", "transfer", "lock", "unlock", "pin", "unpin"}
API_PATH = re.compile(r"^/?repos/[^/]+/[^/]+/(?:pulls/\d+/(?:merge|comments|reviews(?:/\d+(?:/(?:events|dismissals))?)?|pending[_-]reviews(?:/\d+)?)|issues(?:/\d+(?:/comments)?)?)(?:\?.*)?$")
GRAPHQL_MUTATION = re.compile(r"\b(?:mergePullRequest|addPullRequestReview(?:Thread)?|submitPullRequestReview|updatePullRequestReview|dismissPullRequestReview|createIssue|updateIssue|addComment|closeIssue)\b")
SEGMENTS = re.compile(r"&&|\|\||[;|\n]|\$\(|`")
GH_CALL = re.compile(r"\bgh\s+(?:(?:--hostname|--repo)\s+\S+\s+)*(?:pr|issue|api)\b")
TEXT_LEADER = re.compile(r"^\s*(?:git\s+(?:commit|tag|notes)|echo|printf|grep|rg)\b")
TOKEN_ASSIGNMENT = re.compile(r"\b(GH_TOKEN|GITHUB_TOKEN)=([^\s;|&]*)")
TOKEN_SUBSTITUTION = re.compile(r"gh\s+auth\s+token\s+--user\s+([\w-]+)")
FIX = "Run as the swarm account via the verified-identity helper."


def deny() -> int:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": "Refused GitHub pull-request or issue write: identity is the operator or could not be verified. " + FIX,
    }}))
    return 2


def _words(segment: str) -> list[str]:
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _is_write(segment: str) -> bool:
    words = _words(segment)
    for index, word in enumerate(words):
        if word in {"bash", "sh", "zsh"} and index + 2 < len(words) and words[index + 1] in {"-c", "-lc"}:
            if _is_write(words[index + 2]):
                return True
        if word != "gh":
            continue
        args = words[index + 1:]
        while args and args[0] in {"--hostname", "--repo", "-R"}:
            args = args[2:]
        if len(args) < 2:
            continue
        if args[0] == "pr" and args[1] in PR_ACTIONS:
            return True
        if args[0] == "issue" and args[1] in ISSUE_ACTIONS:
            return True
        if args[0] != "api":
            continue
        path = next((arg for arg in args[1:] if not arg.startswith("-") and arg not in {"POST", "PATCH", "PUT", "DELETE", "GET"}), "")
        if path == "graphql":
            if GRAPHQL_MUTATION.search(segment) and re.search(r"\bmutation\b", segment, re.I):
                return True
            file_arg = next((arg.split("@", 1)[1] for arg in args if "query=@" in arg), None)
            if "--input" in args:
                position = args.index("--input")
                file_arg = args[position + 1] if position + 1 < len(args) else None
            if file_arg:
                try:
                    source = Path(file_arg)
                    if source.stat().st_size > 1024 * 1024:
                        return True
                    content = source.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    return True
                return bool(GRAPHQL_MUTATION.search(content) and re.search(r"\bmutation\b", content, re.I))
            if "--input" in args or "query=@" in segment:
                return True
            return False
        if not API_PATH.search(path):
            continue
        method = "GET"
        for position, arg in enumerate(args):
            if arg in {"-X", "--method"} and position + 1 < len(args):
                method = args[position + 1].upper()
            elif arg.startswith("--method="):
                method = arg.split("=", 1)[1].upper()
            elif arg.startswith("-X") and len(arg) > 2:
                method = arg[2:].upper()
        if method != "GET" or any(arg in {"-f", "-F", "--field", "--raw-field", "--input"} for arg in args):
            return True
    return False


def _token_from_substitution(command: str, host: str | None) -> str | None:
    match = TOKEN_SUBSTITUTION.search(command)
    if not match:
        return None
    args = ["gh", "auth", "token", "--user", match.group(1)]
    if host:
        args.extend(["--hostname", host])
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _identity(command: str, segment: str) -> str | None:
    host_match = re.search(r"--hostname(?:=|\s+)([\w.-]+)", segment)
    host = host_match.group(1) if host_match else None
    env = os.environ.copy()
    assignment = TOKEN_ASSIGNMENT.search(segment)
    substituted = _token_from_substitution(command, host)
    if assignment:
        value = assignment.group(2).strip("\"'")
        if "$" in value or "`" in value:
            value = substituted or ""
        if not value:
            return None
        env[assignment.group(1)] = value
    elif substituted is not None:
        if not substituted:
            return None
        env["GH_TOKEN"] = substituted
    # An explicitly empty token may fall through to the keyring in gh.
    if any(name in env and not env[name] for name in ("GH_TOKEN", "GITHUB_TOKEN")):
        return None
    args = ["gh", "api"]
    if host:
        args.extend(["--hostname", host])
    args.extend(["user", "--jq", ".login"])
    try:
        result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def find_violation(command: str) -> bool:
    operator = os.environ.get("APIS_OPERATOR_LOGIN", "").strip()
    command = re.sub(r"\\[ \t]*\n", " ", command)
    for segment in SEGMENTS.split(command):
        if TEXT_LEADER.match(segment) and not re.search(r"\b(?:bash|sh)\s+-c\b", segment):
            continue
        if not GH_CALL.search(segment) or not _is_write(segment):
            continue
        if TOKEN_ASSIGNMENT.search(command) and not TOKEN_ASSIGNMENT.search(segment) and not TOKEN_SUBSTITUTION.search(command):
            return True
        login = _identity(command, segment)
        if not login or not operator or login.casefold() == operator.casefold():
            return True
    return False


def main() -> int:
    payload = read_hook_input()
    if payload.get("tool_name") != "Bash":
        return 0
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or "gh" not in command:
        return 0
    return deny() if find_violation(command) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        sys.exit(deny())
