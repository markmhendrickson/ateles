#!/usr/bin/env python3
"""Guard pull-request and issue writes made through literal gh shell calls.

This judges command text, not programs that call gh, direct HTTP, commands
built at run time, or commands on other machines. Unreadable authority and
identity refuse covered writes.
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
TEXT_COMMANDS = {"echo", "printf", "grep", "rg", "git"}
SHELL_COMMANDS = {"bash", "sh", "zsh", "eval"}
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][\w-]*)\1")
SHELL_WORD = re.compile(r"(?:^|[\s;&|(/])(?:bash|sh|zsh|eval)\b")
SIMPLE_WORDS = re.compile(r"[A-Za-z0-9_./-]+(?:[ \t]+[A-Za-z0-9_./-]+)*\Z")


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
            graphql_code = re.sub(r'""".*?"""|"(?:\\.|[^"\\])*"|#[^\n]*', ' ', document, flags=re.S)
            if re.search(r"(?:\A|\})\s*mutation\b", graphql_code, re.I):
                return True
            if document in {"-", ""} or re.fullmatch(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?", document):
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


def _scan_command(command: str) -> str:
    """Remove comments and file heredoc data without losing executable lines."""
    out: list[str] = []
    pending: list[str] = []
    quote = None
    line_start = 0
    i = 0
    n = len(command)
    while i < n:
        char = command[i]
        if char == "\\" and quote != "'":
            out.append(command[i:i + 2])
            i += 2
            continue
        if quote:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "#" and (i == 0 or command[i - 1] in " \t\n;(&|"):
            end = command.find("\n", i)
            i = n if end < 0 else end
            continue
        elif char == "$" and command.startswith("$((", i):
            end = command.find("))", i + 3)
            if end >= 0:
                out.append("0")
                i = end + 2
                continue
        elif char == "<" and command.startswith("<<<", i):
            out.append("<<<")
            i += 3
            continue
        elif char == "<" and command.startswith("<<", i):
            match = HEREDOC.match(command, i)
            if match:
                pending.append(match.group(2))
                out.append(" ")
                i = match.end()
                continue
        if char == "\n" and quote is None:
            line = "".join(out[line_start:])
            out.append("\n")
            i += 1
            for delimiter in pending:
                body = []
                while i < n:
                    end = command.find("\n", i)
                    end = n if end < 0 else end
                    value = command[i:end]
                    i = min(n, end + 1)
                    if value.strip() == delimiter:
                        break
                    body.append(value)
                if _heredoc_runs_shell(line):
                    out.append(_scan_command("\n".join(body)))
                    out.append("\n")
            pending.clear()
            line_start = len(out)
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _heredoc_runs_shell(line: str) -> bool:
    for words in _commands(line):
        lead = next((word for word in words if not ASSIGNMENT.fullmatch(word)), "")
        if Path(lead).name in SHELL_COMMANDS:
            return True
        if lead in {"env", "command", "time", "nohup", "sudo", "exec"}:
            if any(Path(word).name in SHELL_COMMANDS for word in words[1:]):
                return True
    return False


def _extract_nested(command: str) -> tuple[str, dict[str, str], list[str]]:
    """Keep substitutions out of the outer lexer and return their shell text."""
    out: list[str] = []
    replacements: dict[str, str] = {}
    nested: list[str] = []
    substitution_count = 0
    quote = None
    i = 0
    n = len(command)
    while i < n:
        char = command[i]
        if char == "\\" and quote != "'":
            out.append(command[i:i + 2])
            i += 2
            continue
        if char == "'" and quote != '"':
            quote = None if quote == "'" else "'"
        elif char == '"' and quote != "'":
            quote = None if quote == '"' else '"'
        elif quote != "'" and (char == "`" or (char == "$" and command.startswith("$(", i))):
            tick = char == "`"
            start = i + (1 if tick else 2)
            if tick:
                end = command.find("`", start)
            else:
                depth = 1
                end = start
                while end < n and depth:
                    if command[end] == "(":
                        depth += 1
                    elif command[end] == ")":
                        depth -= 1
                    end += 1
                end -= 1 if depth == 0 else 0
            if end >= start and end < n:
                content = command[start:end]
                marker = f"__GH_TOKEN_SUB_{substitution_count}__"
                substitution_count += 1
                match = SUBSTITUTION.fullmatch(command[i:end + 1])
                if match:
                    replacements[marker] = match.group(1)
                else:
                    nested.append(content)
                out.append(marker)
                i = end + 1
                continue
        out.append(char)
        i += 1
    return "".join(out), replacements, nested


def _commands(command: str):
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    words = []
    for word in lexer:
        if word and all(char in ";&|()" for char in word):
            if words:
                yield words
            words = []
        else:
            words.append(word)
    if words:
        yield words


def _find_calls(command: str, exports: dict[str, str] | None = None, depth: int = 0):
    if depth > 3:
        return
    exports = dict(exports or {})
    command, replacements, nested = _extract_nested(_scan_command(command))
    outer_words = () if ("gh" not in command and "=" not in command
                         and not SHELL_WORD.search(command)) else _commands(command)
    for words in outer_words:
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
        lead = next((word for word in words if not ASSIGNMENT.fullmatch(word)), "")
        if lead in TEXT_COMMANDS:
            continue
        for index, word in enumerate(words):
            match = ASSIGNMENT.fullmatch(word)
            if match:
                local[match.group(1)] = match.group(2)
                continue
            if Path(word).name in SHELL_COMMANDS and depth < 3:
                for script in words[index + 1:]:
                    if " " in script and "gh" in script:
                        yield from _find_calls(script, local, depth + 1)
            if Path(word).name != "gh":
                continue
            call = words[index:]
            action = _gh_action(call) or _empty_token_action(call, local)
            if action:
                yield action, dict(local), replacements, call
    nested_results = {}
    for script in nested:
        if "gh" in script:
            if script not in nested_results:
                if SIMPLE_WORDS.fullmatch(script):
                    words = script.split()
                    action = _gh_action(words) or _empty_token_action(words, exports)
                    nested_results[script] = ((action, dict(exports), {}, words),) if action else ()
                else:
                    nested_results[script] = tuple(_find_calls(script, exports, depth + 1))
            yield from nested_results[script]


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
