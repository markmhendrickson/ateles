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
TOKEN_COMMAND = re.compile(r"gh auth token --user ([A-Za-z0-9-]+)")
GH_SCOPE = re.compile(r"(?:^|[\s;&|(`])(?:[\w./-]*/)?gh\s+(?:(?:-R(?:\S+|\s+\S+)|--(?:repo|hostname)(?:=\S+|\s+\S+))\s+)*(?:pr|issue|api)\b")
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")
TEXT_COMMANDS = {"echo", "printf", "grep", "rg", "git"}
SHELL_COMMANDS = {"bash", "sh", "zsh", "eval"}
SHELL_WORD = re.compile(r"(?:^|[\s;&|(/])(?:bash|sh|zsh|eval)\b")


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
            if document in {"-", ""} or VARIABLE.fullmatch(document) or MARKER.fullmatch(document) or document == NO_GH:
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
    if any(word == "--help" and not args[i - 1].startswith("-") for i, word in enumerate(args) if i):
        return None  # not when it is the value of an option such as -b
    if args[0] in READS:
        return f"gh {args[0]} {args[1] if len(args) > 1 else 'command'}" if len(args) < 2 or args[1] not in READS[args[0]] else None
    return "gh api write" if _api_write(args[1:]) else None


def _empty_token_action(words: list[str], assignments: dict[str, str]) -> str | None:
    if not any(assignments.get(name) == ""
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


HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][\w-]*)\1")
KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "{", "!", "time"}
VARIABLE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?\Z")
MARKER = re.compile(r"__GH_SUB_\d+__")
NO_GH = "\ue000"  # stands for a substitution whose text does not name gh
HEREDOC_HERE = "\ue001"  # stands for the heredoc mark on its command
MAX_GH_WORDS = 20
MAX_SUBSTITUTIONS = 2000


class Substitutions:
    """Every $( ) and backtick text that names gh, under one numbering for all levels."""

    def __init__(self):
        self.items: list[str] = []
        self.known: dict[str, str] = {}

    def add(self, content: str) -> str:
        if "gh" not in content:
            return NO_GH
        if content not in self.known:
            if len(self.items) >= MAX_SUBSTITUTIONS:
                raise ValueError("too many substitutions")
            self.known[content] = f"__GH_SUB_{len(self.items)}__"
            self.items.append(content)
        return self.known[content]

    def text(self, marker: str) -> str:
        index = int(marker[9:-2])
        return self.items[index] if index < len(self.items) else ""

    def login(self, value: str) -> str:
        """The user named by `gh auth token --user X`, when that is the whole value."""
        match = MARKER.fullmatch(value) and TOKEN_COMMAND.fullmatch(self.text(value).strip())
        return match.group(1) if match else ""


def _heredoc_body(command: str, i: int, delimiter: str) -> tuple[str, int]:
    """The lines from i up to the delimiter line, and the position after that line."""
    body = []
    while i < len(command):
        end = command.find("\n", i)
        end = len(command) if end < 0 else end
        value = command[i:end]
        i = min(len(command), end + 1)
        if value.strip() == delimiter:
            break
        body.append(value)
    return "\n".join(body), i


def _starts_comment(command: str, i: int) -> bool:
    return command[i] == "#" and (i == 0 or command[i - 1] in " \t\n;(&|")


def _substitution(command: str, i: int) -> tuple[str, int]:
    """The text of the substitution that starts at i, and the position after it."""
    if command[i] == "`":
        end = i + 1
        while end < len(command) and command[end] != "`":
            end += 2 if command[end] == "\\" else 1
        if end >= len(command):
            raise ValueError("unclosed backtick")
        return command[i + 1:end], end + 1
    start = i = i + 2
    levels = [None]  # the open quote at each bracket level
    pending = []
    while i < len(command):
        char, quote = command[i], levels[-1]
        if quote == "'":
            levels[-1] = None if char == "'" else quote
        elif char == "\\":
            i += 1
        elif command.startswith("$(", i):
            levels.append(None)
            i += 1
        elif quote:
            levels[-1] = None if char == quote else quote
        elif char in "'\"":
            levels[-1] = char
        elif _starts_comment(command, i):
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
            continue
        elif command.startswith("<<<", i):
            i += 2
        elif match := HEREDOC.match(command, i):
            pending.append(match.group(2))
            i = match.end()
            continue
        elif char == "\n" and pending:
            i += 1
            for delimiter in pending:
                _, i = _heredoc_body(command, i, delimiter)
            pending.clear()
            continue
        elif char == "(":
            levels.append(None)
        elif char == ")":
            levels.pop()
            if not levels:
                return command[start:i], i + 1
        i += 1
    raise ValueError("unclosed substitution")


def _scan_command(command: str, found: Substitutions) -> str:
    """Drop comments and heredoc data, and put a marker in place of every substitution."""
    out: list[str] = []
    pending: list[tuple[str, bool]] = []
    quote = None
    line_start = 0
    arithmetic = True
    i = 0
    n = len(command)
    while i < n:
        char = command[i]
        if char == "\\" and quote != "'":
            out.append(command[i:i + 2])
            i += 2
            continue
        if char == "$" and quote != "'" and arithmetic and command.startswith("$((", i):
            end = command.find("))", i + 3)
            if end >= 0:
                out.append("0")
                i = end + 2
                continue
            arithmetic = False  # none closes from here on
        if quote != "'" and (char == "`" or command.startswith("$(", i)):
            content, i = _substitution(command, i)
            out.append(found.add(content))
            continue
        if quote:
            quote = None if char == quote else quote
        elif char in "'\"":
            quote = char
        elif _starts_comment(command, i):
            end = command.find("\n", i)
            i = n if end < 0 else end
            continue
        elif command.startswith("<<<", i):
            out.append("<<<")
            i += 3
            continue
        elif match := HEREDOC.match(command, i):
            pending.append((match.group(2), bool(match.group(1))))
            out.append(f" {HEREDOC_HERE} ")
            i = match.end()
            continue
        if char == "\n" and quote is None and pending:
            runs_shell = _heredoc_runs_shell("".join(out[line_start:]))
            out.append("\n")
            i += 1
            for delimiter, literal in pending:
                text, i = _heredoc_body(command, i, delimiter)
                if runs_shell:  # its own process, so its variables stay inside
                    out.append(f"( {_scan_command(text, found)}\n )\n")
                elif not literal:  # the shell still runs substitutions in the data
                    at = 0
                    while at < len(text):
                        if text[at] == "`" or text.startswith("$(", at) and not text.startswith("$((", at):
                            content, at = _substitution(text, at)
                            out.append(found.add(content) + "\n")
                        else:
                            at += 2 if text[at] == "\\" else 1
            pending.clear()
            line_start = len(out)
            continue
        out.append(char)
        if char == "\n" and quote is None:
            line_start = len(out)
        i += 1
    return "".join(out)


def _heredoc_runs_shell(line: str) -> bool:
    """Whether the command that takes a heredoc, or a stage of its pipe, is a shell."""
    groups: list[list[list[str]]] = [[[]]]
    for word in _lexer(line):
        if word and all(char in ";&|()" for char in word):
            if ";" in word or "&&" in word or "||" in word or word == "&":
                groups.append([[]])
            else:
                groups[-1].append([])
        else:
            groups[-1][-1].append(word)
    for group in groups:
        if not any(HEREDOC_HERE in words for words in group):
            continue
        for words in group:
            words = [word for word in words if not ASSIGNMENT.fullmatch(word) and word not in KEYWORDS]
            lead = words[0] if words else ""
            if Path(lead).name in SHELL_COMMANDS:
                return True
            if lead in {"env", "command", "time", "nohup", "sudo", "exec"}:
                if any(Path(word).name in SHELL_COMMANDS for word in words[1:]):
                    return True
    return False


def _lexer(command: str):
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    return lexer


def _commands(command: str):
    """Yield the words of each simple command, and "(" or ")" where a subshell starts or ends."""
    words = []
    gh_words = 0
    for word in _lexer(command):
        if word and all(char in ";&|()" for char in word):
            if words:
                yield words
            words = []
            gh_words = 0
            yield from (char for char in word if char in "()")
        elif word != HEREDOC_HERE:
            words.append(word)
            if word.rsplit("/", 1)[-1] == "gh" and words[0] not in TEXT_COMMANDS:
                gh_words += 1
                if gh_words > MAX_GH_WORDS:
                    raise ValueError("too many gh words in one command")
    if words:
        yield words


class Shell:
    """Variables of one shell level: all of them, and those a program it starts can see."""

    def __init__(self, variables=None, exported=None):
        self.variables = dict(variables or {})
        self.exported = dict(exported or {})

    def copy(self):
        return Shell(self.variables, self.exported)

    def assign(self, name: str, value: str, export: bool = False) -> None:
        match = VARIABLE.fullmatch(value)
        if match:  # take the value now; the variable may change later
            value = self.variables.get(match.group(1), os.environ.get(match.group(1), ""))
        self.variables[name] = value
        if export or self.exported.get(name, os.environ.get(name)) is not None:
            self.exported[name] = value

    def unset(self, name: str) -> None:
        self.variables[name] = ""
        self.exported[name] = None


def _find_calls(command: str, shell: Shell | None = None, found: Substitutions | None = None, depth: int = 0):
    """Yield (action, exported variables, substitutions, words) for each covered gh write."""
    if depth > 3:
        raise ValueError("nested too deeply")
    shell = shell.copy() if shell else Shell()
    found = found if found is not None else Substitutions()
    if "gh" not in command:
        return
    command = _scan_command(command, found)
    outer: list[Shell] = []
    done: dict[tuple, bool] = {}

    def run(script, state):
        key = (script, tuple(state.exported.items()), tuple(state.variables.items()))
        if key not in done:
            done[key] = True
            yield from _find_calls(script, state, found, depth + 1)

    for words in _commands(command):
        if words == "(":
            outer.append(shell)
            shell = shell.copy()
            continue
        if words == ")":
            shell = outer.pop() if outer else shell
            continue
        for word in words:
            for marker in MARKER.findall(word):
                if not found.login(marker):
                    yield from run(found.text(marker), shell)
        while words and words[0] in KEYWORDS:
            words = words[1:]
        if not words:
            continue
        if words[0] in {"export", "unset"}:
            for word in words[1:]:
                match = ASSIGNMENT.fullmatch(word)
                if words[0] == "unset":
                    shell.unset(word)
                elif match:
                    shell.assign(match.group(1), match.group(2), export=True)
                elif word in shell.variables:
                    shell.exported[word] = shell.variables[word]
            continue
        if all(ASSIGNMENT.fullmatch(word) for word in words):
            for word in words:
                shell.assign(*ASSIGNMENT.fullmatch(word).groups())
            continue
        if next(word for word in words if not ASSIGNMENT.fullmatch(word)) in TEXT_COMMANDS:
            continue
        local = shell.copy()
        env = shell_seen = False
        gh_words = 0
        for index, word in enumerate(words):
            match = ASSIGNMENT.fullmatch(word)
            if match:
                local.assign(*match.groups(), export=True)
                continue
            name = word.rsplit("/", 1)[-1]
            if env and word in {"-u", "--unset"} and index + 1 < len(words):
                local.unset(words[index + 1])
            elif env and word.startswith("--unset="):
                local.unset(word[8:])
            elif env and word in {"-i", "-", "--ignore-environment"}:
                for token in ("GH_TOKEN", "GITHUB_TOKEN"):
                    local.unset(token)
            env = env or name == "env"
            if name in SHELL_COMMANDS and not shell_seen:
                shell_seen = True  # its later words are the scripts, for any number of shell names
                for script in words[index + 1:]:
                    if " " in script:
                        yield from run(script, local)
            if name != "gh":
                continue
            gh_words += 1
            if gh_words > MAX_GH_WORDS:
                raise ValueError("too many gh words in one command")
            call = words[index:]
            action = _gh_action(call) or _empty_token_action(call, local.exported)
            if action:
                yield action, dict(local.exported), found, call
                break


def _identity(words: list[str], exported: dict[str, str | None], found: Substitutions) -> tuple[str, str]:
    host = None
    for i, word in enumerate(words):
        if word == "--hostname" and i + 1 < len(words):
            host = words[i + 1]
        elif word.startswith("--hostname="):
            host = word.split("=", 1)[1]
    env = os.environ.copy()
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if name in exported:
            value = exported[name]
            if value is None:
                env.pop(name, None)
                continue
            login = found.login(value)
            env[name] = _token_for_user(login, host) if login else value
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
    for action, exported, found, words in _find_calls(command.replace("\\\n", " ")):
        login, error = _identity(words, exported, found)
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
