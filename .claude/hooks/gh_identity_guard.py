#!/usr/bin/env python3
"""Guard pull-request and issue writes made through literal gh shell calls.

This stops mistakes, not a command built to get past it. It judges command text
as the shell would read it, quotes and joined lines included. It does not see
programs and scripts that call gh, gh aliases and extensions, direct HTTP, or
other machines. Unknown API addresses and GraphQL documents are judged as writes;
other run-time text such as wildcards, braces, and sourced files is not resolved.
A host that gh takes from the checkout's remote is not seen either.
An assignment is taken as made even when a condition, a function or a loop in a
pipe holds it. When the login, the operator or the command itself cannot be read,
or the command changes which account or settings gh uses, a covered write is refused.

`gh api` writes to pull requests and issues, and GraphQL mutations, are covered.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import neotoma_credentials, read_hook_input, state_dir  # noqa: E402

READS = {"pr": {"view", "list", "status", "checks", "diff", "checkout"},
         "issue": {"list", "view", "status"}}
# The options that take no value; every other one takes the next word, whatever it looks like.
API_FLAGS = {"-i", "--include", "--paginate", "--silent", "--slurp", "--verbose", "--help"}
FLAGS = set("""-d -e -f -h -s -w --admin --approve --auto --checkout --create-if-none
    --delete-branch --delete-last --disable-auto --draft --dry-run --edit-last --editor --fill --fill-first
    --fill-verbose --help --list --merge --no-maintainer-edit --rebase --remove-milestone --remove-parent
    --remove-type --request-changes --squash --undo --web --yes""".split())
ACTION_FLAGS = {"review": {"-a", "-c", "-r", "--comment"}, "merge": {"-m", "-r"}, "develop": {"-c", "-l"}}
FIELD_OPTIONS = {"-f", "-F", "--field", "--raw-field", "--input"}
# What else decides whose login gh uses. The check runs outside the command, so it
# cannot follow a command that changes one of these.
SETTINGS = ("GH_HOST", "GH_CONFIG_DIR", "XDG_CONFIG_HOME", "HOME",
            "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
ACCOUNT_CHANGES = {"login", "logout", "switch", "refresh"}
OTHER_USER = {"sudo", "doas", "su"}
SETTINGS_CHANGED = "the command changes which account or GitHub settings gh uses"
ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.S)
TOKEN_OPTIONS = {"-u": "user", "--user": "user", "-h": "host", "--hostname": "host"}
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")
TEXT_COMMANDS = {"echo", "printf", "grep", "rg", "git"}
SHELL_COMMANDS = {"bash", "sh", "zsh", "dash", "ksh", "eval"}
PIPES = {"|", "|&"}


def _deny(reason: str, action: str) -> int:
    remedy = {
        "the operator's login is not known":
            "python3 execution/scripts/verify_gh_identity.py --expect-login <agent-login>",
        SETTINGS_CHANGED: 'leave that change out: GH_TOKEN="$(gh auth token --user <agent-login>)" <only the write>',
    }.get(reason, 'GH_TOKEN="$(gh auth token --user <agent-login>)" <the same command>')
    message = f"Refused {action}: {reason}. Next step: {remedy}"
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
          "permissionDecision": "deny", "permissionDecisionReason": message}}))
    return 2


def _token_for_user(user: str, host: str | None) -> str:
    args = ["gh", "auth", "token", "--user", user, *(["--hostname", host] if host else [])]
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


def _options(words: list[str], flags: set[str]):
    """Yield each option with its value as gh reads them, and every other word under the name ""."""
    rest, closed = iter(words), False
    for word in rest:
        if closed or word == "-" or not word.startswith("-"):
            yield "", word
        elif word == "--":
            closed = True
        else:
            option, joined, value = word.partition("=")
            if not word.startswith("--"):  # flags may share the dash; the first option with a value ends them
                at = next((i for i in range(1, len(word)) if "-" + word[i] not in flags), len(word) - 1)
                option, joined, value = "-" + word[at], word[at + 1:], word[at + 1:].removeprefix("=")
            yield option, value if joined or option in flags else next(rest, "")


def _api_method(args: list[str]) -> str:
    """The method of a gh api call; a field or a body makes it POST."""
    method, body = "", False
    for option, value in _options(args, API_FLAGS):
        body = body or option in FIELD_OPTIONS
        if option in {"-X", "--method"}:
            method = value.upper()
    return method or ("POST" if body else "GET")


def _api_address(args: list[str]) -> str:
    return next((value for option, value in _options(args, API_FLAGS) if not option), "")


def _may_mutate(document: str) -> bool:
    """Whether a GraphQL document mutates, or its operation cannot be read here."""
    document = document.removeprefix("query=")
    if document.startswith("@"):
        try:
            source = Path(document[1:])
            with source.open("rb") as stream:
                data = stream.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                return True
            document = data.decode("utf-8")
        except (OSError, UnicodeError):
            return True
    code = re.sub(r'""".*?"""|"(?:\\.|[^"\\])*"|#[^\n]*', " ", document, flags=re.S)
    return document in {"", "-"} or bool(re.search(
        r"(?:\A|\})[\s,\ufeff]*(?:mutation\b|\$|\ue000|__GH_SUB_)", code, re.I))


def _api_write(args: list[str]) -> bool:
    address = _api_address(args)
    path = urllib.parse.urlsplit(address).path.split("?", 1)[0]
    parts = [urllib.parse.unquote(part).casefold() for part in path.strip("/").split("/")]
    graphql = parts in (["graphql"], ["api", "graphql"])
    options = list(_options(args, API_FLAGS))
    query = next((value for option, value in options
                  if option in {"-f", "-F", "--field", "--raw-field"} and value.startswith("query=")), None)
    unknown_address = not address or any(mark in address for mark in ("$", "\ue000", "__GH_SUB_"))
    named_method = any(option in {"-X", "--method"} for option, _ in options)
    # An address nobody can read with a named method is a REST call whatever fields it
    # carries: a harmless-looking query field must not decide for a PATCH or DELETE.
    if graphql or (unknown_address and query is not None and not named_method):
        if any(option == "--input" for option, _ in options):
            return True
        return _may_mutate(query or "")
    if _api_method(args) in {"GET", "HEAD"}:
        return False
    return any(part in {"pulls", "issues"} for part in parts) or unknown_address


def _parse(words: list[str]) -> tuple[list[str], dict[str, str]]:
    """The words of a gh pr or issue call that are no options, and its options."""
    names = [word for option, word in _options(words, FLAGS) if not option]
    given = list(_options(words, FLAGS | ACTION_FLAGS.get("".join(names[2:3]), set())))
    return ([word for option, word in given if not option],
            {"--repo" if option == "-R" else option: value for option, value in given if option})


def _gh_action(words: list[str]) -> str | None:
    if not words or Path(words[0]).name != "gh":
        return None
    names, options = _parse(words)
    if len(names) >= 2 and names[1] == "api" and "--help" not in options:
        return "gh api write" if _api_write(words[words.index("api") + 1:]) else None
    if len(names) < 2 or names[1] not in READS or "--help" in options:
        return None
    action = names[2] if len(names) > 2 else "command"
    return None if action in READS[names[1]] else f"gh {names[1]} {action}"


def _api_host_unreadable(words: list[str]) -> bool:
    """True for a gh api call whose address may be a full URL on another host: it
    starts with something the guard cannot read (a variable or a substitution) and
    no --hostname names the host."""
    names, options = _parse(words)
    if len(names) < 2 or names[1] != "api" or options.get("--hostname"):
        return False
    address = _api_address(words[words.index("api") + 1:])
    return not address or address.startswith(("$", "\ue000", "__GH_SUB_"))


def _host(words: list[str], default_repo: str) -> str | None:
    """The host a gh call names: an option, a URL, a repository, or an item."""
    names, options = _parse(words)
    if len(names) >= 2 and names[1] == "api":
        address = _api_address(words[words.index("api") + 1:])
        url_host = urllib.parse.urlsplit(address).hostname if "://" in address else None
        return options.get("--hostname") or (None if url_host == "api.github.com" else url_host)
    item = next((name for name in names if re.match(r"https?://[^/]+/[^/]+/[^/]+/(?:pull|issues)/\d", name)), "")
    # an address, or [host/]owner/name, or git@host:owner/name
    repo = re.sub(r"\A(?:\w+://)?(?:[^/@]*@)?", "", item or options.get("--repo") or default_repo)
    parts = repo.replace(":", "/", 1).split("/")
    return options.get("--hostname") or (parts[0] if len(parts) > 2 else None)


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
        # An empty token must not silently fall through for any REST write.
        if _api_method(words[words.index("api") + 1:]) not in {"GET", "HEAD"}:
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
        self.account_changed = False  # by a gh auth command, wherever it stands

    def add(self, content: str) -> str:
        if not _may_name_gh(content):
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

    def login(self, value: str) -> tuple[str, str]:
        """The user and host of `gh auth token --user X`, when that is the whole value."""
        text = self.text(value) if MARKER.fullmatch(value) else ""
        try:
            words = iter(shlex.split(re.sub(r"\s2>\s*/dev/null\s*\Z", "", text.replace("\\\n", ""))) if "auth" in text else ())
        except ValueError:
            return "", ""
        got = {"user": "", "host": ""}
        if [Path(next(words, "")).name, next(words, ""), next(words, "")] != ["gh", "auth", "token"]:
            return "", ""
        for word in words:
            option, _, named = word.partition("=")
            if option not in TOKEN_OPTIONS:
                return "", ""
            got[TOKEN_OPTIONS[option]] = named or next(words, "")
        return (got["user"], got["host"]) if LOGIN.fullmatch(got["user"]) else ("", "")


def _plain(text: str) -> str:
    """Text without the quotes, backslashes and joined lines a shell takes away."""
    return re.sub(r"\\\n|[\\'\"]", "", text)


def _may_name_gh(text: str) -> bool:
    return "gh" in text or "gh" in _plain(text) or "$'" in text


def _ansi_end(command: str, i: int) -> int:
    """The position after the $'...' text that starts at i."""
    end = i + 2
    while end < len(command) and command[end] != "'":
        end += 2 if command[end] == "\\" else 1
    if end >= len(command):
        raise ValueError("unclosed quote")
    return end + 1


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
        elif quote is None and command.startswith("$'", i):
            i = _ansi_end(command, i)
            continue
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
            out.append(command[i:i + 2].replace("\\\n", ""))  # a joined line leaves nothing
            i += 2
            continue
        if quote is None and command.startswith(("$'", '$"'), i):
            if command[i + 1] == "'":  # its escapes can spell any word
                end = _ansi_end(command, i)
                text = command[i + 2:end - 1].encode("latin-1", "backslashreplace")
                out.append(shlex.quote(text.decode("unicode_escape")))
                i = end - 1
            i += 1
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
            out.append(" ; ")
            i += 1
            for delimiter, literal in pending:
                text, i = _heredoc_body(command, i, delimiter)
                if runs_shell:  # its own process, so its variables stay inside
                    out.append(f"( {_scan_command(text, found)} ; ) ; ")
                elif not literal:  # the shell still runs substitutions in the data
                    at = 0
                    while at < len(text):
                        if text[at] == "`" or text.startswith("$(", at) and not text.startswith("$((", at):
                            content, at = _substitution(text, at)
                            out.append(found.add(content) + " ; ")
                        else:
                            at += 2 if text[at] == "\\" else 1
            pending.clear()
            line_start = len(out)
            continue
        if char == "\n" and quote is None:
            out.append(" ; ")
            line_start = len(out)
        else:
            out.append(char)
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
            if _starts_shell(words):
                return True
    return False


def _starts_shell(words: list[str]) -> bool:
    words = [word for word in words if not ASSIGNMENT.fullmatch(word) and word not in KEYWORDS]
    if words and words[0] in {"env", "command", "time", "nohup", "sudo", "exec"}:
        return any(Path(word).name in SHELL_COMMANDS for word in words[1:])
    return bool(words) and Path(words[0]).name in SHELL_COMMANDS


def _lexer(command: str):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    return lexer


def _commands(command: str):
    """Yield the words of each simple command, and between them the operators as text."""
    words = []
    gh_words = 0
    last = ""
    for word in _lexer(command):
        if word and all(char in ";&|()" for char in word):
            if words:
                yield words
            words = []
            gh_words = 0
            for operator in re.findall(r"[()]|[^()]+", word):
                if operator.strip(";") or last not in PIPES:  # a line may break after a pipe
                    yield operator
                    last = operator
        elif word != HEREDOC_HERE:
            words.append(word)
            last = ""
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
        self.export_all = False  # after set -a

    def copy(self):
        same = Shell(self.variables, self.exported)
        same.export_all = self.export_all
        return same

    def assign(self, name: str, value: str, export: bool = False) -> None:
        match = VARIABLE.fullmatch(value)
        if match:  # take the value now; the variable may change later
            value = self.variables.get(match.group(1), os.environ.get(match.group(1), ""))
        self.variables[name] = value
        if export or self.export_all or self.exported.get(name, os.environ.get(name)) is not None:
            self.exported[name] = value

    def known(self, word: str) -> str:
        """The word with a variable at its start replaced, when this command set it."""
        match = re.match(r"\$(?:\{(\w+)\}|(\w+))", word)
        value = self.variables.get(match.group(1) or match.group(2)) if match else None
        return word if value is None else value + word[match.end():]

    def unset(self, name: str) -> None:
        self.variables[name] = ""
        self.exported[name] = None


def _find_calls(command: str, shell: Shell | None = None, found: Substitutions | None = None, depth: int = 0):
    """Yield (action, exported variables, substitutions, words) for each covered gh write.

    The variables are None when the command changes other settings that decide the login.
    """
    if depth > 3:
        raise ValueError("nested too deeply")
    shell = shell.copy() if shell else Shell()
    found = found if found is not None else Substitutions()
    if not _may_name_gh(command):
        return
    command = _scan_command(command, found)
    outer: list[Shell] = []
    done: dict[tuple, bool] = {}

    def run(script, state):
        key = (script, tuple(state.exported.items()), tuple(state.variables.items()))
        if key not in done:
            done[key] = True
            yield from _find_calls(script, state, found, depth + 1)

    items = ["", *_commands(command), ""]
    feeds_shell = set()  # commands whose output reaches a shell further down the pipe
    shell_after = False
    for at in range(len(items) - 1, 0, -1):
        if isinstance(items[at], str):
            shell_after = shell_after and items[at] in {*PIPES, "(", ")"}
        elif shell_after:
            feeds_shell.add(at)
        else:
            shell_after = _starts_shell(items[at])
    for at, words in enumerate(items):
        if words == "(":
            outer.append(shell)
            shell = shell.copy()
        if words == ")":
            shell = outer.pop() if outer else shell
        if isinstance(words, str):
            continue
        for word in words:
            for marker in MARKER.findall(word):
                if not found.login(marker)[0]:
                    yield from run(found.text(marker), shell)
        # a stage of a pipe and a background command keep their variables to themselves
        alone = items[at - 1] in PIPES or items[at + 1] in {*PIPES, "&"}
        state = shell.copy() if alone else shell
        while words and words[0] in KEYWORDS:
            words = words[1:]
        if not words:
            continue
        if words[0] in {"export", "declare", "typeset", "readonly", "unset"}:
            options = "".join(word for word in words[1:] if word.startswith("-"))
            for word in words[1:]:
                match = ASSIGNMENT.fullmatch(word)
                name = match.group(1) if match else word
                if words[0] == "unset":
                    state.unset(word)
                elif match:
                    state.assign(*match.groups(), export=words[0] == "export" or "x" in options)
                elif word in state.variables and (words[0] == "export" or "x" in options):
                    state.exported[word] = state.variables[word]
                if words[0] == "export" and "n" in options:
                    state.exported[name] = None
            continue
        if words[0] == "set":
            for option in words[1:]:
                if option == "allexport" or re.match(r"[-+][A-Za-z]*a", option):
                    state.export_all = not option.startswith("+") and "+o" not in words
        if words[0] == "for" and len(words) > 1:
            state.variables.pop(words[1], None)  # its values are not followed
        if all(ASSIGNMENT.fullmatch(word) for word in words):
            for word in words:
                state.assign(*ASSIGNMENT.fullmatch(word).groups())
            continue
        lead = next(word for word in words if not ASSIGNMENT.fullmatch(word))
        if lead in TEXT_COMMANDS:
            if at in feeds_shell and lead in {"echo", "printf"}:
                yield from run(" ".join(words[words.index(lead) + 1:]), state)
            continue
        local = state.copy()
        env = shell_seen = taken = changed = False
        leading = True  # only here does the shell, or env, read an assignment
        for index, word in enumerate(words):
            match = ASSIGNMENT.fullmatch(word)
            if taken or (leading and match):
                if not taken:
                    local.assign(*match.groups(), export=True)
                taken = False
                continue
            name = word.rsplit("/", 1)[-1]
            if leading and re.match(r"\d*[<>]", word):
                continue
            if env and word.startswith("-"):
                option, joined, value = word.partition("=") if word.startswith("--") else (word[:2], word[2:], word[2:])
                if option in {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}:
                    taken = not joined
                    value = value if joined else "".join(words[index + 1:index + 2])
                    if option in {"-u", "--unset"}:
                        local.unset(value)
                    elif option in {"-S", "--split-string"}:
                        yield from run(value, local)
                elif word in {"-", "--ignore-environment"} or "i" in word and not word.startswith("--"):
                    local.unset("GH_TOKEN")
                    local.unset("GITHUB_TOKEN")
                    changed = True  # nothing is left to find a stored login with
                continue
            env = leading = name == "env"
            if name in SHELL_COMMANDS and not shell_seen:
                shell_seen = True  # its later words are the scripts, for any number of shell names
                for script in words[index + 1:]:
                    if len(script.split()) > 1:
                        yield from run(script, local)
            if name != "gh":
                continue
            call = ["gh", *(local.known(argument) for argument in words[index + 1:])]
            if call[1:2] == ["auth"] and not ACCOUNT_CHANGES.isdisjoint(call[2:3]):
                found.account_changed = True
            action = _gh_action(call) or _empty_token_action(call, local.exported)
            if action:
                given = local.exported.get("GH_TOKEN") or local.exported.get("GITHUB_TOKEN")
                other_user = not OTHER_USER.isdisjoint(words[:index])
                if any(name in local.variables for name in SETTINGS) or other_user or changed and not given:
                    yield action, None, found, call
                else:
                    yield action, dict(local.exported), found, call
                break


def _identity(words: list[str], exported: dict[str, str | None] | None, found: Substitutions) -> tuple[str, str]:
    if exported is None or found.account_changed:
        return "", SETTINGS_CHANGED
    if _api_host_unreadable(words):
        return "", "the API address cannot be resolved to a host, so the login cannot be checked against it"
    host = _host(words, exported.get("GH_REPO", os.environ.get("GH_REPO")) or "")
    env = os.environ.copy()
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if name in exported:
            value = exported[name]
            if value is None:
                env.pop(name, None)
                continue
            login, token_host = found.login(value)
            env[name] = _token_for_user(login, token_host) if login else value
    selected = env.get("GH_TOKEN") if "GH_TOKEN" in env else env.get("GITHUB_TOKEN")
    if selected == "":
        return "", "the token is empty"
    args = ["gh", "api", *(["--hostname", host] if host else []), "user", "--jq", ".login"]
    try:
        result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=5)
        login = result.stdout.strip() if result.returncode == 0 else ""
        return (login, "") if login else ("", "the login could not be read")
    except (OSError, subprocess.TimeoutExpired):
        return "", "the login could not be read"


def find_violation(command: str) -> tuple[str, str] | None:
    for action, exported, found, words in list(_find_calls(command)):  # all first: a later part may switch the account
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
        text = _plain(command)
        gh = re.search(r"\bgh\b", text)
        # The escapes in $'...' can spell gh, so there every pr, issue or api counts.
        call = re.search(r"\b(?:pr|issue|api)\b", text[gh.end() if gh else 0:]) if gh or "$'" in command else None
        if call:
            return _deny("the login could not be read", "gh api write" if call.group() == "api" else "gh pr/issue call")
        print(f"[gh-identity-guard] internal error: {type(exc).__name__}", file=sys.stderr)
        return 0
    return _deny(*violation) if violation else 0


if __name__ == "__main__":
    sys.exit(main())
