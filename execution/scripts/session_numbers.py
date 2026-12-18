#!/usr/bin/env python3
"""Count tokens and repository activity in agent session transcripts; numbers only.

Reads Claude (``~/.claude/projects``, sub-agent files included), Codex
(``~/.codex/sessions`` and ``~/.codex/archived_sessions``, ``.jsonl`` and
``.jsonl.zst``) and Cursor (``~/.cursor/projects/*/agent-transcripts``)
session files, streaming line by line with the readers in
``session_redactor.py``, and prints one JSON report on standard output. It
writes nothing else: no file, no folder, no Neotoma record. It never changes a
transcript.

The report holds NUMBERS ONLY. No text from a transcript, no path, no command
and no tool input is ever printed. What is printed besides counts:

* a harness name, a session id (the harness's own id when it is a UUID,
  otherwise a hash of the file's path, or for Codex a hash of the identity
  its token events are counted under), timestamps and months;
* a model name, when it is a plain identifier (below), otherwise ``other``;
* a repository NAME (the last component of a repository's directory), when it
  is a plain identifier, otherwise ``other``; never the path to it.

A plain identifier passes one allow-list (``_safe_identifier``), applied to
every transcript-derived string before it is printed or used as a key: the
model names behind ``tokens_by_model`` and the repository names behind
``repository``, ``file_edits_by_repository``, ``git_commits_by_repository``
and the ``--table`` rows. It accepts at most 40 characters of letters, digits,
``-`` and ``_`` (a model name: lowercase only, plus at most one ``:`` tag that
is not all digits, as in ``gpt-oss:20b``), with at least one letter, in words
of letters or digits joined by those separators. A word of letters and digits
mixed is at most 4 characters, a word of digits at most 8 (a date), a word of
letters at most 12 in a model name and 24 in a repository name.

The dot rule, decided explicitly: a name may hold ONE dot, and only as a
version number: a digit before it and a whole word of digits after it (as in
``claude-3.5-sonnet`` or ``name-4.5``), which a domain's last
label never is. So a dotted numeric address (two or more
dots, with or without a port or suffix), a DNS-style name (any dot with a
letter next to it, as in a host name or a domain), an IPv6 shape (two or more
colons), a host with a port (a colon before digits only), a URL, a path (slash
or backslash), an at sign, a space or control character, a run longer than 40
characters, and a bare number all print as ``other``, never as themselves. The
cost is that a repository named like ``my-repo.v2`` prints as ``other`` too.
The problem kinds in ``files`` and the notices are fixed text from this
script.

Per session: first and last timestamp, month (of the first timestamp; from the
file's modification time, and marked so, when the file records none), input,
output, cache-read and cache-write tokens in total and by model, file-edit and
git-commit counts per repository name taken from tool calls, and tool-use
counts by category (code, mail, calendar, browser, database, other). A token
field is null, not zero, when the harness records no such count: Cursor
transcripts record no tokens at all, and Codex records no cache writes.

Each token is counted once:

* Claude writes one line per content block of a message, each repeating the
  message's usage, and a resumed or forked session repeats earlier messages
  in a new file. Usage is keyed by message id (falling back to request id,
  then line uuid) across every Claude file read; each field takes its largest
  value for that key, and the tokens go to the owning file (below).
* Codex ``token_count`` events are cumulative per session. Each event adds the
  difference from the session's previous total; an event already seen adds
  nothing and only moves the baseline. An event is known by its file's
  identity, timestamp and totals. A file's identity is the session id its
  first ``session_meta`` records; a file that records none is known by its
  file name (Codex keeps a rollout's name when it archives it), so an archived
  copy repeats its events but an independent session, or another file without
  ``session_meta``, with equal values does not.
  An event earlier than the session's start (its first ``session_meta``) was
  replayed from the session a fork came from. It is skipped only when that
  parent, named by the ``forked_from_id`` the fork's ``session_meta`` records,
  was read, started before the fork, and holds the same timestamp and totals:
  the parent's file counted it. Otherwise it counts here, and when the parent
  is not named or was not read the count is uncertain: the number of such
  events is reported in a ``codex_replay_unverified`` notice, never silently
  dropped. An unrelated session with equal values never cancels a replay. A
  total that goes down starts a new count rather than subtracting. Codex's
  ``input_tokens`` includes cached input, so ``input`` here is input minus
  cached input and ``cache_read`` is the cached input, as Claude reports them.
* Tool calls repeated by a resume or fork are keyed by their call id and
  counted once.

A Claude message or a tool call found in several files belongs to the file
with the earliest first timestamp, then the earliest last timestamp, so a
parent keeps its own work even when a resumed copy starts at the same moment;
a file that records no time ranks last. Codex events are settled after every
file is read, so whether a fork's parent holds a replayed event does not
depend on the order files are read; files are settled in order of their first
recorded timestamp, so of two copies of one session the earlier keeps the
events.

A file edit is one file named by an edit tool call (Claude ``Edit``,
``Write``, ``MultiEdit``, ``NotebookEdit``; Codex ``apply_patch``, one per
file in the patch; Cursor's edit tools). A git commit is one ``git commit``
invocation in a shell tool call: an attempt, since the transcript's tool
result is not read. A path's repository is found by walking up to a ``.git``
entry on this machine (a linked worktree resolves to its main repository's
name); when none exists any more, the directory after a ``repos`` component
names it, with a ``-wt-<slug>`` worktree suffix removed; otherwise it is
``unresolved``. Relative paths resolve against the working directory the
transcript records.

A file that cannot be read, decompressed or parsed is counted and reported by
kind in ``files``, never silently skipped; so is each line that is not JSON.
``--table`` prints the same missing-input count, per-harness file counts, problem
kinds and notices below the table. Run as a program, the script refuses to run when a network module is already
imported (``cli``). ``main`` itself does not check, so a caller that has
loaded one for its own reasons, such as a test runner, can call it in-process.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import session_redactor as sr  # noqa: E402 - sibling script, path set above

DEFAULT_ROOTS = (
    "~/.claude/projects",
    "~/.codex/sessions",
    "~/.codex/archived_sessions",
    "~/.cursor/projects",
)
HARNESSES = ("claude", "codex", "cursor")
TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write")
CATEGORIES = ("code", "mail", "calendar", "browser", "database", "other")
UNRESOLVED = "unresolved"
OTHER = "other"
# Sorts after every ISO timestamp, so a file that records no time comes last.
_NO_TIME = "~"

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_MODEL_TOKEN = re.compile(r"[a-z0-9]+(?:[-._:][a-z0-9]+)*")
_NAME_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-._][A-Za-z0-9]+)*")
_WORD_SPLIT = re.compile(r"[-._:]")
# The one dot a name may hold: a version number, a digit before it and a
# whole word of digits after it (a domain's last label is never all digits).
_VERSION_DOT = re.compile(r"[0-9]\.[0-9]+(?=$|[-_:])")
# A colon before digits only is a port, not a model tag.
_PORT_TAG = re.compile(r":[0-9]+$")
_IDENTIFIER_MAX = 40
_WORKTREE_SUFFIX = re.compile(r"-wt-.*$")

_CLAUDE_CALL_BLOCKS = ("tool_use", "server_tool_use", "mcp_tool_use")
_CODEX_CALL_ITEMS = ("function_call", "custom_tool_call", "local_shell_call")
_CURSOR_CALL_BLOCKS = ("tool_use", "tool_call", "function_call")
_INPUT_KEYS = ("input", "arguments", "args", "parameters")

# Edit tools, by name, with the input keys that name the edited file.
_EDIT_TOOLS = {
    "edit",
    "write",
    "multiedit",
    "notebookedit",
    "edit_file",
    "search_replace",
    "strreplace",
    "str_replace",
    "write_file",
    "create_file",
    "delete_file",
    "edit_notebook",
}
_PATH_KEYS = ("file_path", "notebook_path", "target_file", "target_notebook", "path")
_PATCH_TOOLS = {"apply_patch"}
_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$", re.MULTILINE)
_SHELL_TOOLS = {
    "bash",
    "shell",
    "shell_command",
    "exec_command",
    "local_shell_call",
    "run_terminal_cmd",
    "run_terminal_command",
    "terminal",
}
_CODE_TOOLS = _EDIT_TOOLS | _PATCH_TOOLS | _SHELL_TOOLS | {
    "read",
    "glob",
    "grep",
    "ls",
    "read_file",
    "list_dir",
    "codebase_search",
    "grep_search",
    "file_search",
    "notebookread",
    "bashoutput",
    "killshell",
    "view_image",
    "write_stdin",
}
# Checked in this order against the lowercased tool name, then (for a shell
# call) against its command words; the first match is the category.
_CATEGORY_WORDS = (
    ("mail", ("gmail", "email", "mail")),
    ("calendar", ("calendar",)),
    ("browser", ("browser", "chrome", "playwright", "puppeteer", "webfetch", "websearch", "web_search", "web_fetch", "computer")),
    ("database", ("neotoma", "sql", "postgres", "supabase", "database", "parquet", "duckdb", "mongo", "redis")),
)
_COMMAND_WORDS = (
    ("mail", re.compile(r"\bgws\s+gmail\b|\b(?:sendmail|mutt|msmtp)\b")),
    ("calendar", re.compile(r"\bgws\s+calendar\b")),
    ("database", re.compile(r"\b(?:psql|sqlite3|mysql|duckdb|mongosh|redis-cli|neotoma)\b")),
    ("browser", re.compile(r"\b(?:playwright|puppeteer|chromium|google-chrome)\b")),
)
# git options that take a separate value before the subcommand.
_GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
_SEGMENT_SPLIT = re.compile(r"&&|\|\||[;|\n]")
_ENV_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")


# ---------------------------------------------------------------------------
# Small helpers.
# ---------------------------------------------------------------------------


def _int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _timestamp(value) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e11 else value
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(moment: datetime | None) -> str | None:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


def _safe_identifier(value, *, model: bool) -> str:
    """``value`` when it passes the allow-list (module docstring), else ``other``.

    The one gate for any transcript-derived string that is printed or used as
    a key; anything not shaped like a plain name is refused, never echoed.
    """
    if not isinstance(value, str) or not value or len(value) > _IDENTIFIER_MAX:
        return OTHER
    pattern = _MODEL_TOKEN if model else _NAME_TOKEN
    if not pattern.fullmatch(value) or not any(c.isalpha() for c in value):
        return OTHER
    if value.count(".") > 1 or ("." in value and not _VERSION_DOT.search(value)):
        return OTHER
    if value.count(":") > (1 if model else 0) or _PORT_TAG.search(value):
        return OTHER
    letters = 12 if model else 24
    for word in _WORD_SPLIT.split(value):
        if word.isdigit():
            limit = 8
        elif word.isalpha():
            limit = letters
        else:
            limit = 4
        if len(word) > limit:
            return OTHER
    return value


def _model_name(value) -> str:
    return _safe_identifier(value, model=True)


def _plain_name(name) -> str:
    return _safe_identifier(name, model=False)


def _repo_label(name) -> str:
    """A repository key as printed: the fixed labels, or a name that passes."""
    return name if name in (UNRESOLVED, OTHER) else _plain_name(name)


def _model_label(name) -> str:
    return name if name == OTHER else _model_name(name)


def _session_key(value, path: Path) -> str:
    if isinstance(value, str) and _UUID.fullmatch(value.lower()):
        return value.lower()
    return _name_key(str(path.resolve()))


def _name_key(text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    return f"h-{digest[:16]}"


# ---------------------------------------------------------------------------
# Repository names.
# ---------------------------------------------------------------------------


class RepoResolver:
    """The repository NAME a path belongs to; never the path itself."""

    def __init__(self) -> None:
        self._cache: dict[str, str] = {}

    def name_for(self, path: str | None, base: str | None = None) -> str:
        if not isinstance(path, str) or not path.strip():
            return UNRESOLVED
        text = os.path.expanduser(path.strip())
        if not os.path.isabs(text):
            if not base:
                return UNRESOLVED
            text = os.path.join(os.path.expanduser(base), text)
        text = os.path.normpath(text)
        if text not in self._cache:
            self._cache[text] = self._resolve(text)
        return self._cache[text]

    @staticmethod
    def _resolve(text: str) -> str:
        current = Path(text)
        for candidate in (current, *current.parents):
            if candidate == candidate.parent:
                break
            marker = candidate / ".git"
            try:
                if marker.is_dir():
                    return _plain_name(candidate.name)
                if marker.is_file():
                    return _plain_name(_worktree_main_name(marker) or candidate.name)
            except OSError:
                continue
        parts = Path(text).parts
        for index, part in enumerate(parts[:-1]):
            if part == "repos":
                return _plain_name(_WORKTREE_SUFFIX.sub("", parts[index + 1]))
        return UNRESOLVED


def _worktree_main_name(marker: Path) -> str | None:
    """A linked worktree's ``.git`` file names ``<repo>/.git/worktrees/<x>``,
    or ``<repo>.git/worktrees/<x>`` for a bare repository."""
    try:
        with open(marker, encoding="utf-8", errors="replace") as handle:
            first = handle.readline(4096)
    except OSError:
        return None
    if not first.startswith("gitdir:"):
        return None
    gitdir = Path(first[len("gitdir:") :].strip())
    parts = gitdir.parts
    if len(parts) < 3 or parts[-2] != "worktrees":
        return None
    if parts[-3] == ".git":  # <repo>/.git/worktrees/<x>
        return parts[-4] if len(parts) >= 4 else None
    if parts[-3].endswith(".git"):  # a bare repository: <repo>.git/worktrees/<x>
        return parts[-3].removesuffix(".git") or None
    return None


# ---------------------------------------------------------------------------
# Tool calls.
# ---------------------------------------------------------------------------


def category_of(name: str, command: str | None = None) -> str:
    lowered = name.lower()
    for category, words in _CATEGORY_WORDS:
        if any(word in lowered for word in words):
            return category
    if command:
        for category, pattern in _COMMAND_WORDS:
            if pattern.search(command):
                return category
    if lowered in _CODE_TOOLS or lowered.rsplit("__", 1)[-1] in _CODE_TOOLS:
        return "code"
    return "other"


def _as_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            loaded = json.loads(value)
        except (ValueError, RecursionError):
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def _command_text(value) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        if len(value) >= 3 and value[1] in ("-lc", "-c") and value[0].endswith("sh"):
            return value[2]
        return shlex.join(value)
    return None


def git_commit_dirs(command: str, cwd: str | None) -> list[str | None]:
    """One entry per ``git commit`` invocation: the directory it runs in."""
    current = cwd
    found: list[str | None] = []
    for segment in _SEGMENT_SPLIT.split(command):
        try:
            words = shlex.split(segment)
        except ValueError:
            words = segment.split()
        while words and (_ENV_ASSIGNMENT.fullmatch(words[0]) or words[0] in ("env", "(", "{")):
            words = words[1:]
        while words and words[0] in ("bash", "sh", "zsh") and len(words) >= 3 and words[1] in ("-c", "-lc"):
            found.extend(git_commit_dirs(words[2], current))
            words = []
        if not words:
            continue
        if words[0] in ("cd", "pushd") and len(words) >= 2 and not words[1].startswith("-"):
            current = _join(current, words[1])
            continue
        if os.path.basename(words[0]) != "git":
            continue
        directory = current
        index = 1
        while index < len(words):
            word = words[index]
            if word in _GIT_VALUE_OPTIONS:
                if word == "-C" and index + 1 < len(words):
                    directory = _join(directory, words[index + 1])
                index += 2
                continue
            if word.startswith("--git-dir=") or word.startswith("--work-tree="):
                directory = _join(directory, word.split("=", 1)[1])
            if word.startswith("-"):
                index += 1
                continue
            break
        if index < len(words) and words[index] == "commit":
            found.append(directory)
    return found


def _join(base: str | None, target: str) -> str | None:
    target = os.path.expanduser(target)
    if os.path.isabs(target):
        return target
    if base is None:
        return None
    return os.path.join(base, target)


@dataclass
class ToolCall:
    name: str
    tool_input: dict
    call_id: str | None
    workdir: str | None


def _claude_calls(obj: dict) -> list[ToolCall]:
    if obj.get("type") != "assistant":
        return []
    message = obj.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    calls = []
    for block in content:
        if isinstance(block, dict) and block.get("type") in _CLAUDE_CALL_BLOCKS:
            name = block.get("name")
            calls.append(
                ToolCall(
                    name if isinstance(name, str) else "",
                    _as_dict(block.get("input")),
                    block.get("id") if isinstance(block.get("id"), str) else None,
                    None,
                )
            )
    return calls


def _codex_calls(obj: dict) -> list[ToolCall]:
    payload = obj.get("payload")
    if obj.get("type") != "response_item" or not isinstance(payload, dict):
        return []
    kind = payload.get("type")
    if kind not in _CODEX_CALL_ITEMS:
        return []
    call_id = payload.get("call_id") if isinstance(payload.get("call_id"), str) else None
    if kind == "local_shell_call":
        action = _as_dict(payload.get("action"))
        tool_input = {"command": action.get("command"), "workdir": action.get("working_directory")}
        return [ToolCall("local_shell_call", tool_input, call_id, tool_input["workdir"])]
    name = payload.get("name") if isinstance(payload.get("name"), str) else ""
    raw = payload.get("arguments") if kind == "function_call" else payload.get("input")
    tool_input = _as_dict(raw)
    if not tool_input and isinstance(raw, str):
        tool_input = {"input": raw}
    workdir = tool_input.get("workdir")
    return [ToolCall(name, tool_input, call_id, workdir if isinstance(workdir, str) else None)]


def _cursor_calls(obj) -> list[ToolCall]:
    calls: list[ToolCall] = []

    def walk(value) -> None:
        if isinstance(value, dict):
            kind = value.get("type")
            name = value.get("name")
            is_call = isinstance(name, str) and (
                kind in _CURSOR_CALL_BLOCKS
                or (any(k in value for k in _INPUT_KEYS) and "content" not in value)
            )
            if is_call:
                tool_input = {}
                for key in _INPUT_KEYS:
                    if key in value:
                        tool_input = _as_dict(value[key])
                        break
                call_id = value.get("id") if isinstance(value.get("id"), str) else None
                calls.append(ToolCall(name, tool_input, call_id, None))
                return
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(obj)
    return calls


# ---------------------------------------------------------------------------
# Per-session accumulation.
# ---------------------------------------------------------------------------


def _empty_tokens() -> dict:
    return {f: None for f in TOKEN_FIELDS}


def _add_tokens(into: dict, amounts: dict) -> None:
    for name in TOKEN_FIELDS:
        value = amounts.get(name)
        if value is None:
            continue
        into[name] = (into[name] or 0) + value


@dataclass
class Session:
    harness: str
    session_id: str
    first: datetime | None = None
    last: datetime | None = None
    mtime: datetime | None = None
    files: int = 0
    subagent_files: int = 0
    cwd: str | None = None
    tokens: dict = field(default_factory=_empty_tokens)
    tokens_by_model: dict = field(default_factory=dict)
    edits: Counter = field(default_factory=Counter)
    commits: Counter = field(default_factory=Counter)
    tools: Counter = field(default_factory=Counter)

    def seen(self, moment: datetime | None) -> None:
        if moment is None:
            return
        if self.first is None or moment < self.first:
            self.first = moment
        if self.last is None or moment > self.last:
            self.last = moment

    def add_tokens(self, model: str, amounts: dict) -> None:
        _add_tokens(self.tokens, amounts)
        _add_tokens(self.tokens_by_model.setdefault(model, _empty_tokens()), amounts)

    @property
    def month(self) -> str | None:
        moment = self.first or self.mtime
        return moment.strftime("%Y-%m") if moment else None


@dataclass
class FileStats:
    seen: int = 0
    read: int = 0
    subagent_files: int = 0
    lines: int = 0
    lines_unparseable: int = 0
    problems: Counter = field(default_factory=Counter)


class Extractor:
    """Counts across every file of a run; holds ids and numbers, never text."""

    def __init__(self) -> None:
        self.repos = RepoResolver()
        self.sessions: dict[tuple[str, str], Session] = {}
        self.files: dict[str, FileStats] = defaultdict(FileStats)
        # Claude usage keyed by message: [session key, model, *TOKEN_FIELDS].
        self._claude_usage: dict[str, list] = {}
        # Codex files read, in read order, settled once all are known.
        self._codex_files: list[tuple] = []
        # Codex events counted without a read parent to check them against.
        self.codex_unverified = 0
        # Tool calls keyed by (harness, call id): [rank, session key, counts].
        self._calls: dict[tuple[str, str], list] = {}

    # -- one file ---------------------------------------------------------

    def read_file(self, path: Path) -> "_FileState | None":
        """Read one file; its state when it was read, None when it was not."""
        harness = sr.harness_of(path)
        stats = self.files[harness]
        stats.seen += 1
        if harness not in HARNESSES:
            # Not under a known harness folder, so its format cannot be told.
            stats.problems["skipped_unknown_harness"] += 1
            return None
        subagent = "/subagents/" in path.as_posix()
        if subagent:
            stats.subagent_files += 1
        state = _FileState(harness=harness, path=path)
        try:
            stream, close = sr.open_stream(path)
        except sr.ZstdUnavailable:
            stats.problems["skipped_zstd_unavailable"] += 1
            return None
        except OSError as exc:
            stats.problems[f"unreadable_{type(exc).__name__}"] += 1
            return None
        complete = False
        parsed_any = False
        lines = 0
        try:
            try:
                for raw in sr.iter_lines(stream):
                    if not raw.strip():
                        continue
                    lines += 1
                    stats.lines += 1
                    try:
                        obj = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError, RecursionError):
                        stats.lines_unparseable += 1
                        continue
                    parsed_any = True
                    if isinstance(obj, dict):
                        self._line(state, obj)
                complete = True
            finally:
                close(complete)
        except sr.OversizedLine:
            stats.problems["incomplete_oversized_line"] += 1
        except sr.DecompressError:
            stats.problems["incomplete_decompress_error"] += 1
        except Exception as exc:  # noqa: BLE001 - one bad file never stops the run
            stats.problems[f"incomplete_{type(exc).__name__}"] += 1
        if not complete and not parsed_any:
            return None  # already counted above as incomplete
        if lines and not parsed_any:
            stats.problems["unparseable"] += 1
            return None
        if not lines:
            stats.problems["empty"] += 1
            return None
        stats.read += 1
        session = self._session(state)
        session.files += 1
        session.subagent_files += int(subagent)
        try:
            session.mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            pass
        session.seen(state.first)
        session.seen(state.last)
        if session.cwd is None:
            session.cwd = state.first_cwd
        return state

    def _session(self, state: "_FileState") -> Session:
        key = (state.harness, state.session_key())
        if key not in self.sessions:
            self.sessions[key] = Session(state.harness, key[1])
        return self.sessions[key]

    def _line(self, state: "_FileState", obj: dict) -> None:
        if state.harness == "claude":
            self._claude_line(state, obj)
        elif state.harness == "codex":
            self._codex_line(state, obj)
        elif state.harness == "cursor":
            self._cursor_line(state, obj)

    def _claude_line(self, state, obj: dict) -> None:
        state.note_time(_timestamp(obj.get("timestamp")))
        if state.raw_id is None and isinstance(obj.get("sessionId"), str):
            state.raw_id = obj["sessionId"]
        if isinstance(obj.get("cwd"), str):
            state.cwd = obj["cwd"]
            state.first_cwd = state.first_cwd or obj["cwd"]
        message = obj.get("message")
        if obj.get("type") == "assistant" and isinstance(message, dict):
            usage = message.get("usage")
            if isinstance(usage, dict):
                key = next(
                    (
                        v
                        for v in (message.get("id"), obj.get("requestId"), obj.get("uuid"))
                        if isinstance(v, str) and v
                    ),
                    None,
                )
                amounts = (
                    _int(usage.get("input_tokens")),
                    _int(usage.get("output_tokens")),
                    _int(usage.get("cache_read_input_tokens")),
                    _int(usage.get("cache_creation_input_tokens")),
                )
                if any(a is not None for a in amounts):
                    model = _model_name(message.get("model"))
                    if key is None:
                        state.pending_usage.append([model, *amounts])
                    else:
                        state.keyed_usage.append((key, model, amounts))
        for call in _claude_calls(obj):
            self._call(state, call, state.cwd)

    def _codex_line(self, state, obj: dict) -> None:
        moment = _timestamp(obj.get("timestamp"))
        state.note_time(moment)
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            return
        kind = obj.get("type")
        if kind == "session_meta":
            started = _timestamp(payload.get("timestamp")) or moment
            if state.raw_id is None and isinstance(payload.get("id"), str):
                state.raw_id = payload["id"]
                state.codex_start = started
                parent = payload.get("forked_from_id")
                state.codex_parent = parent if isinstance(parent, str) and parent else None
            state.note_time(started)
        if kind in ("session_meta", "turn_context"):
            if isinstance(payload.get("cwd"), str):
                state.cwd = payload["cwd"]
                state.first_cwd = state.first_cwd or payload["cwd"]
            if isinstance(payload.get("model"), str):
                state.model = _model_name(payload["model"])
        if kind == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            total = info.get("total_token_usage") if isinstance(info, dict) else None
            if isinstance(total, dict):
                values = tuple(
                    _int(total.get(f)) or 0
                    for f in ("input_tokens", "cached_input_tokens", "output_tokens")
                )
                state.codex_events.append((obj.get("timestamp"), moment, values, state.model))
        for call in _codex_calls(obj):
            self._call(state, call, call.workdir or state.cwd)

    def _cursor_line(self, state, obj: dict) -> None:
        state.note_time(_timestamp(obj.get("timestamp") or obj.get("createdAt")))
        for call in _cursor_calls(obj):
            self._call(state, call, state.cwd)

    def _call(self, state, call: ToolCall, cwd: str | None) -> None:
        # Counted now, so no tool input is held past its line.
        state.calls.append((call.call_id, self._call_counts(call, cwd)))

    # -- after all files ---------------------------------------------------

    def finish_file(self, state: "_FileState") -> None:
        session = self.sessions.get((state.harness, state.session_key()))
        if session is None:
            return
        owner = (state.harness, session.session_id)
        rank = state.rank()
        # A call or message repeated in several files (a resume or fork) goes
        # to the best-ranked file: the earliest start, then the earliest end,
        # so a parent keeps its own work even when a copy starts at the same
        # moment. The outcome does not depend on the order files are read.
        for call_id, counts in state.calls:
            if call_id is None:
                _apply_call(session, counts)
                continue
            key = (state.harness, call_id)
            held = self._calls.get(key)
            if held is None or rank < held[0]:
                self._calls[key] = [rank, owner, counts]
        for key, model, amounts in state.keyed_usage:
            held = self._claude_usage.get(key)
            if held is None:
                self._claude_usage[key] = [rank, owner, model, *amounts]
                continue
            if rank < held[0]:
                held[0], held[1], held[2] = rank, owner, model
            for index, amount in enumerate(amounts, start=3):
                if amount is not None and (held[index] is None or amount > held[index]):
                    held[index] = amount
        for model, *amounts in state.pending_usage:
            session.add_tokens(model, dict(zip(TOKEN_FIELDS, amounts)))
        if state.codex_events:
            self._codex_files.append(
                (
                    state.codex_identity(),
                    state.codex_parent,
                    state.codex_start,
                    owner,
                    state.codex_events,
                )
            )

    def _settle_codex(self) -> None:
        """Count each Codex event once (module docstring), files in read order."""
        held: dict[tuple, set] = defaultdict(set)
        starts: dict[tuple, datetime | None] = {}
        for identity, _parent, start, _owner, events in self._codex_files:
            held[identity].update((stamp, values) for stamp, _m, values, _model in events)
            known = starts.get(identity)
            if start is not None and (known is None or start < known):
                starts[identity] = start
        counted: set[tuple] = set()
        for identity, parent, start, owner, events in self._codex_files:
            session = self.sessions.get(owner)
            parent_key = ("id", parent) if parent else None
            parent_start = starts.get(parent_key) if parent_key else None
            parent_read = (
                parent_key in held
                and parent_key != identity
                and parent_start is not None
                and start is not None
                and parent_start < start
            )
            previous: tuple | None = None
            for stamp, moment, values, model in events:
                event = (stamp, values)
                replayed = moment is not None and start is not None and moment < start
                seen = (identity, *event) in counted
                if not seen and replayed and parent_read:
                    seen = event in held[parent_key]
                counted.add((identity, *event))
                if seen:
                    previous = values
                    continue
                if replayed and not parent_read:
                    self.codex_unverified += 1
                if previous is None or any(v < p for v, p in zip(values, previous)):
                    delta = values
                else:
                    delta = tuple(v - p for v, p in zip(values, previous))
                previous = values
                if session is None:
                    continue
                fresh_input, cached, output = delta
                session.add_tokens(
                    model,
                    {
                        "input": max(fresh_input - cached, 0),
                        "output": output,
                        "cache_read": cached,
                        "cache_write": None,
                    },
                )
        self._codex_files.clear()

    def _call_counts(self, call: ToolCall, cwd: str | None) -> tuple[str, Counter, Counter]:
        """A call's category, and its file edits and commits by repository name."""
        lowered = call.name.lower()
        command = None
        edits: Counter = Counter()
        commits: Counter = Counter()
        if lowered in _SHELL_TOOLS or lowered.rsplit("__", 1)[-1] in _SHELL_TOOLS:
            command = _command_text(call.tool_input.get("command") or call.tool_input.get("cmd"))
        if lowered in _EDIT_TOOLS:
            for key in _PATH_KEYS:
                if isinstance(call.tool_input.get(key), str):
                    edits[self.repos.name_for(call.tool_input[key], cwd)] += 1
                    break
        patch = None
        if lowered in _PATCH_TOOLS:
            patch = call.tool_input.get("input") or call.tool_input.get("patch")
        elif command and "*** Begin Patch" in command:
            patch = command
        if isinstance(patch, str):
            for match in _PATCH_FILE.finditer(patch):
                edits[self.repos.name_for(match.group(1), cwd)] += 1
        if command and "commit" in command:
            for directory in git_commit_dirs(command, cwd):
                commits[self.repos.name_for(directory or cwd, cwd)] += 1
        return category_of(call.name, command), edits, commits

    def settle(self) -> None:
        """Give each repeated message and call to the file that owns it."""
        for _rank, key, model, *amounts in self._claude_usage.values():
            session = self.sessions.get(key)
            if session is not None:
                session.add_tokens(model, dict(zip(TOKEN_FIELDS, amounts)))
        for _rank, key, counts in self._calls.values():
            session = self.sessions.get(key)
            if session is not None:
                _apply_call(session, counts)
        self._claude_usage.clear()
        self._calls.clear()
        self._settle_codex()


def _apply_call(session: Session, counts: tuple[str, Counter, Counter]) -> None:
    category, edits, commits = counts
    session.tools[category] += 1
    session.edits.update(edits)
    session.commits.update(commits)


@dataclass
class _FileState:
    harness: str
    path: Path
    raw_id: str | None = None
    cwd: str | None = None
    first_cwd: str | None = None
    model: str = OTHER
    codex_start: datetime | None = None
    codex_parent: str | None = None
    first: datetime | None = None
    last: datetime | None = None
    calls: list = field(default_factory=list)
    keyed_usage: list = field(default_factory=list)
    pending_usage: list = field(default_factory=list)
    codex_events: list = field(default_factory=list)

    def note_time(self, moment: datetime | None) -> None:
        if moment is None:
            return
        if self.first is None or moment < self.first:
            self.first = moment
        if self.last is None or moment > self.last:
            self.last = moment

    def rank(self) -> tuple:
        """Earliest start first, then earliest end; a file with no time last.

        Full timestamps, so two copies within one second still order.
        """
        return (
            (0, self.first) if self.first is not None else (1,),
            (0, self.last) if self.last is not None else (1,),
            self.path.as_posix(),
        )

    def codex_identity(self) -> tuple:
        """The recorded session id; else the file name, which an archived copy keeps."""
        if self.raw_id is not None:
            return ("id", self.raw_id)
        return ("file", self.path.name.removesuffix(".zst"))

    def session_key(self) -> str:
        if self.harness == "cursor" and self.raw_id is None:
            # Cursor names a transcript by its session id, alone or in a
            # folder of the same name.
            stem = self.path.name.removesuffix(".zst").removesuffix(".jsonl")
            return _session_key(stem, self.path)
        if self.harness == "codex":
            # The identity its events are counted under, so an archived copy
            # is the same session.
            kind, value = self.codex_identity()
            if kind == "id" and _UUID.fullmatch(value.lower()):
                return value.lower()
            return _name_key(f"{kind}:{value}")
        return _session_key(self.raw_id, self.path)


# ---------------------------------------------------------------------------
# A run.
# ---------------------------------------------------------------------------


def discover(inputs: list[Path]) -> tuple[list[Path], int]:
    """Transcript files under ``inputs``, and how many inputs do not exist."""
    found: list[Path] = []
    missing = 0
    for item in inputs:
        item = item.expanduser()
        if not item.exists():
            missing += 1
            continue
        for path in sr.discover([item]):
            if sr.harness_of(path) == "cursor" and "/agent-transcripts/" not in path.as_posix():
                continue
            found.append(path)
    return sorted(set(found)), missing


def first_timestamp(path: Path) -> str:
    """The first recorded timestamp in a file, for ordering; last when none."""
    try:
        stream, close = sr.open_stream(path)
    except (sr.ZstdUnavailable, OSError):
        return _NO_TIME
    complete = False
    try:
        for count, raw in enumerate(sr.iter_lines(stream)):
            if count >= 50:
                break
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                continue
            if isinstance(obj, dict):
                moment = _timestamp(obj.get("timestamp"))
                if moment:
                    return _iso(moment) or _NO_TIME
        complete = True
    except Exception:  # noqa: BLE001 - ordering only; the full read reports it
        return _NO_TIME
    finally:
        try:
            close(complete)
        except Exception:  # noqa: BLE001
            pass
    return _NO_TIME


def extract(inputs: list[Path]) -> dict:
    paths, missing = discover(inputs)
    paths.sort(key=lambda p: (first_timestamp(p), p.as_posix()))
    extractor = Extractor()
    for path in paths:
        state = extractor.read_file(path)
        if state is not None:
            extractor.finish_file(state)
    extractor.settle()
    return build_report(extractor, missing)


def _tokens_out(tokens: dict) -> dict:
    return {f: tokens[f] for f in TOKEN_FIELDS}


def _relabel(counts: Counter) -> dict:
    """Counts by repository, each key passed through the allow-list again."""
    out: Counter = Counter()
    for name, n in counts.items():
        out[_repo_label(name)] += n
    return dict(sorted(out.items()))


def _session_out(session: Session, resolver: RepoResolver) -> dict:
    # Every printed key passes the allow-list here, whatever stored it.
    by_model: dict = {}
    for model, tokens in session.tokens_by_model.items():
        _add_tokens(by_model.setdefault(_model_label(model), _empty_tokens()), tokens)
    return {
        "harness": session.harness,
        "session_id": session.session_id,
        "first_timestamp": _iso(session.first),
        "last_timestamp": _iso(session.last),
        "month": session.month,
        "month_from": "transcript" if session.first else ("file_mtime" if session.mtime else None),
        "files": session.files,
        "subagent_files": session.subagent_files,
        "repository": _repo_label(resolver.name_for(session.cwd)) if session.cwd else UNRESOLVED,
        "tokens": _tokens_out(session.tokens),
        "tokens_by_model": {m: _tokens_out(t) for m, t in sorted(by_model.items())},
        "file_edits_by_repository": _relabel(session.edits),
        "git_commits_by_repository": _relabel(session.commits),
        "tool_uses_by_category": {c: session.tools.get(c, 0) for c in CATEGORIES},
    }


def _empty_row() -> dict:
    return {
        "sessions": 0,
        "sessions_without_token_counts": 0,
        "tokens": _empty_tokens(),
        "file_edits": 0,
        "git_commits": 0,
        "tool_uses_by_category": {c: 0 for c in CATEGORIES},
    }


def _empty_repo_row() -> dict:
    return {"sessions": 0, "tokens": _empty_tokens(), "file_edits": 0, "git_commits": 0}


def _fold(row: dict, repos: dict, out: dict) -> None:
    row["sessions"] += 1
    if all(out["tokens"][f] is None for f in TOKEN_FIELDS):
        row["sessions_without_token_counts"] += 1
    _add_tokens(row["tokens"], out["tokens"])
    row["file_edits"] += sum(out["file_edits_by_repository"].values())
    row["git_commits"] += sum(out["git_commits_by_repository"].values())
    for category, n in out["tool_uses_by_category"].items():
        row["tool_uses_by_category"][category] += n
    home = repos.setdefault(out["repository"], _empty_repo_row())
    home["sessions"] += 1
    _add_tokens(home["tokens"], out["tokens"])
    for repo, n in out["file_edits_by_repository"].items():
        repos.setdefault(repo, _empty_repo_row())["file_edits"] += n
    for repo, n in out["git_commits_by_repository"].items():
        repos.setdefault(repo, _empty_repo_row())["git_commits"] += n


def build_report(extractor: Extractor, missing_inputs: int = 0) -> dict:
    sessions = sorted(
        (_session_out(s, extractor.repos) for s in extractor.sessions.values()),
        key=lambda s: (s["first_timestamp"] or "", s["harness"], s["session_id"]),
    )
    summary: dict[tuple, dict] = {}
    totals = _empty_row()
    total_repos: dict[str, dict] = {}
    for out in sessions:
        key = (out["month"] or "unknown", out["harness"])
        row = summary.get(key)
        if row is None:
            row = summary[key] = {"month": key[0], "harness": key[1], **_empty_row(), "by_repository": {}}
        _fold(row, row["by_repository"], out)
        _fold(totals, total_repos, out)
    for row in summary.values():
        row["by_repository"] = dict(sorted(row["by_repository"].items()))
    files = {}
    for harness, stats in sorted(extractor.files.items()):
        files[harness] = {
            "seen": stats.seen,
            "read": stats.read,
            "subagent_files": stats.subagent_files,
            "lines": stats.lines,
            "lines_unparseable": stats.lines_unparseable,
            "not_read_or_incomplete": dict(sorted(stats.problems.items())),
        }
    notices = []
    if any(s.problems.get("skipped_zstd_unavailable") for s in extractor.files.values()):
        notices.append(
            "zstd_unavailable: .zst transcripts were counted as skipped; "
            "install the zstd binary or the zstandard module to read them"
        )
    if extractor.codex_unverified:
        notices.append(
            f"codex_replay_unverified: {extractor.codex_unverified} Codex token events from "
            "before a fork's start were counted without a read parent session to check "
            "them against; they may repeat tokens the parent already counted"
        )
    return {
        "inputs_missing": missing_inputs,
        "files": files,
        "sessions": sessions,
        "summary": [summary[k] for k in sorted(summary)],
        "totals": {**totals, "by_repository": dict(sorted(total_repos.items()))},
        "notices": notices,
    }


def format_table(report: dict) -> str:
    """The summary as a plain-text table: month, harness and the numbers."""
    header = ("month", "harness", "sessions", "input", "output", "cache_read", "cache_write", "edits", "commits")
    rows = [header]

    def cell(value) -> str:
        return "-" if value is None else str(value)

    for row in report["summary"]:
        rows.append(
            (
                row["month"],
                row["harness"],
                str(row["sessions"]),
                *(cell(row["tokens"][f]) for f in TOKEN_FIELDS),
                str(row["file_edits"]),
                str(row["git_commits"]),
            )
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(header))]
    lines = ["  ".join(v.rjust(w) for v, w in zip(r, widths)) for r in rows]
    lines.append("")
    lines.append("repository  sessions  input  output  cache_read  cache_write  edits  commits")
    for repo, row in report["totals"]["by_repository"].items():
        lines.append(
            "  ".join(
                [_repo_label(repo), str(row["sessions"]), *(cell(row["tokens"][f]) for f in TOKEN_FIELDS), str(row["file_edits"]), str(row["git_commits"])]
            )
        )
    # What was not counted, so the totals above are never read as complete.
    lines.append("")
    lines.append(f"inputs_missing: {report['inputs_missing']}")
    for harness, stats in report["files"].items():
        problems = stats["not_read_or_incomplete"]
        kinds = ", ".join(f"{kind}={n}" for kind, n in problems.items()) or "none"
        lines.append(
            f"files {harness}: seen={stats['seen']} read={stats['read']} "
            f"not_read_or_incomplete={sum(problems.values())} ({kinds}) "
            f"lines_unparseable={stats['lines_unparseable']}"
        )
    for notice in report["notices"]:
        lines.append(f"notice: {notice}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "inputs",
        nargs="*",
        type=Path,
        help="transcript files or folders (default: the Claude, Codex and Cursor session folders)",
    )
    parser.add_argument("--table", action="store_true", help="print the summary as a text table")
    args = parser.parse_args(argv)
    inputs = args.inputs or [Path(root) for root in DEFAULT_ROOTS]
    try:
        report = extract(inputs)
    except sr.RedactorError as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - never echo a message that might hold text
        print(f"failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    if args.table:
        print(format_table(report))
    else:
        print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def cli(argv: list[str] | None = None) -> int:
    """The command-line entry point: ``main``, refused when a network module is loaded."""
    loaded = sr.network_modules_loaded()
    if loaded:
        print(f"refusing to run: network module loaded ({', '.join(loaded)})", file=sys.stderr)
        return 2
    return main(argv)


if __name__ == "__main__":
    sys.exit(cli())
