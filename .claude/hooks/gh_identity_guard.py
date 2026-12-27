#!/usr/bin/env python3
"""Guard pull-request and issue writes made through literal gh shell calls.

This judges command text, not programs called by the command or direct HTTP.
Unreadable authority and identity refuse covered writes.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import neotoma_credentials, read_hook_input, state_dir  # noqa: E402

READS = {"pr": {"view", "list", "status", "checks", "diff", "checkout"},
         "issue": {"list", "view", "status"}}
VALUE_OPTIONS = {"-R", "--repo", "--hostname", "-H", "--header", "--jq", "-q",
                 "--raw-field", "-f", "--field", "-F", "--input", "-t", "--template",
                 "--cache", "--preview", "-X", "--method"}
FIELD_OPTIONS = {"-f", "-F", "--field", "--raw-field", "--input"}
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=([^\s]*)$")
SUBSTITUTION = re.compile(r"\$\(gh auth token --user ([A-Za-z0-9-]+)\)")
GH_SCOPE = re.compile(r"(?:^|[\s;&|(`])(?:[\w./-]*/)?gh\s+(?:(?:-R(?:\S+|\s+\S+)|--(?:repo|hostname)(?:=\S+|\s+\S+))\s+)*(?:pr|issue|api)\b")
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")


def _deny(reason: str, action: str) -> int:
    remedy = ('GH_TOKEN="$(gh auth token --user <agent-login>)" <the same command>'
              if reason != "the operator's login is not known" else
              'python3 execution/scripts/verify_gh_identity.py --expect-login <agent-login>')
    message = f"Refused {action}: {reason}. Next step: {remedy}"
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
          "permissionDecision": "deny", "permissionDecisionReason": message}}))
    return 2


def _token_for_user(user: str, host: str | None) -> str:
    args = ["gh", "auth", "token", "--user", user]
    if host:
        args += ["--hostname", host]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=5)
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _operator_profile_login() -> str:
    supplied = os.environ.get("APIS_OPERATOR_LOGIN", "").strip()
    if supplied:
        return supplied if LOGIN.fullmatch(supplied) else ""
    cache = state_dir() / "gh_operator_login.json"
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        if (isinstance(data, dict) and isinstance(data.get("at"), (int, float))
                and 0 <= time.time() - data["at"] < 86400
                and isinstance(data.get("login"), str) and LOGIN.fullmatch(data["login"])):
            return data["login"]
    except (OSError, ValueError, TypeError):
        pass
    base, token = neotoma_credentials()
    if not base or not token:
        return ""
    request = urllib.request.Request(base.rstrip("/") + "/entities/query",
        data=json.dumps({"entity_type": "operator_profile", "include_snapshots": True,
                         "limit": 100}).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        # _session_integrity installs a no-redirect opener for this process.
        with urllib.request.urlopen(request, timeout=5) as response:
            data = json.load(response)
        rows = data.get("entities") if isinstance(data, dict) else None
        total = data.get("total") if isinstance(data, dict) else None
        more = data.get("has_more") if isinstance(data, dict) else None
        cursor = data.get("next_cursor") if isinstance(data, dict) else None
        offset = data.get("offset") if isinstance(data, dict) else None
        if (not isinstance(rows, list) or (more is not None and type(more) is not bool)
                or more is True or isinstance(total, bool)
                or (total is not None and (not isinstance(total, int) or total != len(rows)))
                or (total is None and more is not False) or cursor not in (None, "")
                or (offset is not None and (type(offset) is not int or offset != 0))):
            return ""
        matches = []
        for row in rows:
            outer = row.get("snapshot") if isinstance(row, dict) else None
            snap = outer.get("snapshot", outer) if isinstance(outer, dict) else None
            if not isinstance(snap, dict) or not isinstance(snap.get("profile_key"), str):
                return ""
            if snap["profile_key"] == "default":
                matches.append(snap)
        if len(matches) != 1 or not isinstance(matches[0].get("github_login"), str):
            return ""
        login = matches[0]["github_login"]
        if not LOGIN.fullmatch(login):
            return ""
        fd = os.open(cache, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as target:
            json.dump({"login": login, "at": time.time()}, target)
        cache.chmod(0o600)
        return login
    except (OSError, ValueError, TypeError, KeyError):
        return ""


def _api_write(args: list[str]) -> bool:
    method = None
    has_field = False
    path = ""
    i = 0
    while i < len(args):
        word = args[i]
        key = word.split("=", 1)[0] if word.startswith("--") else word
        if key in VALUE_OPTIONS:
            value = word.split("=", 1)[1] if "=" in word and word.startswith("--") else (args[i + 1] if i + 1 < len(args) else "")
            if key in FIELD_OPTIONS:
                has_field = True
            if key in {"-X", "--method"}:
                method = value.upper()
            i += 1 if "=" in word and word.startswith("--") else 2
            continue
        compact = next((p for p in ("-X", "-f", "-F", "-H", "-q", "-t") if word.startswith(p) and word != p), None)
        if compact:
            if compact == "-X":
                method = word[2:].upper()
            if compact in {"-f", "-F"}:
                has_field = True
            i += 1
            continue
        if word.startswith("--") and key in FIELD_OPTIONS:
            has_field = True
        if not word.startswith("-") and not path:
            path = word
        i += 1
    if path == "graphql":
        documents = []
        for j, word in enumerate(args):
            if word in {"--input", "-f", "-F", "--field", "--raw-field"} and j + 1 < len(args):
                documents.append((word, args[j + 1]))
            elif any(word.startswith(p) for p in ("-f", "-F", "--field=", "--raw-field=", "--input=")):
                documents.append((word.split("=", 1)[0] if word.startswith("--") else word[:2],
                                  word.split("=", 1)[1] if "=" in word else word[2:]))
        for option, document in documents:
            if document.startswith("query="):
                document = document[6:]
            if option == "--input" and not document.startswith("@"):
                document = "@" + document
            if document.startswith("@"):
                try:
                    source = Path(document[1:])
                    if source.stat().st_size > 1024 * 1024:
                        return True
                    document = source.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    return True
            if "mutation" in re.sub(r"#[^\n]*", "", document).lower() and re.search(r"\bmutation\b", document, re.I):
                return True
            if "$" in document or document in {"-", ""}:
                return True
        return any(word in {"--input", "-f", "-F"} and j + 1 >= len(args) for j, word in enumerate(args))
    segments = [unquote(segment).lower() for segment in urlsplit(path).path.split("/") if segment]
    if not any(segment in {"pulls", "issues"} for segment in segments):
        return False
    return (method or ("POST" if has_field else "GET")) not in {"GET", "HEAD"}


def _gh_action(words: list[str]) -> str | None:
    if not words or Path(words[0]).name != "gh":
        return None
    args = words[1:]
    while args:
        if args[0] in {"-R", "--repo", "--hostname"}:
            args = args[2:]
        elif args[0].startswith(("-R", "--repo=", "--hostname=")):
            args = args[1:]
        else:
            break
    if not args or args[0] not in {"pr", "issue", "api"}:
        return None
    if "--help" in args:
        return None
    if args[0] in READS:
        return f"gh {args[0]} {args[1] if len(args) > 1 else 'command'}" if len(args) < 2 or args[1] not in READS[args[0]] else None
    return "gh api write" if _api_write(args[1:]) else None


def _empty_token_action(words: list[str], assignments: dict[str, str]) -> str | None:
    if not any(name in assignments and assignments[name].strip("\"'") == ""
               for name in ("GH_TOKEN", "GITHUB_TOKEN")):
        return None
    if not words or Path(words[0]).name != "gh" or "--help" in words:
        return None
    if "release" in words and words.index("release") + 1 < len(words):
        subcommand = words[words.index("release") + 1]
        return "gh release " + subcommand if subcommand not in {"view", "list", "download"} else None
    if "api" in words and words.index("api") + 1 < len(words):
        args = words[words.index("api") + 1:]
        if _api_write(args):
            return "gh api write"
        # Empty token must not silently fall through for any REST mutation.
        method = None
        has_field = False
        for i, word in enumerate(args):
            if word in {"-X", "--method"} and i + 1 < len(args):
                method = args[i + 1].upper()
            elif word.startswith("--method="):
                method = word.split("=", 1)[1].upper()
            elif word.startswith("-X") and word != "-X":
                method = word[2:].upper()
            if word in FIELD_OPTIONS or word.startswith(("-f", "-F", "--field=", "--raw-field=", "--input=")):
                has_field = True
        if (method or ("POST" if has_field else "GET")) not in {"GET", "HEAD"}:
            return "gh api write"
    return None


def _commands(command: str):
    # File heredocs are data. Shell heredocs execute their bodies.
    lines = command.splitlines()
    kept = []
    i = 0
    while i < len(lines):
        line = lines[i]
        match = re.search(r"<<-?\s*['\"]?([A-Za-z_][\w-]*)['\"]?", line)
        if match:
            body = []
            i += 1
            while i < len(lines) and lines[i].strip() != match.group(1):
                body.append(lines[i]); i += 1
            if re.search(r"\b(?:bash|sh|zsh)\s*<<", line):
                kept.extend(body)
            else:
                kept.append(line)
        else:
            kept.append(line)
        i += 1
    command = ";".join(kept)
    replacements = {}
    def replace(match):
        marker = f"__GH_TOKEN_SUB_{len(replacements)}__"
        replacements[marker] = match.group(1)
        return marker
    command = SUBSTITUTION.sub(replace, command)
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    words = []
    for word in lexer:
        if word in {";", "&&", "||", "|", "&"}:
            if words:
                yield words, replacements
            words = []
        else:
            words.append(word)
    if words:
        yield words, replacements


def _find_calls(command: str, exports: dict[str, str] | None = None):
    exports = dict(exports or {})
    nested_calls = re.findall(r"\$\((gh\s+(?:pr|issue|api)\b[^)]*)\)", command)
    for words, replacements in _commands(command):
        if words[0] == "export":
            for word in words[1:]:
                match = ASSIGNMENT.fullmatch(word)
                if match:
                    exports[match.group(1)] = match.group(2)
            continue
        if len(words) == 1 and (match := ASSIGNMENT.fullmatch(words[0])):
            exports[match.group(1)] = match.group(2)
            continue
        local = dict(exports)
        while words and (match := ASSIGNMENT.fullmatch(words[0])):
            local[match.group(1)] = match.group(2)
            words = words[1:]
        if words and words[0] in {"env", "command"}:
            words = words[1:]
            while words and (match := ASSIGNMENT.fullmatch(words[0])):
                local[match.group(1)] = match.group(2)
                words = words[1:]
        if words and Path(words[0]).name in {"bash", "sh", "zsh"}:
            if len(words) >= 3 and words[1] in {"-c", "-lc"}:
                yield from _find_calls(words[2], local)
        action = _gh_action(words) or _empty_token_action(words, local)
        if action:
            yield action, local, replacements, words
    for nested in nested_calls:
        yield from _find_calls(nested, exports)


def _identity(words: list[str], assignments: dict[str, str], replacements: dict[str, str]) -> tuple[str, str]:
    host = None
    for i, word in enumerate(words):
        if word == "--hostname" and i + 1 < len(words):
            host = words[i + 1]
        elif word.startswith("--hostname="):
            host = word.split("=", 1)[1]
    env = os.environ.copy()
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if name in assignments:
            value = assignments[name].strip("\"'")
            if re.fullmatch(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?", value):
                variable = value.lstrip("${").rstrip("}")
                value = assignments.get(variable, env.get(variable, ""))
            value = _token_for_user(replacements[value], host) if value in replacements else value
            env[name] = value
    selected = env.get("GH_TOKEN") if "GH_TOKEN" in env else env.get("GITHUB_TOKEN")
    if selected == "":
        return "", "the token is empty"
    args = ["gh", "api"]
    if host:
        args += ["--hostname", host]
    args += ["user", "--jq", ".login"]
    try:
        result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=5)
        login = result.stdout.strip() if result.returncode == 0 else ""
        return (login, "") if login else ("", "the login could not be read")
    except (OSError, subprocess.TimeoutExpired):
        return "", "the login could not be read"


def find_violation(command: str) -> tuple[str, str] | None:
    for action, assignments, replacements, words in _find_calls(command.replace("\\\n", " ")):
        login, error = _identity(words, assignments, replacements)
        if error:
            return error, action
        operator = _operator_profile_login()
        if not operator:
            return "the operator's login is not known", action
        if login.casefold() == operator.casefold():
            return "the login is the operator's", action
    return None


def main() -> int:
    payload = read_hook_input()
    if payload.get("tool_name") != "Bash":
        return 0
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str):
        return 0
    try:
        violation = find_violation(command)
    except Exception as exc:  # noqa: BLE001
        if GH_SCOPE.search(command):
            return _deny("the login could not be read", "gh pr/issue/api call")
        print(f"[gh-identity-guard] internal error: {type(exc).__name__}", file=sys.stderr)
        return 0
    return _deny(*violation) if violation else 0


if __name__ == "__main__":
    sys.exit(main())
