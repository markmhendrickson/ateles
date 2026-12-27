#!/usr/bin/env python3
"""PreToolUse hook — stop an agent from putting a credential file's CONTENT
into model context, across Claude's Bash/Read/Grep/Glob and Codex command,
code-mode, and direct file-read tools.

SCOPE: this is a tripwire for ACCIDENTAL credential reads, not a boundary
against an agent that is trying to read one; shell parsing cannot be made
complete, and the real boundary is the OS sandbox plus credential broker
tracked in ateles#1340.

The hazard (Neotoma task ent_cbf9bdbdf475eda8900d6b49): three agents read
~/.config/neotoma/.env whole rather than reading the one variable they
needed. On 2026-09-07 a subagent grepped the file broadly and printed every
matching line — including live secret values — into its transcript. On
2026-09-25 a `drafts update` investigation printed eight secrets into a
transcript the same way. On 2026-09-26 secrets were seen again while an
agent was looking for unrelated, non-secret context in the same file. A
prose brief telling agents not to do this has been written and broken three
times; this hook makes the read structurally refused rather than
instruction-dependent.

Ateles PR #1296 established that a PROJECT-level hook (this checkout's
`.claude/settings.json`) fires for SUBAGENT tool calls too, not only the
top-level session's — which is exactly the gap this task exists to close, so
this hook is wired at the project level like its siblings, not left to a
per-agent brief.

WHAT COUNTS AS A CREDENTIAL PATH — see CREDENTIAL_PATH_GLOBS below. That list
is the single data source: every check in this file (Bash, Read, Grep, Glob)
resolves against it, so a new credential location is added in one place.

WHAT IS REFUSED (would put file content into context):
  - Read tool on a credential path.
  - Grep tool on a credential path in "content" mode (the default), or any
    mode that prints matched TEXT rather than just file names or counts.
  - Glob tool is refused only when its own pattern targets a credential path
    for something a Glob call cannot need — Glob returns file names, never
    content, so it is allowed by default; see `check_glob`.
  - Bash: cat, head, tail, less, more, bat, sed -n (print mode), awk, cut
    (field extraction, e.g. `cut -d= -f2`), dd, and a plain `grep`/`rg` with
    no command-specific count/files-only/-o-names-only mode, run against a
    credential path. Also `env`,
    `printenv`, a bare `set` dump, or `declare -p`/`export -p`/`typeset -p`
    AFTER sourcing one (a source alone does not print anything; the dump
    does). Also base64/xxd/od/hexdump/strings against a credential path —
    encoding the bytes is still exfiltrating them into context. Also an
    interpreter's inline program (`python3 -c`, `perl -e`, `ruby -e`,
    `node -e`) whose source text NAMES a credential path — this hook cannot
    parse arbitrary interpreted code, so any inline program that mentions
    the path at all is treated as unsafe. Also a `while read`/`read`/`xargs`
    construct fed the file via `<` input redirection. Also `git diff
    --no-index` against a credential path (prints a unified diff of its
    content). Also, AFTER sourcing a credential file, an `echo`/`printf`/
    `cat <<<` that references ANY shell variable (`$VAR`/`${VAR}`) — a
    direct print of one sourced value, narrower than a bulk `env`/`set`
    dump but the same hazard; running a PROGRAM that consumes the sourced
    variables (`source f; python3 script.py`) is the sanctioned idiom and
    is NOT refused. Also an environment dump sent to a REMOTE shell —
    `fly`/`flyctl ssh console`, bare `ssh`, `kubectl exec`, `docker exec`
    whose carried command runs `env`, `printenv`, a bare `set`,
    `declare -p`/`export -p`/`typeset -p`, or reads `/proc/*/environ`
    directly — since the exposure there is the REMOTE process's own
    environment, independent of anything sourced locally. Also local or
    remote process/service inspection that can expose environment values or
    full command lines: bare `env`/`printenv`, `launchctl print`/`getenv`,
    `systemctl show`/`show-environment`, `pgrep -f`/full-command output,
    broad `ps`, and process tree tools. Since a PreToolUse hook cannot redact
    output, these entrances are refused; identity-only `pgrep -x`/`pgrep -l`
    and an explicit
    `ps -p PID -o pid=,comm=` field allowlist remain available. A boolean
    check (`[ -n "$VAR" ]`, `test -n`) or a `case` statement printing only a
    fixed label is NOT refused. Also shell tracing (`set -x`/`set -v`,
    `set -o xtrace`/`set -o verbose`, `setopt`, a shell started with
    `-x`/`-v`, `SHELLOPTS=`) in a command that sources a credential file,
    since xtrace prints every expanded assignment and verbose prints every
    sourced line; turning either off (`+x`, `+v`) is allowed. Also a
    symbolic link whose TARGET is a credential path (paths are matched as
    written and with links followed, in Bash arguments, Read and Grep; Glob
    returns names only and is never refused), creating such a link, an
    interpreter or shell whose standard input is redirected from a
    credential path, a shell run on a credential file, and a content-mode
    Grep or a recursive grep/rg/`find -exec <reader>` rooted at a credential
    directory or at any directory above one. Redirections, `source`
    operands and search roots are judged on shell-decoded words (compact
    `cmd<file`, quoted or escaped operands, `source -- file`, `~`, omitted
    roots, a literal `cd` earlier in the command), and `find -exec` is
    refused for the same readers a direct path is (dump commands, sed/awk,
    search tools, interpreters). Also launchd job definitions: a plist
    under `Library/LaunchAgents` is a credential path, `plutil`,
    `PlistBuddy` and `defaults` count as readers, and `launchctl list
    <label>`, `dumpstate` and `procinfo` are refused alongside `print` and
    `getenv`. The whole `~/.config/neotoma/` directory is a credential path,
    not only its dotenv files.

WHAT IS ALLOWED (mirrors the task spec — none of these print a value):
  - `grep -c '^NAME='  <file>`             — existence, a count, no value.
  - `grep -o '^[A-Z_]*=' <file>`           — names only; `-o` with a pattern
    that captures the KEY up to and including `=` but not the value.
  - `set -a; source <file>; set +a`        — used inside a command that
    never dumps the resulting environment afterward.
  - Reading a `*.example`/`*.sample`/`*.template` file — these are
    placeholders by convention, never real secrets.
  - `grep -l` / `grep -L` and `rg -l` / `rg --files-without-match` (file
    names only, no content), and `wc -l <file>` (a line count). Ripgrep's
    short `-L` means follow symlinks and is NOT a files-only mode.
  - `pgrep -x <name>`, `pgrep -l <name>`, and
    `ps -p <pid> -o pid=,comm=` — process presence/identity without argv or
    environment values.
  - A plain `grep` or `rg` whose literal PATTERN merely names a credential
    path or a tripwire command (searching source for the dotenv path, a token
    variable, `env -u NAME`, `printenv`): the pattern is data handed to the
    search program, not something it reads. Only the pattern is released;
    every file operand, redirection and recursive root is still judged.
    Masking is a POSITIVE precondition on the whole command
    (`_masking_is_safe_for`), so anything not built for is judged exactly as
    before. It applies only when: the command is plain commands joined by
    `;`, `&&`, `||`, newline and `|` (no grouping, subshell, compound keyword,
    function, alias, `&`, heredoc, process substitution, `coproc`, and no
    command word such as `export`, `eval`, `source` or `hash` that could
    redefine a tool); output is redirected only to /dev/null or duplicated
    onto fd 1 or 2; NO environment assignment precedes any command (a search
    tool reads options and config from the environment, e.g. `GREP_OPTIONS`
    or `RIPGREP_CONFIG_PATH`, which can turn the pattern word into a file it
    reads); the tool is the bare name `grep` or `rg` (or in a standard system
    directory) behind nothing but option-free wrappers (`env`, `command`,
    `nohup`, `sudo`, `xargs`); the search carries only the options in
    `_SEARCH_FLAGS` (grep `-nirRHhwFEIs`, rg `-niwFHIs` and their plain long
    spellings), every one of which takes no value, so the first positional
    word is the pattern, and any other option (`-e`, `-f`, `-A`, `-C`, `-m`,
    `-g`, `-o`, `--color`, ...) leaves the command judged as written; the
    pattern word is provably literal; and every later stage of its pipeline is
    a plain line filter that cannot name a file (`head`, `tail`, `wc`, `sort`,
    `uniq`, `nl`, or a one-pattern `grep`/`rg`, each with only the listed
    options, none behind a prefix such as `xargs`). `egrep`, `fgrep` and `git
    grep` are not masked. See `_mask_search_patterns` (Neotoma task
    ent_66d9c92e8343408876e3542b).

Compound commands are split the way gmail_send_gate.py splits them — on
`&&`, `;`, `|`, and newlines, with backslash-newline line continuations
folded first — so a risky read hidden after a safe first segment is still
caught. Wrappers
(`bash -c`, `sh -c`, `python3 -c`, `node -e`), command/backtick substitution,
subshells, and `xargs` indirection are covered the same way
gmail_send_gate.py's adversarial pass covered them for its own domain: by
refusing to special-case any leader that can itself execute a further
command (see `TEXT_BEARING_LEADERS`'s docstring in that file for why
interpreters must never be exempted).

KNOWN LIMITS — recorded here rather than patched, because closing them is
not possible by parsing shell text. The guard does not handle these CLASSES:
  - Targets that are computed or only resolvable at run time: a path assembled
    from variables or command output, or a relative name used after changing
    directory, so the credential path never appears in the command text.
  - Exotic shell encodings: quoting, expansion, and encoding forms that make
    the command text differ from what the shell eventually executes.
  - Reads performed by something the guard does not inspect: a program,
    script, or tool that opens the file on its own, and any tool or MCP server
    outside Bash, Read, Grep, and Glob.
  - A credential reaching context from a source that is not a listed path
    (an environment, a process listing, a log).
  - Remaining false positives, kept on purpose: a file whose NAME matches a
    dotenv glob (`my.env.py`, `.env.md`) is refused whatever its extension,
    because `.env.local` and `.env.production` are real credential files and
    no extension list can tell them apart safely. Searches the masking is not
    built for are judged as written, so a pattern that looks like a credential
    path is still read as a path: `egrep`, `fgrep`, `git grep`, `ag`, `ack`,
    `git log --grep`, awk or sed program text (which is code, not data), any
    search with an option outside the short list above (`-e`, `-f`, `-A`,
    `-C`, `-m`, `-o`, `-g`, `--color`, `--include`, ...), one prefixed by an
    environment assignment or an option-bearing wrapper, one behind `time` or
    other wrappers, one inside `$(...)`, backticks, `sh -c` or `find -exec`,
    loops, groups, heredocs, output to a real file, and a pipe into anything
    but a plain line filter. Two shapes are not caught by this guard at all,
    with or without a pattern naming a credential: a computed recursive root
    (`grep -r x "$PWD"`) and `git grep --no-index` run from a directory above
    a credential directory.
Treat a pass from this hook as "nothing obviously wrong", never as proof that
no credential was read. Hardening belongs to the sandbox and broker
(ateles#1340); additions here should be limited to accidents that actually
occurred.

Fail-open: any error, missing field, or unparseable input -> exit 0. This
hook must never itself become the reason a session breaks; the credential
exposure it prevents is worse than a rare missed catch, but a hook that
crashes the harness is worse than either.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import read_hook_input  # noqa: E402

# ---------------------------------------------------------------------------
# Single data source: every credential-path check in this file resolves
# against this list. Extend HERE, nowhere else. Patterns are glob-style
# (fnmatch), evaluated against the user-expanded, normalized path.
# ---------------------------------------------------------------------------
CREDENTIAL_PATH_GLOBS = [
    # The whole credential directory, not only its dotenv files: backups,
    # token caches and any other file kept beside them are the same hazard.
    "*/.config/neotoma",
    "*/.config/neotoma/*",
    "*/.config/neotoma/*.env",
    "*/.config/neotoma/.env",
    "*.env",
    "*.env.*",
    # direnv's file holds exported values like a dotenv file; the review
    # sandbox and the launch check already treat it as one.
    "*/.envrc",
    ".envrc",
    "*/.claude.json",
    "*/.config/sops/age/*",
    "*/repos/ateles-private/keys/*",
    "*/.neotoma/aauth*/*private*",
    "*.jwk",
    "*.jwks",
    "*private*.jwk*",
    "*/.netrc",
    # Launchd job definitions embed a service's environment, so a plist is a
    # credential-bearing file even though it is not named like one.
    "*/Library/LaunchAgents/*.plist",
    "*1password*export*",
    "*1password*.csv",
    "*op-export*",
]

# Directories that hold credential files, each with one sample file that must
# match CREDENTIAL_PATH_GLOBS (a test holds the two lists together). A
# directory is not a credential FILE, but a recursive content search that
# starts at one of these, or at any directory above one, reads the files
# inside it, so `check_grep` and the recursive-search check treat the
# directory, its ancestors and everything under it as credential territory.
CREDENTIAL_DIRECTORIES = {
    "~/.config/neotoma": ".env",
    "~/.config/sops/age": "keys.txt",
    "~/repos/ateles-private/keys": "any.key",
    "~/.neotoma": "aauth/private.jwk",
    "~/Library/LaunchAgents": "any.plist",
}

# Templates/placeholders are never real secrets, regardless of which
# credential glob they'd otherwise match — a `.env.example` living right
# next to `.env` must stay readable, or agents lose the one safe way to see
# what a file's shape is without touching the real values.
def _load_placeholder_template_suffixes() -> tuple[str, ...]:
    """The placeholder-template suffixes from their single source,
    ``lib/credential_templates.py`` (shared with the review launch check and
    the review sandbox). Loaded by file path so no package import can shadow
    it. If it cannot be loaded, NO name is treated as a template: the
    restrictive branch, never a local copy of the list."""
    try:
        import importlib.util

        source = Path(__file__).resolve().parents[2] / "lib" / "credential_templates.py"
        spec = importlib.util.spec_from_file_location("_ateles_credential_templates", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        suffixes = tuple(module.PLACEHOLDER_TEMPLATE_SUFFIXES)
        if all(isinstance(s, str) and s.startswith(".") for s in suffixes):
            return suffixes
    except Exception:  # noqa: BLE001 — fail closed, never crash the hook
        pass
    return ()


SAFE_TEMPLATE_SUFFIXES = _load_placeholder_template_suffixes()

# Directories reads through: 1Password's own "export" nomenclature can also
# appear in perfectly ordinary paths (e.g. a doc titled "1password-export-
# notes.md"); the globs above are deliberately narrow (require .csv or the
# word "export" adjacent to "1password") to avoid over-blocking prose.


def log(msg: str) -> None:
    try:
        print(f"[credential_read_guard] {msg}", file=sys.stderr)
    except Exception:  # noqa: BLE001 — logging must never block
        pass


_MAX_NAMED_LENGTH = 256
# Descriptions the checks return instead of a path; always safe to show.
_FIXED_DESCRIPTIONS = frozenset(
    {
        "a credential path named in the command",
        "ambient environment dump",
        "environment dump after sourcing a credential file",
        "environment dump sent to a remote shell",
        "full process command-line inspection",
        "process command-line or environment inspection",
        "process tree inspection",
        "service environment dump",
        "shell tracing in a command that sources a credential file",
    }
)


def _describe_hit(hit: str) -> str:
    """What a refusal or log line may name: a path or a fixed description,
    never anything that could be file content or a matched value. A hit
    that is not a single path-shaped word (whitespace, control characters,
    quotes, an expansion, or unusually long) is replaced by a fixed phrase."""
    if (
        not isinstance(hit, str)
        or not hit
        or len(hit) > _MAX_NAMED_LENGTH
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in hit)
        or any(ch in hit for ch in "'\"`$=")
    ):
        if hit in _FIXED_DESCRIPTIONS:
            return hit
        return "a credential path named in the command"
    return hit


_SHELL_NAMES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})


def _arguments_as_command(arguments: list) -> str | None:
    """A Codex shell tool may send its command as an argument list: judge the script after a shell's
    `-c`/`-lc` flag directly, and any other list as the shell would see it joined."""
    import shlex

    parts = [str(a) for a in arguments]
    if not parts:
        return None
    if len(parts) >= 3 and os.path.basename(parts[0]) in _SHELL_NAMES:
        for index in range(1, len(parts) - 1):
            flag = parts[index]
            if flag.startswith("-") and not flag.startswith("--") and flag.endswith("c"):
                # The shell runs the element right after the flag; what follows becomes $0, $1, ...
                script, rest = parts[index + 1], parts[index + 2:]
                judged = script
                if rest:
                    substituted = script
                    for position, value in enumerate(rest):
                        quoted = shlex.quote(value)
                        substituted = substituted.replace("${%d}" % position, quoted).replace("$%d" % position, quoted)
                    joined = shlex.join(rest)
                    substituted = substituted.replace("$@", joined).replace("$*", joined)
                    # judge the script as written, with the positional arguments substituted, and the full list
                    judged = "\n".join([script, substituted, shlex.join(parts)])
                return judged
    return shlex.join(parts)


def _shell_command_text(tool: str, tool_input: dict) -> str | None:
    """The command text a matched shell tool would run, from whichever shape Codex used: a string
    (`cmd`, `command`, code-mode `code`/`source`), an argument list, or nested under `action`. A payload
    with none of those fields is judged on every string it carries rather than allowed by default."""
    if tool == "exec":
        fields = (tool_input.get("code"), tool_input.get("source"))
    else:
        fields = (tool_input.get("cmd"), tool_input.get("command"))
    nested = tool_input.get("action")
    if isinstance(nested, dict):
        fields = fields + (nested.get("cmd"), nested.get("command"))
    for value in fields:
        if isinstance(value, str) and value:
            return value
        if isinstance(value, list):
            text = _arguments_as_command([a for a in value if isinstance(a, (str, int, float))])
            if text:
                return text
    strings: list[str] = []

    def collect(obj) -> None:
        if isinstance(obj, str):
            strings.append(obj)
        elif isinstance(obj, dict):
            for item in obj.values():
                collect(item)
        elif isinstance(obj, list):
            for item in obj:
                collect(item)

    collect(tool_input)
    return "\n".join(strings) or None


def deny(reason: str) -> int:
    # Codex shows a hook's stderr as the reason (as the sibling Codex guards do); Claude reads the JSON.
    print(reason, file=sys.stderr)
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


_PROVENANCE_NOTE = (
    "Three agents have read a credential file whole and printed live secret "
    "values into a transcript (2026-09-07, 2026-09-25, 2026-09-26) — this is "
    "mechanical enforcement of the brief that did not hold on its own "
    "(Neotoma task ent_cbf9bdbdf475eda8900d6b49)."
)


def _safe_alternative(path_desc: str, tool: str = "Bash") -> str:
    """The remedy must match the TOOL that was actually denied — a Read or
    Grep denial suggesting a Bash command tells the agent to reach for a
    tool it wasn't using, which is the UX finding from ateles#1302 round 2
    (ux/non-blocking): 'Read/Grep denials shouldn't suggest a Bash
    command.' Each tool gets its own remedy in its own vocabulary; only the
    Bash remedy talks about shell commands at all."""
    header = (
        f"Refused: this would put the CONTENT of a credential file ({path_desc}) into "
        f"model context.\n\n"
    )
    if tool == "Read":
        body = (
            "Read has no safe mode for a credential file — it always returns the "
            "whole file, values included, and there is no Read-tool option that "
            "limits this to a name, a count, or an in-place use.\n\n"
            "If you need to USE a variable's value, or check that one EXISTS or "
            "which names a file defines, do that through the Bash tool instead — "
            "never through Read on this path.\n\n"
        )
    elif tool == "Grep":
        body = (
            "Safe alternatives (use the Grep tool's own safe output modes):\n"
            '  - To check whether a pattern EXISTS: output_mode: "count"\n'
            "  - To list which FILES match, not their content: output_mode: "
            '"files_with_matches" (the default)\n'
            'Grep\'s "content" mode prints matched lines verbatim, which is the '
            "one thing refused here.\n\n"
        )
    else:  # Bash (and anything else — the general shell remedy is the safest default)
        body = (
            "Safe alternatives:\n"
            "  - To USE a variable's value in a command, source it without echoing:\n"
            "      set -a; source <file>; set +a\n"
            "    then reference it as $VAR_NAME — never print $VAR_NAME itself.\n"
            "  - To check whether a variable EXISTS, count it rather than reading it:\n"
            "      grep -c '^VAR_NAME=' <file>\n"
            "  - To list which variable NAMES a file defines (no values):\n"
            "      grep -o '^[A-Z_]*=' <file>\n"
            "  - To search SOURCE CODE for the text of a credential path or variable,\n"
            "    keep the text in a plain quoted pattern and point the search at source\n"
            "    files: grep -n 'text' <file>  or  rg -n 'text' <dir>. Only plain grep and\n"
            "    rg with -n -i -r -R -H -h -w -F -E -I -s are recognised; any other option\n"
            "    (-e -f -A -C -m -o -g ...), egrep/fgrep/git grep, a VAR=value prefix,\n"
            "    output redirected anywhere but /dev/null, a pipe into anything but\n"
            "    head/tail/wc/sort/uniq/nl/grep, loops and groups, heredocs and a wrapper\n"
            "    with options are judged as written. Drop them, or search in two steps.\n"
            "    (-o is fine on a credential FILE for names only, as above.)\n\n"
        )
    return header + body + _PROVENANCE_NOTE


def _normalize_path(raw: str) -> str:
    try:
        expanded = os.path.expandvars(os.path.expanduser(raw))
    except Exception:  # noqa: BLE001
        expanded = raw
    return expanded.replace("\\", "/")


def _resolve_links(norm: str) -> str:
    """The path with every symbolic link followed. A link with an innocuous
    name that points at a credential path reads exactly like the credential,
    so the link's TARGET is what gets matched. A path that does not exist
    (or cannot be resolved) is returned unchanged."""
    try:
        return os.path.realpath(norm).replace("\\", "/")
    except Exception:  # noqa: BLE001
        return norm


# Directories a RELATIVE operand may be relative to while one tool call is
# being judged: the payload's working directory, the hook process's own, and
# every literal `cd`/`pushd` target in the command (see
# `_possible_directories`). Set by `check_bash` / `check_read` / `check_grep`
# for the duration of one judgement and empty otherwise, so a relative
# operand is matched against what the shell would actually open, not only
# against the directory this hook process happens to run in.
_BASE_DIRECTORIES: tuple[str, ...] = ()


class _judging_from:
    """Context manager: judge relative operands against *bases*."""

    def __init__(self, bases):
        self._bases = tuple(dict.fromkeys(b for b in bases if b))
        self._saved: tuple[str, ...] = ()

    def __enter__(self):
        global _BASE_DIRECTORIES
        self._saved = _BASE_DIRECTORIES
        _BASE_DIRECTORIES = self._bases
        return self

    def __exit__(self, *exc):
        global _BASE_DIRECTORIES
        _BASE_DIRECTORIES = self._saved
        return False


def _path_forms(raw: str) -> list[str]:
    """Every form of *raw* that names what a reader would open: as written,
    lexically normalized (`..` collapsed), with links followed, and, for a
    relative operand, the same three forms against each directory in
    `_BASE_DIRECTORIES`."""
    norm = _normalize_path(raw)
    forms = [norm]
    if norm.startswith("/"):
        forms.append(os.path.normpath(norm).replace("\\", "/"))
    forms.append(_resolve_links(norm))
    if not norm.startswith("/"):
        for base in _BASE_DIRECTORIES:
            joined = os.path.normpath(
                os.path.join(_normalize_path(base), norm)
            ).replace("\\", "/")
            forms.append(joined)
            forms.append(_resolve_links(joined))
    return list(dict.fromkeys(forms))


def _fnmatch_any(path: str, globs) -> bool:
    from fnmatch import fnmatch

    norm = path.replace("\\", "/")
    # Match both the normalized absolute-ish form and the bare basename, so
    # a glob written as "*.env" catches "/some/dir/x.env" and a relative
    # "x.env" alike, without needing every glob to be written twice.
    base = norm.rsplit("/", 1)[-1]
    for g in globs:
        if fnmatch(norm, g) or fnmatch(base, g):
            return True
    return False


def is_credential_path(raw: str) -> bool:
    """True if `raw` names a credential file per CREDENTIAL_PATH_GLOBS,
    and it is not a safe template/placeholder variant."""
    if not raw or not isinstance(raw, str):
        return False
    # Judged in every form (as written, normalized, links followed, and
    # against each working directory a relative operand may be read from),
    # and refused if any form is a credential: a template-looking link name
    # must not launder a credential target, an innocuous link name must not
    # hide one, and a relative operand must not hide its directory.
    for form in _path_forms(raw):
        if form.lower().endswith(SAFE_TEMPLATE_SUFFIXES):
            continue
        # A path ending in one of the safe suffixes with an extra dotted
        # segment after it (e.g. ".env.example") is also safe — checked above
        # via endswith directly against the templated suffixes list, which
        # already covers ".env.example" since ".example" is the final suffix.
        if _fnmatch_any(form, CREDENTIAL_PATH_GLOBS):
            return True
    return False


def is_credential_territory(raw: str) -> bool:
    """True when *raw* is a credential directory, lies inside one, or is a
    directory ABOVE one (including the home directory and the filesystem
    root), judged as written and with links followed. A recursive content
    search rooted there reads credential files it never names."""
    if not raw or not isinstance(raw, str):
        return False
    if is_credential_path(raw):
        return True
    for form in _path_forms(raw):
        form = form.rstrip("/") or "/"
        for directory in CREDENTIAL_DIRECTORIES:
            for known in {
                _normalize_path(directory).rstrip("/"),
                _resolve_links(_normalize_path(directory)).rstrip("/"),
            }:
                if (
                    form == known
                    or form.startswith(known + "/")
                    or known.startswith(form.rstrip("/") + "/")
                    or form == "/"
                ):
                    return True
    return False


# ---------------------------------------------------------------------------
# Bash: command-text analysis, mirroring gmail_send_gate.py / git_stash_guard.py
# ---------------------------------------------------------------------------

SEGMENT_SPLIT = re.compile(r"&&|\|\||[;\n|&]")

# Commands whose FIRST token means "this segment is executing nothing, it is
# only carrying the pattern as TEXT" — a commit message, a grep for the
# hazard string itself, documentation. Copied verbatim from
# gmail_send_gate.py / git_stash_guard.py: this list must contain ONLY
# commands that cannot themselves execute a further command. An interpreter
# (`python -c`, `node -e`, `bash -c`, `sh -c`) or a heredoc-consuming reader
# (`cat`) must NEVER be added here — those were LIVE bypasses in an earlier
# revision of gmail_send_gate.py, because a gated command riding along as
# the "exempt" leader's own argument sailed straight through.
TEXT_BEARING_LEADERS = re.compile(
    r"^(?:git\s+(?:commit|tag|notes)|echo|printf|"
    r"gh\s+(?:pr|issue|release))\b"
)

# A text-bearing leader is exempt only when its ARGUMENT is a literal
# string. `echo $(cat f.env)` and `` echo `cat f.env` `` do not carry the
# hazard as text — the substitution EXECUTES `cat` and echo then prints
# its output. A segment containing either substitution form must never be
# treated as text-bearing regardless of its leader; this was a live bypass
# found while testing this hook (an earlier revision let both through
# because "echo" alone was enough to exempt the whole segment).
#
# A bare shell VARIABLE reference (`$VAR`, `${VAR}`) is the same class of
# problem even with no substitution syntax at all: `echo $VAR` after
# sourcing a credential file prints whatever that variable holds, and
# "echo" being a text-bearing leader must not exempt it — a live bypass
# found in security review (ateles#1302 round 2): `source <cred>; echo
# $VAR` matched no check because `echo $VAR` was treated as inert prose.
_HAS_SUBSTITUTION_RE = re.compile(r"\$\(|`|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?")


def _is_text_bearing(segment: str) -> bool:
    if _HAS_SUBSTITUTION_RE.search(segment):
        return False
    return bool(TEXT_BEARING_LEADERS.match(segment))


def _join_line_continuations(command: str) -> str:
    return re.sub(r"\\[ \t]*\n", " ", command)


def _split_segments(command: str):
    return [
        s
        for s in (
            seg.strip()
            for seg in SEGMENT_SPLIT.split(_join_line_continuations(command))
        )
        if s
    ]


# Readers that print file CONTENT verbatim, unconditionally, when pointed at
# a credential path. `cut` (field extraction, e.g. `cut -d= -f2`) is here
# too: it prints exactly the VALUE half of a `NAME=value` line, which is the
# one thing this hook exists to stop — this was a live bypass found in
# security review (arch/security lens, ateles#1302 round 1). `dd` copies
# raw bytes to stdout by default (`dd if=<path>` with no `of=`) — the same
# class of hazard, added cheaply alongside the other three findings from
# that review even though it was flagged non-blocking. `column` reformats
# and prints a file's content unconditionally with no safe flag-free
# invocation — a plain unrecognized-reader-binary gap found in security
# review (ateles#1302 round 5/Falco, non-blocking).
_CONTENT_DUMP_CMDS = re.compile(
    r"\b(cat|head|tail|less|more|bat|nl|tac|od|hexdump|xxd|strings|"
    r"base64|cut|dd|column|plutil|PlistBuddy|defaults)\b"
)

# `while read ...; done < <path>` (and similarly `read line < <path>`) feeds
# the file to a loop that typically echoes it — a shell-native alternative
# to `cat`. Detected as a bare `<` input redirection from a credential path
# combined with a `read`/`cat`/`while` construct anywhere in the same
# segment, which is loose by design (this hook does defense-in-depth, not a
# hermetic seal — see `_extract_paths`'s docstring) but costs nothing extra
# to check since the path was already being extracted.
_STDIN_LOOP_RE = re.compile(r"\b(while\s+read|read\s+-r?\s*\w+|xargs)\b")

# `sed -n '...p'` / bare `sed` without -n prints the whole stream; `sed -n`
# WITHOUT a print command prints nothing, but that construction is rare
# enough (and hard to tell apart from a real print reliably) that any `sed`
# touching a credential path is treated as a dump. Same reasoning for `awk`
# with no program that could plausibly avoid printing fields — awk's default
# action on a matched pattern is to print the whole record.
_SED_AWK_RE = re.compile(r"\b(sed|awk)\b")

# A plain `grep`/`rg`/`egrep`/`fgrep` that is NOT restricted to a safe mode.
# Safe modes: command-specific count/file-name flags, or -o/--only-matching
# whose pattern is a NAMES-ONLY capture (this hook cannot verify the pattern
# semantically, so -o is allowed only per the documented safe form; see
# `_grep_is_safe_mode`). In particular, grep `-L` prints file names, while rg
# `-L` follows symlinks and leaves ordinary matching-line output enabled.
_GREP_RE = re.compile(r"\b(?:egrep|fgrep|grep|rg|ag|ack)\b")

# `env` / `printenv` with no args dumps the whole environment; `set` with no
# args (POSIX builtin, bare) dumps every shell variable including anything
# just sourced. Both are refused when they follow a `source`/`.` of a
# credential path anywhere earlier in the SAME command. `set -a; ...; set +a`
# is the sanctioned safe form — those are flag-toggle invocations, not dumps,
# so they are excluded here explicitly (`set -a` / `set +a` / `set -e` etc.
# never appear bare).
# Word-boundary anchored (not whitespace-only) so this matches `env`/
# `printenv` immediately adjacent to a quote character too — e.g. the
# `-C "env"` argument to `fly ssh console` has no SPACE around the word,
# only quotes, which a whitespace-anchored pattern missed entirely (a live
# bypass found in security review, ateles#1302 round 3). The `(?<![.\w])`
# lookbehind excludes a match preceded by `.` or another word character —
# without it, `\benv\b` also matches the literal "env" substring inside a
# CREDENTIAL PATH itself (`~/.config/neotoma/.env` ends in exactly "env"
# preceded by a dot, which IS a non-word/word boundary by regex's own
# definition), so `set -a; source <path ending in .env>; set +a && python3
# script.py` — the sanctioned idiom — falsely matched as if it dumped an
# environment. Found immediately after broadening this pattern from a
# whitespace-only anchor to `\b`.
_ENV_DUMP_RE = re.compile(r"(?<![.\w])(env|printenv)\b")
_BARE_SET_DUMP_RE = re.compile(r"(?:^|;|&&|\n)\s*set\s*(?:$|;|&&|\n)")

# `declare -p` / `export -p` / `typeset -p` (bash/ksh builtins) print every
# variable's current value, same hazard as a bare `env`/`set` dump after
# sourcing a credential file — a live bypass found in security review
# (ateles#1302 round 1). `-p` may appear with other flags attached
# (`declare -px`) or as a separate token; matched loosely on the builtin
# name plus a `-p` flag anywhere on the same invocation.
_DECLARE_DUMP_RE = re.compile(
    r"\b(declare|export|typeset)\b[^;&|\n]*(?:^|\s)-\w*p\w*\b"
)

# `echo $VAR`, `printf '%s' $VAR`, and `cat <<< $VAR` (a here-string) each
# print ONE sourced variable's value directly — the exact hazard `env`/
# `set`/`declare -p` cover for a bulk dump, but narrower and easy to miss
# because nothing here is a "dump everything" command. Live bypass found in
# security review (arch/security lens, ateles#1302 round 2):
# `source <cred>; echo $VAR` (and the `set -a; source …; set +a; echo $X`
# form) printed a sourced secret with no refusal at all. Matched on ANY
# `$NAME` / `${NAME}` reference after echo/printf/cat<<<, not a specific
# variable name — this hook does not know in advance which variable in the
# sourced file the agent will try to print, and after a credential source
# every shell variable is suspect until the command proves otherwise (by
# instead running a PROGRAM that consumes them, the sanctioned idiom this
# check must not flag; see `_is_credential_consuming_program_only`).
_VAR_PRINT_RE = re.compile(
    r"\b(echo|printf)\b[^;&|\n]*\$\{?[A-Za-z_][A-Za-z0-9_]*\}?"
    r"|\bcat\b\s*<<<\s*\$\{?[A-Za-z_][A-Za-z0-9_]*\}?"
)

# `git diff --no-index <path-a> <path-b>` prints a unified diff of file
# CONTENT to stdout, same as `cat` when one side is `/dev/null` — a cheap,
# non-blocking addition from the same round-2 review.
_GIT_DIFF_NO_INDEX_RE = re.compile(r"\bgit\b[^;&|\n]*\bdiff\b[^;&|\n]*--no-index\b")

# A REMOTE-execution wrapper — the command it carries runs on a different
# machine/container, which is exactly why this needs its OWN check rather
# than reusing `_command_sources_credential`: the local shell never sources
# anything here, but a hosted instance's own environment (holding its own
# bearer token) gets dumped by the REMOTE process. Live incident: an agent
# ran `fly ssh console -C "env"` against a hosted instance and printed its
# bearer token — no local `source` was ever involved, so every check above
# that gates on `sourced_a_credential` was structurally blind to it.
_REMOTE_EXEC_RE = re.compile(
    r"\b(?:flyctl?|fly)\s+ssh\s+console\b"
    r"|\bssh\b(?!\s*-)"  # bare `ssh host ...`; `ssh-keygen`/`ssh-add` etc. never match (no space before a hyphenated subcommand form, and this alternative requires the word "ssh" as its own token followed by non-hyphen)
    r"|\bkubectl\s+exec\b"
    r"|\bdocker\s+exec\b"
)

# The dump forms this hook already recognizes for a LOCAL sourced-credential
# case, reused here against the command a remote-exec wrapper carries:
# bare env/printenv, a bare `set` dump, `export -p`/`declare -p`/`typeset -p`,
# and reading `/proc/*/environ` directly (the exact bytes of the process's
# environment, same hazard as `env` with no shell involved at all).
_PROC_ENVIRON_RE = re.compile(r"/proc/[^\s'\"]*?/environ\b")

# Ambient process/service inspection needs no credential-file path at all:
# credentials may already be present in this process environment, a service
# manager's stored environment, or a child's argv. A PreToolUse hook cannot
# redact the command's stdout, so it refuses output-bearing entrances and
# preserves only narrow fixed-field presence/identity checks.
# Match a command token at shell syntax boundaries, including compact forms
# such as `$(env)`, `(env)`, `{env;}`, and quoted/wrapped command strings.
# Excluding path/name characters on both sides keeps `my-env`, `.env`, and
# `envsubst` from being mistaken for the `env` executable.
_COMMAND_START = r"(?<![A-Za-z0-9_./-])"
_COMMAND_END = r"(?![A-Za-z0-9_./-])"
_BIN_PATH = r"(?:/(?:usr/)?bin/)?"
_PRINTENV_RE = re.compile(rf"{_COMMAND_START}{_BIN_PATH}printenv{_COMMAND_END}")
_ENV_RE = re.compile(rf"{_COMMAND_START}{_BIN_PATH}env{_COMMAND_END}")
# `launchctl list <label>` prints that job's whole dictionary, environment
# included; bare `launchctl list` prints only pid/status/label and stays
# allowed. `dumpstate` and `procinfo` print manager and process state.
_SERVICE_ENV_RE = re.compile(
    rf"{_COMMAND_START}{_BIN_PATH}launchctl\s+"
    rf"(?:(?:print|getenv|dumpstate|procinfo){_COMMAND_END}|list\s+[^\s|;&)])"
    rf"|{_COMMAND_START}{_BIN_PATH}systemctl\s+"
    rf"(?:show|show-environment){_COMMAND_END}"
)
_PGREP_RE = re.compile(rf"{_COMMAND_START}{_BIN_PATH}pgrep{_COMMAND_END}")
_PROCESS_TREE_RE = re.compile(
    rf"{_COMMAND_START}{_BIN_PATH}(?:pstree|ptree|proctree){_COMMAND_END}"
)
_PS_RE = re.compile(rf"{_COMMAND_START}{_BIN_PATH}ps{_COMMAND_END}")
_SAFE_PS_FIELDS = frozenset(
    {"pid", "ppid", "comm", "state", "stat", "etime", "etimes", "uid", "user"}
)


def _ps_is_identity_only(segment: str) -> bool:
    """Recognize only `ps` calls pinned to pid(s) and safe fixed fields.

    Everything else is refused because default/broad `ps` formats include a
    command/args column, and `e`/`ww` variants may include the environment.
    The parser deliberately accepts no free-standing flags beyond `-p` and
    `-o`; an unrecognized shape fails closed for this high-risk entrance.
    """
    match = _PS_RE.search(segment)
    if not match:
        return True
    tail = segment[match.end() :].strip().strip("'\"")
    try:
        words = shlex.split(tail)
    except ValueError:
        return False
    saw_pid = False
    fields: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word in ("-p", "--pid"):
            index += 1
            if index >= len(words) or words[index].startswith("-"):
                return False
            saw_pid = True
        elif word in ("-o", "--format"):
            index += 1
            if index >= len(words) or words[index].startswith("-"):
                return False
            fields.extend(words[index].split(","))
        else:
            return False
        index += 1
    normalized_fields = {
        field.split("=", 1)[0].strip().lower() for field in fields if field.strip()
    }
    return bool(
        saw_pid and normalized_fields and normalized_fields.issubset(_SAFE_PS_FIELDS)
    )


def _pgrep_reads_full_command(segment: str) -> bool:
    """True only when pgrep's option prefix asks for full argv matching/output."""
    match = _PGREP_RE.search(segment)
    if not match:
        return False
    tail = segment[match.end() :].strip().strip("'\"")
    try:
        words = shlex.split(tail)
    except ValueError:
        return True
    for word in words:
        if word == "--":
            break
        if word in ("--full", "--list-full"):
            return True
        if (
            word.startswith("-")
            and not word.startswith("--")
            and ({"f", "a"} & set(word[1:]))
        ):
            return True
    return False


def _env_dumps_ambient(segment: str) -> bool:
    """True when `env` has no program operand and therefore prints values."""
    match = _ENV_RE.search(segment)
    if not match:
        return False
    tail = segment[match.end() :].lstrip()
    if not tail:
        return True
    # A closing shell delimiter ends the nested invocation; anything after
    # it belongs to the outer command, not to `env` as a program operand.
    # This is the distinction missed by parsing `echo "$(env)" trailing` as
    # though `trailing` were the program run by env.
    if tail[0] in ")]}'\"`":
        return True
    tail = tail.strip().strip("'\"")
    try:
        words = shlex.split(tail)
    except ValueError:
        return True
    index = 0
    no_argument_options = {"-i", "--ignore-environment", "-0", "--null"}
    argument_options = {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}
    while index < len(words):
        word = words[index]
        if word == "--":
            return index + 1 >= len(words)
        if word in no_argument_options:
            index += 1
            continue
        if word in argument_options:
            index += 2
            if index > len(words):
                return True
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word):
            index += 1
            continue
        if word.startswith("-"):
            return True
        return False
    return True


def _ambient_process_or_service_hit(segment: str) -> str | None:
    """Return the ambient-output entrance that could expose credentials."""
    if _PRINTENV_RE.search(segment) or _env_dumps_ambient(segment):
        return "ambient environment dump"
    if _SERVICE_ENV_RE.search(segment):
        return "service environment dump"
    if _pgrep_reads_full_command(segment):
        return "full process command-line inspection"
    if _PROCESS_TREE_RE.search(segment):
        return "process tree inspection"
    if _PS_RE.search(segment) and not _ps_is_identity_only(segment):
        return "process command-line or environment inspection"
    return None


# Shell tracing re-creates an environment dump from inside a sourcing
# command: with xtrace on, the shell prints every expanded assignment and
# every command line with its variables substituted, so a sourced secret
# reaches the transcript without any dump command. Refused only in a command
# that sources a credential file; turning tracing OFF (`set +x`) and
# unrelated `set` flags (`-e`, `-u`, `-o pipefail`) stay allowed.
_INTERACTIVE_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})


# Both options print what the shell is about to run or read: xtrace prints
# every expanded command, verbose prints each input line (including the
# lines of a sourced file) as it is read. Either one puts a sourced
# assignment's value on stderr.
_TRACE_OPTION_NAMES = frozenset({"xtrace", "verbose"})


def _flag_cluster_has_x(word: str) -> bool:
    """True when a short-flag cluster enables xtrace (x) or verbose (v)."""
    return (
        word.startswith("-")
        and not word.startswith("--")
        and any(letter in word[1:].lower() for letter in "xv")
    )


def _xtrace_after_flags(words: list[str], start: int) -> bool:
    """Scan the option words after `set` or a shell name for xtrace."""
    index = start
    while index < len(words):
        word = words[index]
        if word == "--" or not word.startswith(("-", "+")):
            return False
        if word.startswith("-"):
            if _flag_cluster_has_x(word):
                return True
            if word.startswith("-o") and word[2:].lower() in _TRACE_OPTION_NAMES:
                return True
            if word.endswith("o") and not word.startswith("--"):
                # `-o` (alone or as the last letter of a cluster) takes the
                # next word as an option NAME.
                index += 1
                if index < len(words) and words[index].lower() in _TRACE_OPTION_NAMES:
                    return True
        index += 1
    return False


def _enables_xtrace(segment: str) -> bool:
    """True when the segment turns shell tracing on: xtrace or verbose, via
    `set -x`/`set -v`, `set -o xtrace`/`set -o verbose`, `setopt`, a shell
    started with `-x`/`-v`, or `SHELLOPTS=`. Turning either OFF (`+x`, `+v`,
    `set +o verbose`) is not tracing and stays allowed."""
    try:
        words = shlex.split(segment)
    except ValueError:
        words = segment.split()
    words = [_strip_wrapper_punctuation(w) for w in words]
    for index, word in enumerate(words):
        if word.startswith(("SHELLOPTS=", "export SHELLOPTS=")) and any(
            option in word.lower() for option in _TRACE_OPTION_NAMES
        ):
            return True
        name = word.rsplit("/", 1)[-1]
        if name == "set" and _xtrace_after_flags(words, index + 1):
            return True
        if name == "setopt" and any(
            w.lower().replace("_", "") in _TRACE_OPTION_NAMES
            or _flag_cluster_has_x(w)
            for w in words[index + 1 :]
        ):
            return True
        if name in _INTERACTIVE_SHELLS and _xtrace_after_flags(words, index + 1):
            return True
    return False


def _remote_shell_env_dump_hit(command: str) -> str | None:
    """Refuse a remote-execution wrapper whose carried command dumps an
    environment. Boolean checks (`[ -n "$VAR" ]`, `test -n "$VAR"`, a `case`
    statement that prints only a fixed label) are deliberately NOT matched
    by any of the dump patterns below — none of `env`/`printenv`/bare
    `set`/`declare -p`/`export -p`/`typeset -p`/`/proc/*/environ` appear in
    a boolean test, so no explicit allowance is needed for them; they are
    absent by construction rather than special-cased."""
    if not _REMOTE_EXEC_RE.search(command):
        return None
    if (
        _ENV_DUMP_RE.search(command)
        or _BARE_SET_DUMP_RE.search(command)
        or _DECLARE_DUMP_RE.search(command)
        or _PROC_ENVIRON_RE.search(command)
    ):
        return "environment dump sent to a remote shell"
    return None


# A quote or bracket may sit directly before the keyword when the whole
# sourcing statement is the argument of a wrapper (`bash -x -c 'source f'`).
_SOURCE_RE = re.compile(r"(?:^|[\s'\"(`])(?:source|\.)\s+(\S+)")


def _grep_is_safe_mode(segment: str) -> bool:
    """True when a grep/rg invocation cannot print matched line CONTENT."""
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return False

    command_index = None
    executable = None
    for index, token in enumerate(tokens):
        candidate = token.strip("(){}$`").rsplit("/", 1)[-1]
        if candidate in {"grep", "egrep", "fgrep", "rg"}:
            command_index = index
            executable = candidate
            break
    if command_index is None:
        return False

    # grep and ripgrep share spellings but not meanings. Most importantly,
    # grep -L is files-without-match while rg -L is follow-symlinks. Bind the
    # executable before interpreting any option so one program cannot inherit
    # the other's safe-output exemption.
    is_ripgrep = executable == "rg"
    safe_short_modes = {
        "c": "count",
        "l": "files",
    }
    if not is_ripgrep:
        safe_short_modes["L"] = "files"

    # Required operands terminate a short-option cluster: in `-ePATTERN`,
    # every character after e is the pattern, never another flag. Keeping the
    # tables command-specific also makes unknown forms fail closed instead of
    # guessing from a coincidental c/l/o character.
    short_options_with_value = set("ABCefgjMmrtT") if is_ripgrep else set("ABCDdefm")
    neutral_short_options = (
        set("0HIJLNSUVabhinRsvwxyz") if is_ripgrep else set("EFGIPRUZabhinqrsvwxyz")
    )
    long_options_with_value = {
        "--after-context",
        "--before-context",
        "--context",
        "--max-count",
        "--binary-files",
        "--label",
        "--regexp",
        "--file",
    }
    if is_ripgrep:
        long_options_with_value.update(
            {
                "--encoding",
                "--engine",
                "--glob",
                "--iglob",
                "--max-columns",
                "--replace",
                "--threads",
                "--type",
                "--type-not",
            }
        )
    else:
        long_options_with_value.update(
            {
                "--devices",
                "--directories",
                "--exclude",
                "--exclude-dir",
                "--exclude-from",
            }
        )
    neutral_long_options = {
        "--byte-offset",
        "--fixed-strings",
        "--ignore-case",
        "--invert-match",
        "--line-buffered",
        "--line-number",
        "--no-filename",
        "--null",
        "--null-data",
        "--recursive",
        "--text",
        "--with-filename",
        "--word-regexp",
        "--line-regexp",
    }
    if is_ripgrep:
        neutral_long_options.update(
            {
                "--binary",
                "--follow",
                "--hidden",
                "--no-ignore-case",
                "--no-line-number",
                "--trim",
                "--unrestricted",
            }
        )

    # Context options print lines AROUND each match; with `-o` some greps
    # print those surrounding lines in full, which is file content the
    # names-only pattern never selected. No safe mode admits them.
    context_options = {"A", "B", "C"}
    context_long_options = {"--after-context", "--before-context", "--context"}

    output_modes = set()
    patterns = []
    pattern_is_unknown = False
    positional_pattern = None
    index = command_index + 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            positional_pattern = tokens[index] if index < len(tokens) else None
            break
        if token.startswith("--"):
            option, separator, attached_value = token.partition("=")
            if option in {"--count", "--count-matches"}:
                if separator or (option == "--count-matches" and not is_ripgrep):
                    return False
                output_modes.add("count")
                index += 1
                continue
            if option in {"--files-with-matches", "--files-without-match"}:
                if separator:
                    return False
                output_modes.add("files")
                index += 1
                continue
            if option == "--only-matching":
                if separator:
                    return False
                output_modes.add("only_matching")
                index += 1
                continue
            if option in context_long_options:
                return False
            if option in long_options_with_value:
                if separator:
                    operand = attached_value
                else:
                    index += 1
                    if index >= len(tokens):
                        return False
                    operand = tokens[index]
                if not operand:
                    return False
                if option == "--regexp":
                    patterns.append(operand)
                elif option == "--file":
                    pattern_is_unknown = True
                index += 1
                continue
            if option in neutral_long_options and not separator:
                index += 1
                continue
            # Optional operands and unknown options are ambiguous here. The
            # guard is deciding whether content can reach model context, so an
            # unproven output shape is never granted a safe-mode exemption.
            return False
        if token.startswith("-") and token != "-":
            flags = token[1:]
            if not flags:
                return False
            flag_index = 0
            while flag_index < len(flags):
                flag = flags[flag_index]
                if flag in safe_short_modes:
                    output_modes.add(safe_short_modes[flag])
                    flag_index += 1
                    continue
                if flag == "o":
                    output_modes.add("only_matching")
                    flag_index += 1
                    continue
                if flag in context_options:
                    return False
                if flag in short_options_with_value:
                    operand = flags[flag_index + 1 :]
                    if not operand:
                        index += 1
                        if index >= len(tokens):
                            return False
                        operand = tokens[index]
                    if flag == "e":
                        patterns.append(operand)
                    elif flag == "f":
                        pattern_is_unknown = True
                    # The remainder belongs to this option; do not scan an
                    # attached pattern such as `-eclient_secret` as flags.
                    flag_index = len(flags)
                    continue
                if flag in neutral_short_options:
                    flag_index += 1
                    continue
                return False
            index += 1
            continue
        positional_pattern = token
        break

    if len(output_modes) != 1:
        return False
    output_mode = next(iter(output_modes))
    if output_mode in {"count", "files"}:
        return True
    if output_mode != "only_matching" or pattern_is_unknown:
        return False

    # Safe ONLY for the two complete documented names-only patterns.
    # Substring matching is unsafe: `^[A-Z_]*=.*` contains the old accepted
    # prefix but continues through the value and prints it.
    if positional_pattern is not None:
        patterns.append(positional_pattern)
    return bool(patterns) and all(
        pattern
        in {
            "^[A-Z_]*=",
            "^[A-Za-z_][A-Za-z0-9_]*=",
        }
        for pattern in patterns
    )


_WRAPPER_PUNCTUATION = "'\"()`$<>;,"


def _strip_wrapper_punctuation(cand: str) -> str:
    """Strip quote/bracket/backtick/dollar/redirect wrapper punctuation to a
    FIXED POINT over the combined charset, not as separate single-charset
    passes.

    An earlier revision stripped quotes then brackets as two sequential
    `str.strip()` calls, each over its own narrow charset. A token whose
    trailing characters INTERLEAVE both charsets survives only partially
    cleaned: `echo "$(cat "<cred>")"` whitespace-splits to a trailing token
    ending in `)"` — a quote-only pass removes the `"` and stops at `)` (not
    in that charset); a bracket-only pass then removes the `)` and stops at
    the now-exposed `"` (not in that charset) — leaving `<cred>"` glued to
    the path, which fails every `fnmatch` in CREDENTIAL_PATH_GLOBS and
    silently disables every downstream content-dump check for that segment
    (CONFIRMED, security review, ateles#1302 round 5/Falco).

    Looping a single combined-charset `strip()` to a fixed point closes this
    regardless of how the wrapper punctuation interleaves — `)"`, `")`,
    backtick-quote combinations, and `<(...)` process-substitution's
    trailing `)` are all in the one charset stripped every iteration."""
    while True:
        stripped = cand.strip(_WRAPPER_PUNCTUATION)
        if stripped == cand:
            return stripped
        cand = stripped


def _extract_paths(segment: str):
    """Cheap tokenization: return every whitespace-delimited token that
    looks like a path (contains '/' or a dot-extension), stripped of shell
    quoting AND of wrapper punctuation ($(...), backticks, subshell parens,
    process substitution) that a wrapped invocation leaves stuck to the path
    text — without this, `$(cat f.env)`, `` `cat f.env` ``, `(cat f.env)`,
    and `<(cat f.env)` all mangle the trailing token into "f.env)" /
    "f.env`", which then fails the credential match and lets the wrapper
    through. This was a live bypass found while testing this hook against
    gmail_send_gate.py's own evasion-vector list, and a second-generation
    bypass (interleaved quote+bracket wrapper punctuation) found in security
    review (ateles#1302 round 5/Falco) — see `_strip_wrapper_punctuation`.
    Good enough for a fail-open guard — false negatives here are tolerable
    (defense in depth, not a hermetic seal, exactly like
    sibling_repo_worktree_guard.py's own stated limitation)."""
    out = []
    try:
        spans = []
        tokens = _lex(segment, spans)
        decoded = [
            (text, _raw_word_is_literal(segment[start:end]))
            for (kind, text), (start, end) in zip(tokens, spans)
            if kind == "word"
        ]
        lexed = True
    except ValueError:
        decoded, lexed = [], False
    for position, tok in enumerate(segment.split()):
        cand = _strip_wrapper_punctuation(tok)
        if not cand or cand.startswith("-"):
            continue
        if lexed and any(ch in cand for ch in "'\"\\"):
            continue  # judged below in the form the shell actually opens
        # A `key=value` token (`dd if=<path>`, `--file=<path>`) carries the
        # path after the `=`, not as the whole token — strip a leading
        # `bareword=`/`--flag=` prefix so `if=/x/.env` yields `/x/.env`
        # rather than failing every credential-glob match outright. Only
        # ONE `=` is stripped (rsplit not needed — dd's own value never
        # contains another `=`), and only when what follows still looks
        # path-shaped.
        eq_idx = cand.find("=")
        if 0 < eq_idx < len(cand) - 1 and re.match(r"^[\w-]+$", cand[:eq_idx]):
            after = cand[eq_idx + 1 :]
            if "/" in after or "." in after:
                cand = after
        if (
            "/" in cand
            or "." in cand
            or _is_existing_link(cand)
            or (position > 0 and _bare_word_names_credential(cand))
        ):
            out.append(cand)
    # The same text as the shell decodes it: quoting, escapes, ANSI-C and
    # locale quoting removed and quoted pieces joined, then every operand
    # shape a reader accepts (attached flag values, `--opt=path`, `key=path`,
    # `@path`, path lists, brace alternatives, globs).
    budget = _OperandBudget()
    for position, (word, literal) in enumerate(decoded):
        for cand in _operand_candidates(word, expand_shell=not literal, budget=budget):
            if (
                "/" in cand
                or "." in cand
                or _is_existing_link(cand)
                or (position > 0 and _bare_word_names_credential(cand))
            ):
                out.append(cand)
    return list(dict.fromkeys(out))


_GLOB_CHARS = "*?["
_MAX_GLOB_MATCHES = 256
_MAX_OPERAND_STEPS = 512
_MAX_OPERAND_CHARS = 1024 * 1024
_MAX_BRACE_DEPTH = 64
_COMPLEX_OPERAND = "an operand exceeding the credential inspection budget"
_COMPLEX_OPERAND_REASON = (
    "Credential inspection could not safely finish this operand's expansion. "
    "Split the command or use a script file instead of a large inline program; "
    "the command was not allowed without inspection."
)


class _InspectionLimitExceeded(Exception):
    pass


class _OperandBudget:
    def __init__(self):
        self.steps = 0
        self.chars = 0

    def take(self, value: str):
        self.steps += 1
        self.chars += len(value)
        if self.steps > _MAX_OPERAND_STEPS or self.chars > _MAX_OPERAND_CHARS:
            raise _InspectionLimitExceeded


def _operand_candidates(word: str, *, expand_shell: bool = True, budget=None):
    """Every path a decoded shell *word* may hand a reader: the word itself;
    the value of an attached short flag (`-f<path>`), a long flag
    (`--opt=<path>`) or an assignment (`if=<path>`); an `@<path>` file
    reference; each member of a `:` or `,` list; each brace alternative; and
    what a glob expands to on disk."""
    budget = budget if budget is not None else _OperandBudget()

    def initial():
        yield word
        if word.startswith("@"):
            yield word[1:]
        if word.startswith("--") and "=" in word:
            yield word.split("=", 1)[1]
        elif word.startswith("-") and not word.startswith("--") and len(word) > 2:
            for cut in range(2, len(word)):
                yield word[cut:]
        if "=" in word:
            yield word.split("=", 1)[1]
            yield word.rsplit("=", 1)[1]

    def split_forms(forms, separator):
        for form in forms:
            yield form
            if separator in form and "://" not in form:
                yield from (part for part in form.split(separator) if part)

    seen = set()
    for form in split_forms(split_forms(initial(), ":"), ","):
        budget.take(form)
        # Quoted/escaped literals are not shell brace or glob expressions.
        # Expanding an inline Python/JSON program here used to manufacture a
        # Cartesian product of its dictionaries, retaining every result.
        alternatives = _glob_alternatives(form, budget=budget) if expand_shell else (form,)
        for alternative in alternatives:
            candidates = [alternative]
            if expand_shell and any(ch in alternative for ch in _GLOB_CHARS):
                candidates.extend(_glob_matches(alternative))
            for candidate in candidates:
                budget.take(candidate)
                if candidate and candidate not in seen:
                    seen.add(candidate)
                    yield candidate


def _glob_matches(pattern: str) -> list[str]:
    import glob as _glob

    norm = _normalize_path(pattern)
    bases = [""] if norm.startswith("/") else list(_BASE_DIRECTORIES) or [os.getcwd()]
    found: list[str] = []
    for base in bases:
        try:
            try:
                matches = _glob.iglob(os.path.join(base, norm), include_hidden=True)
            except TypeError:  # Python < 3.11
                matches = _glob.iglob(os.path.join(base, norm))
            for match in matches:
                found.append(match)
                if len(found) >= _MAX_GLOB_MATCHES:
                    return found
        except Exception:  # noqa: BLE001
            continue
    return found


def _is_existing_link(candidate: str) -> bool:
    """A bare word (no slash, no dot) that names a symbolic link in the
    working directory: it has the shape of a command word but may point at a
    credential, so it is a path candidate too."""
    bases = ("",) + _BASE_DIRECTORIES
    for base in bases:
        try:
            if os.path.islink(os.path.join(base, os.path.expanduser(candidate))):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _bare_word_names_credential(candidate: str) -> bool:
    """A bare word (no slash, no dot) that, read from one of the working
    directories in play, is a credential path: any file name inside a
    credential directory after a `cd` into it. The command word itself is
    excluded by the caller."""
    return any(
        is_credential_path(os.path.join(base, candidate)) for base in _BASE_DIRECTORIES
    )


# Path-shaped substrings ANYWHERE in a string, not just whitespace-delimited
# tokens — needed for an interpreter's inline program, where the target path
# sits inside a quoted literal with no surrounding whitespace of its own,
# e.g. `open('/x/.env')`. Matches a run of "path-ish" characters (no
# whitespace, no quote, no shell metacharacter) that contains at least one
# `/` or a dot-extension, mirroring `_extract_paths`'s own definition of
# "looks like a path" but without requiring whitespace boundaries.
_EMBEDDED_PATH_RE = re.compile(r"""[^\s'"();`$|&]+""")


def _extract_embedded_paths(text: str):
    out = []
    for cand in _EMBEDDED_PATH_RE.findall(text):
        cand = cand.rstrip(";,)")
        if not cand or cand.startswith("-"):
            continue
        if "/" in cand or "." in cand:
            out.append(cand)
    return out


# Interpreters whose `-c`/`-e` (or `-pe`/`-ne` for perl) flag takes an INLINE
# PROGRAM as its very next argument, rather than a script file path. Only
# these forms are in scope — `python3 script.py <credential path>` passes
# the path as an ordinary argv entry to a FILE-based script this hook cannot
# see into, which is a different (and already out-of-scope, per this hook's
# stated "not a hermetic seal" limitation) problem.
_INTERPRETER_INLINE_RE = re.compile(
    r"\b(?:python[0-9.]*|perl|ruby|node|nodejs)\b[^;&|\n]*?\s(?:-c|-e|-pe|-ne)\b"
)


def _interpreter_inline_credential_hit(segment: str) -> str | None:
    """Refuse `python3 -c '...'` / `perl -e '...'` / `ruby -e '...'` /
    `node -e '...'` whose inline program text NAMES a credential path,
    regardless of what the program does with it — this hook cannot parse
    arbitrary interpreted code to tell a safe access from a dump, so any
    inline program that mentions the path at all is treated as unsafe."""
    if not _INTERPRETER_INLINE_RE.search(segment):
        return None
    for cand in _extract_embedded_paths(segment):
        if is_credential_path(cand):
            return cand
    return None


def _decoded_inline_credential_hit(command: str) -> str | None:
    """Inspect the inline program before coarse segment splitting loses its
    shell quoting (including quote concatenation around string literals).
    Literal programs need no shell expansion, but their credential references
    must still receive the existing inline-interpreter check.
    """
    for words, _redirects in _parsed_commands(command):
        index = _command_index(words)
        if index is None:
            continue
        name = _basename(words[index])
        for position in range(index + 1, len(words) - 1):
            flag = words[position]
            if flag not in {"-c", "-e", "-pe", "-ne"}:
                continue
            if not _INTERPRETER_INLINE_RE.search(f"{name} {flag} "):
                continue
            for candidate in _extract_embedded_paths(words[position + 1]):
                if is_credential_path(candidate):
                    return candidate
    return None


def _segment_touches_credential(segment: str) -> str | None:
    """Return a human path description if `segment` names a credential path
    in a way that would print its content, else None."""
    paths = _extract_paths(segment)
    cred_paths = [p for p in paths if is_credential_path(p)]
    if not cred_paths:
        return _recursive_search_over_territory(segment, paths)

    if _CONTENT_DUMP_CMDS.search(segment) or _SED_AWK_RE.search(segment):
        return cred_paths[0]

    # A shell run on the file (`bash <file>`, `sh -v <file>`) executes it
    # line by line and reports each line it cannot run, values included; a
    # link created to a credential is a read path the next command takes.
    if _runs_shell_or_links(segment):
        return cred_paths[0]

    if _GREP_RE.search(segment) and not _grep_is_safe_mode(segment):
        return cred_paths[0]

    # `< <credential path>` combined with a read-and-print-shaped construct
    # (`while read`, `read var`, `xargs`) — the shell-native alternative to
    # `cat <path>`.
    if _STDIN_LOOP_RE.search(segment) and re.search(
        r"<\s*" + re.escape(cred_paths[0]), segment
    ):
        return cred_paths[0]

    # `git diff --no-index <a> <b>` prints file content as a unified diff,
    # same hazard class as `cat` — cheap, non-blocking addition from
    # security review (ateles#1302 round 2).
    if _GIT_DIFF_NO_INDEX_RE.search(segment):
        return cred_paths[0]

    return None


def _command_words(segment: str) -> list[str]:
    try:
        words = shlex.split(segment)
    except ValueError:
        words = segment.split()
    return [_strip_wrapper_punctuation(w) for w in words]


def _runs_shell_or_links(segment: str) -> bool:
    """True for a segment that runs a shell on a credential file as a direct
    argument (`bash <file>`; a `-c` program is a different case) or creates
    a link (`ln -s <credential> <name>`). Sourcing is not covered here."""
    words = _command_words(segment)
    for index, word in enumerate(words):
        name = word.rsplit("/", 1)[-1]
        if name in ("ln", "link"):
            return True
        if name in _INTERACTIVE_SHELLS:
            for argument in words[index + 1 :]:
                if (
                    argument.startswith("-")
                    and not argument.startswith("--")
                    and "c" in argument[1:].lower()
                ):
                    break  # `-c`: everything after is program text
                if (
                    argument
                    and not argument.startswith("-")
                    and not any(c.isspace() for c in argument)
                    and is_credential_path(argument)
                ):
                    return True
    return False


_RECURSIVE_SEARCH_RE = re.compile(r"\b(?:grep|egrep|fgrep|rg|ag|ack)\b")
_FIND_EXEC_RE = re.compile(r"\bfind\b[^|]*\s-(?:exec|execdir|ok|okdir)\b")


def _recursive_search_over_territory(segment: str, paths: list[str]) -> str | None:
    """A recursive content search (`grep -r`, `rg`, `find ... -exec cat`)
    rooted at a credential directory, or a directory above one, reads
    credential files it never names. Refused for the modes that print
    matched text; names-only grep modes stay allowed."""
    if _RECURSIVE_SEARCH_RE.search(segment) and not _grep_is_safe_mode(segment):
        for candidate in paths:
            if is_credential_territory(candidate):
                return candidate
    if _FIND_EXEC_RE.search(segment) and _CONTENT_DUMP_CMDS.search(segment):
        for candidate in paths:
            if is_credential_territory(candidate):
                return candidate
    return None


# Interpreters that read a program from standard input when given no script,
# or whose program may consume standard input in any way. Fed a credential
# file by redirection, the program text never has to name the path, so the
# inline-program check cannot see it.
_INTERPRETER_NAMES = frozenset(
    {
        "python", "python2", "python3", "perl", "ruby", "node", "nodejs", "deno",
        "bun", "php", "lua", "luajit", "osascript", "jq", "awk", "gawk", "mawk",
        "sed", "tclsh", "Rscript", "swift", "bash", "sh", "zsh", "dash", "ksh",
        "tee", "exec",
    }
)  # fmt: skip
_INTERPRETER_VERSIONED_RE = re.compile(r"^(?:python|pypy)[0-9.]*$")


def _is_interpreter_word(word: str) -> bool:
    name = word.rsplit("/", 1)[-1]
    return name in _INTERPRETER_NAMES or bool(_INTERPRETER_VERSIONED_RE.match(name))


_STDIN_REDIRECT_RE = re.compile(r"(?:^|[\s;&|({])[0-9]*<(?![<(&])\s*(\S+)")


def _interpreter_stdin_credential_hit(command: str) -> str | None:
    """Refuse an interpreter command whose standard input is redirected from
    a credential path (`python3 -c '<program>' < <path>`), whatever the
    program text says. Judged on the WHOLE command text: the redirect often
    trails a compound command (`{ python3 ...; } < <path>`), and `exec 3<
    <path>` hands the open file to anything that follows."""
    joined = _join_line_continuations(command)
    redirected = [
        _strip_wrapper_punctuation(m.group(1))
        for m in _STDIN_REDIRECT_RE.finditer(joined)
    ]
    credential = next((r for r in redirected if is_credential_path(r)), None)
    if credential is None:
        return None
    if any(_is_interpreter_word(w) for w in _command_words(joined)):
        return credential
    return None


# ---------------------------------------------------------------------------
# Shell-word parsing shared by the stdin-redirect, source and search checks.
#
# Regexes over the raw command text kept missing valid shell spellings:
# a redirect with no space before `<` (`python3<file`), a quoted operand with
# a space in it, `source -- file`, a path built from quoted pieces
# (`demo.en'v'`), a bare `~` root. One small lexer decodes quoting and
# escaping the way a shell does, separates operators from words, and the
# checks below work on decoded words, so they cannot disagree with each
# other about where a word starts and ends.
# ---------------------------------------------------------------------------

_OPERATORS = (
    "<<<", "<<-", "&&", "||", ";;", ">>", "<<", "<&", ">&", "<>", "|&", "<(", ">(",
    ";", "&", "|", "(", ")", "<", ">", "\n",
)  # fmt: skip


_ANSI_C_SIMPLE = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
    "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}  # fmt: skip


def _decode_ansi_c_escape(text: str, index: int) -> tuple[str, int]:
    """Decode the escape starting at *index* (just past the backslash) inside
    ``$'...'``; return the character(s) and the index after the escape."""
    char = text[index]
    if char in _ANSI_C_SIMPLE:
        return _ANSI_C_SIMPLE[char], index + 1
    for prefix, base, width in (("x", 16, 2), ("u", 16, 4), ("U", 16, 8)):
        if char == prefix:
            match = re.match(r"[0-9A-Fa-f]{1,%d}" % width, text[index + 1 :])
            if match:
                return chr(int(match.group(0), base)), index + 1 + len(match.group(0))
            return "\\" + char, index + 1
    if char in "01234567":
        match = re.match(r"[0-7]{1,3}", text[index:])
        return chr(int(match.group(0), 8) & 0xFF), index + len(match.group(0))
    if char == "c" and index + 1 < len(text):
        return chr(ord(text[index + 1]) & 0x1F), index + 2
    return "\\" + char, index + 1


def _lex(command: str, spans: list | None = None):
    """Split *command* into ``(kind, text)`` tokens, kind ``"word"`` or ``"op"``.

    Quotes and backslash escapes are decoded; a command or variable
    substitution is kept verbatim inside its word. Raises ``ValueError`` on an
    unterminated quote, so callers can fall back to their coarser checks.

    When *spans* is a list, one ``(start, end)`` pair is appended per token,
    in step with the returned list: the half-open range of the token's RAW
    text in *command*, quotes and escapes included.
    """
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(command)
    word: list[str] = []
    in_word = False
    start = 0

    def flush():
        nonlocal in_word
        if in_word:
            tokens.append(("word", "".join(word)))
            if spans is not None:
                spans.append((start, i))
            word.clear()
            in_word = False

    while i < n:
        ch = command[i]
        if not in_word:
            start = i
        if ch in " \t\r":
            flush()
            i += 1
        elif ch == "\\":
            if i + 1 < n and command[i + 1] == "\n":
                i += 2  # line continuation
                continue
            if i + 1 < n:
                word.append(command[i + 1])
                in_word = True
                i += 2
            else:
                i += 1
        elif ch == "'":
            end = command.find("'", i + 1)
            if end < 0:
                raise ValueError("unterminated single quote")
            word.append(command[i + 1 : end])
            in_word = True
            i = end + 1
        elif ch == '"':
            i += 1
            in_word = True
            while True:
                if i >= n:
                    raise ValueError("unterminated double quote")
                c = command[i]
                if c == '"':
                    i += 1
                    break
                if c == "\\" and i + 1 < n and command[i + 1] in '$`"\\\n':
                    if command[i + 1] != "\n":
                        word.append(command[i + 1])
                    i += 2
                    continue
                word.append(c)
                i += 1
        elif ch == "#" and not in_word:
            while i < n and command[i] != "\n":
                i += 1
        elif ch == "$" and command.startswith("$'", i):
            # ANSI-C quoting: backslash escapes are decoded by the shell.
            j, decoded = i + 2, []
            while True:
                if j >= n:
                    raise ValueError("unterminated ANSI-C quote")
                c = command[j]
                if c == "'":
                    break
                if c == "\\" and j + 1 < n:
                    escape, j = _decode_ansi_c_escape(command, j + 1)
                    decoded.append(escape)
                    continue
                decoded.append(c)
                j += 1
            word.append("".join(decoded))
            in_word = True
            i = j + 1
        elif ch == "$" and command.startswith('$"', i):
            i += 1  # locale quoting reads like double quoting
            in_word = True
        elif ch == "$" and command.startswith("$(", i):
            depth, j = 0, i + 1
            while j < n:
                if command[j] == "(":
                    depth += 1
                elif command[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            word.append(command[i : j + 1])
            in_word = True
            i = j + 1
        elif ch == "`":
            end = command.find("`", i + 1)
            if end < 0:
                raise ValueError("unterminated backtick")
            word.append(command[i : end + 1])
            in_word = True
            i = end + 1
        else:
            op = next((o for o in _OPERATORS if command.startswith(o, i)), None)
            if op:
                flush()
                tokens.append(("op", op))
                if spans is not None:
                    spans.append((i, i + len(op)))
                i += len(op)
            else:
                word.append(ch)
                in_word = True
                i += 1
    flush()
    return tokens


_CONTROL_OPERATORS = frozenset({"\n", ";", ";;", "&", "&&", "||", "|", "|&", "(", ")"})
_REDIRECT_FROM_FILE = frozenset({"<", "<>"})
_LEADING_KEYWORDS = frozenset(
    {"{", "}", "!", "if", "then", "else", "elif", "fi", "do", "done", "while", "until",
     "time", "coproc"}
)  # fmt: skip
_COMMAND_PREFIXES = frozenset(
    {"sudo", "env", "nohup", "command", "builtin", "exec", "nice", "stdbuf", "xargs"}
)
_SHELL_EXPANSION_RE = re.compile(r"\$\(|`|\$\{?[A-Za-z_]")



def _basename(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _simple_commands(command: str):
    """Decode *command* into simple commands: ``(words, redirects)`` pairs,
    where each redirect is ``(operator, operand-or-None)``. Control operators
    and process-substitution brackets end a command; heredoc bodies are lexed
    as ordinary text, which can only add commands to inspect."""
    tokens = _lex(command)
    commands = []
    words: list[str] = []
    redirects: list[tuple[str, str | None]] = []

    def end():
        nonlocal words, redirects
        if words or redirects:
            commands.append((words, redirects))
        words, redirects = [], []

    index = 0
    while index < len(tokens):
        kind, text = tokens[index]
        if kind == "word":
            words.append(text)
        elif text in _CONTROL_OPERATORS or text in ("<(", ">("):
            end()
        else:  # a redirection: its operand is the next word
            operand = None
            if index + 1 < len(tokens) and tokens[index + 1][0] == "word":
                operand = tokens[index + 1][1]
                index += 1
            redirects.append((text, operand))
        index += 1
    end()
    return commands


def _command_index(words: list[str]) -> int | None:
    """Index of the command word, past keywords, assignments and wrappers."""
    index = 0
    while index < len(words):
        word = words[index]
        if word in _LEADING_KEYWORDS or re.match(r"[A-Za-z_][A-Za-z0-9_]*=", word):
            index += 1
            continue
        if _basename(word) in _COMMAND_PREFIXES:
            index += 1
            while index < len(words) and (
                words[index].startswith("-")
                or re.match(r"[A-Za-z_][A-Za-z0-9_]*=", words[index])
            ):
                index += 1
            continue
        return index
    return None


def _shell_c_body(args: list[str]) -> str | None:
    for position, arg in enumerate(args):
        if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
            if position + 1 < len(args):
                return args[position + 1]
    return None


def _parsed_commands(command: str, depth: int = 0):
    """Simple commands of *command*, including those inside `sh -c '...'` and
    `eval ...` bodies. Empty when the text cannot be lexed (callers keep their
    coarser regex checks for that case)."""
    try:
        base = _simple_commands(command)
    except ValueError:
        return []
    found = list(base)
    if depth >= 4:
        return found
    for words, _redirects in base:
        index = _command_index(words)
        if index is None:
            continue
        name = _basename(words[index])
        body = None
        if name in _INTERACTIVE_SHELLS:
            body = _shell_c_body(words[index + 1 :])
        elif name == "eval":
            body = " ".join(words[index + 1 :])
        if body:
            found.extend(_parsed_commands(body, depth + 1))
    return found


def _token_interpreter_stdin_hit(command: str) -> str | None:
    """An interpreter (or `exec`) in a command whose standard input is
    redirected from a credential path, judged on decoded words: compact
    `python3<file`, quoted operands with spaces, redirects on compound
    commands, and bodies of `sh -c`."""
    commands = _parsed_commands(command)
    credential = None
    for _words, redirects in commands:
        for operator, operand in redirects:
            if operator in _REDIRECT_FROM_FILE and operand and is_credential_path(operand):
                credential = operand
    if credential is None:
        return None
    for words, _redirects in commands:
        if any(_is_interpreter_word(word) for word in words):
            return credential
    return None


def _token_sources_credential(command: str) -> bool:
    """True when a decoded `source`/`.` command names a credential path,
    allowing `--` and shell quoting inside the operand."""
    for words, _redirects in _parsed_commands(command):
        index = _command_index(words)
        if index is None or words[index] not in ("source", "."):
            continue
        operands = words[index + 1 :]
        if operands and operands[0] == "--":
            operands = operands[1:]
        if operands and is_credential_path(operands[0]):
            return True
    return False


_SEARCH_NAMES = frozenset({"grep", "egrep", "fgrep", "rg", "ag", "ack"})
_RECURSIVE_BY_DEFAULT = frozenset({"rg", "ag", "ack"})
_SEARCH_SHORT_WITH_ARG = {
    "grep": set("ABCDdefm"),
    "rg": set("ABCEMTefgjmrtd"),
    "default": set("ABCGgm"),
}
_SEARCH_LONG_WITH_ARG = frozenset(
    {
        "--after-context", "--before-context", "--context", "--max-count", "--regexp",
        "--file", "--include", "--exclude", "--exclude-dir", "--include-dir",
        "--binary-files", "--devices", "--directories", "--label", "--encoding",
        "--max-columns", "--type-not", "--glob", "--iglob", "--threads", "--replace",
        "--type", "--max-depth", "--max-filesize", "--path-separator", "--pre",
        "--pre-glob", "--sort", "--sortr", "--type-add", "--type-clear",
        "--context-separator", "--colors", "--engine", "--ignore-file",
    }
)  # fmt: skip
_FIND_EXEC_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})


def _search_roots(name: str, args: list[str]):
    """``(roots, recursive_flag)`` for a grep-family invocation. Roots are the
    positional operands past the pattern; empty means the implicit root."""
    family = "grep" if name in ("grep", "egrep", "fgrep") else (
        "rg" if name == "rg" else "default"
    )
    short_with_arg = _SEARCH_SHORT_WITH_ARG[family]
    positional: list[str] = []
    pattern_given = False
    recursive = name in _RECURSIVE_BY_DEFAULT
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            positional.extend(args[index + 1 :])
            break
        if arg.startswith("--"):
            flag = arg.split("=", 1)[0]
            if flag in ("--regexp", "--file"):
                pattern_given = True
            if flag in ("--recursive", "--dereference-recursive"):
                recursive = True
            if flag == "--directories" and arg.endswith("recurse"):
                recursive = True
            index += 2 if ("=" not in arg and flag in _SEARCH_LONG_WITH_ARG) else 1
            if flag == "--directories" and index - 1 < len(args) and "=" not in arg:
                if index - 1 < len(args) and args[index - 1] == "recurse":
                    recursive = True
        elif arg.startswith("-") and len(arg) > 1:
            letters = arg[1:]
            consumed_next = False
            for offset, letter in enumerate(letters):
                if family == "grep" and letter in "rR":
                    recursive = True
                if letter in short_with_arg:
                    if letter in "ef":
                        pattern_given = True
                    consumed_next = offset == len(letters) - 1
                    break
            if family == "grep" and letters.startswith("d") and (
                letters[1:] == "recurse"
                or (len(letters) == 1 and index + 1 < len(args) and args[index + 1] == "recurse")
            ):
                recursive = True
            index += 2 if consumed_next else 1
        else:
            positional.append(arg)
            index += 1
    roots = positional if pattern_given else positional[1:]
    return roots, recursive


def _find_roots_and_readers(args: list[str]):
    """``(roots, runs_a_reader)`` for a `find` invocation."""
    roots: list[str] = []
    index = 0
    while index < len(args) and args[index] in ("-H", "-L", "-P", "-x", "-X", "-E", "-s"):
        index += 1
    while index < len(args) and not (
        args[index].startswith("-") or args[index] in ("!", "(", "\\(")
    ):
        roots.append(args[index])
        index += 1
    runs_reader = False
    while index < len(args):
        if args[index] in _FIND_EXEC_FLAGS:
            clause: list[str] = []
            index += 1
            while index < len(args) and args[index] not in (";", "+", "\\;"):
                clause.append(args[index])
                index += 1
            if _clause_is_reader(clause):
                runs_reader = True
        index += 1
    return roots, runs_reader


def _clause_is_reader(clause: list[str]) -> bool:
    """Whether a `find -exec` argv can print file content: the same reader set
    the direct-path checks use (dump commands, sed/awk, search tools,
    interpreters and shells)."""
    text = " ".join(clause)
    return bool(
        _CONTENT_DUMP_CMDS.search(text)
        or _SED_AWK_RE.search(text)
        or _GREP_RE.search(text)
        or any(_is_interpreter_word(word) for word in clause)
        or any(_basename(word) == "xargs" for word in clause)
    )


def _glob_prefix(path: str) -> str:
    parts = path.split("/")
    for position, part in enumerate(parts):
        if any(ch in part for ch in "*?["):
            return "/".join(parts[:position]) or "/"
    return path


def _root_in_territory(roots, possible_cwds):
    for root in roots:
        for base in possible_cwds:
            if root is None:
                if base is None:
                    return "<unknown working directory>"
                candidate = base
            else:
                expanded = _normalize_path(root)
                if "$" in expanded or "`" in expanded:
                    continue  # computed path: not analysed (documented limit)
                if not os.path.isabs(expanded):
                    if base is None:
                        return "<unknown working directory>"
                    expanded = os.path.join(base, expanded)
                candidate = _glob_prefix(expanded)
            if is_credential_territory(candidate):
                return candidate
    return None


def _initial_directories(cwd: str | None) -> list[str | None]:
    possible: list[str | None] = []
    for base in (cwd, os.getcwd()):
        if base and base not in possible:
            possible.append(base)
    return possible


def _track_directory_change(name: str, args: list[str], possible: list) -> bool:
    """When *name* changes directory, widen *possible* with every directory
    it may enter (``None`` for one that cannot be resolved from the text) and
    return True; otherwise leave it alone and return False."""
    if name not in ("cd", "pushd", "popd"):
        return False
    operands = [a for a in args if not a.startswith("-") or a == "-"]
    if name == "popd" or (operands and operands[0] == "-"):
        if None not in possible:
            possible.append(None)
        return True
    target = _normalize_path(operands[0] if operands else "~")
    if "$" in target or "`" in target:
        if None not in possible:
            possible.append(None)
        return True
    for base in list(possible):
        new = target if os.path.isabs(target) else (
            os.path.normpath(os.path.join(base, target)) if base else None
        )
        if new not in possible:
            possible.append(new)
    return True


_CD_FALLBACK_RE = re.compile(r"(?:^|[;&|(\n{]|\bthen|\bdo)\s*(?:cd|pushd)\s+([^\s;&|)]+)")


def _possible_directories(command: str, cwd: str | None) -> list[str]:
    """Every directory a relative operand in *command* may be read from: the
    payload directory, the hook's own, and every literal `cd`/`pushd` target
    anywhere in the command (a deliberate over-approximation: order is not
    tracked, so a later `cd` widens the set for earlier commands too). A
    directory that cannot be resolved from the text (`cd "$X"`) adds
    nothing; that case stays a documented limit for direct readers."""
    possible = _initial_directories(cwd)
    parsed = _parsed_commands(command)
    if parsed:
        for words, _redirects in parsed:
            index = _command_index(words)
            if index is not None:
                _track_directory_change(_basename(words[index]), words[index + 1 :], possible)
    else:  # the text does not lex: fall back to a coarse scan
        for match in _CD_FALLBACK_RE.finditer(command):
            _track_directory_change("cd", [match.group(1).strip("'\"")], possible)
    return [p for p in possible if p]


def _territory_search_hit(command: str, cwd: str | None = None) -> str | None:
    """Refuse a recursive search that can print matched text, or a `find`
    whose -exec runs a reader, when its root is credential territory.

    Roots are decoded shell words, so `~`, `~/`, quoted forms and globs all
    resolve alike. An omitted root is the working directory. A literal `cd`
    earlier in the same command widens the set of directories a later
    relative or omitted root may refer to (any directory entered so far, plus
    the hook's own), and an unresolvable `cd` makes relative roots refuse.
    """
    possible = _initial_directories(cwd)
    for words, _redirects in _parsed_commands(command):
        index = _command_index(words)
        if index is None:
            continue
        name = _basename(words[index])
        args = words[index + 1 :]
        if _track_directory_change(name, args, possible):
            continue
        roots = None
        if name in _SEARCH_NAMES:
            rebuilt = " ".join(shlex.quote(w) for w in words[index:])
            if _grep_is_safe_mode(rebuilt):
                continue
            roots, recursive = _search_roots(name, args)
            if not recursive:
                continue
        elif name == "find":
            roots, runs_reader = _find_roots_and_readers(args)
            if not runs_reader:
                continue
        if roots is None:
            continue
        hit = _root_in_territory(roots or [None], possible)
        if hit:
            return hit
    return None



def _command_sources_credential(command: str) -> bool:
    """True if ANY segment in the whole command sources a credential path
    (used to gate a later bare env/printenv/set dump elsewhere in the same
    command string)."""
    if _token_sources_credential(command):
        return True
    for segment in _split_segments(command):
        m = _SOURCE_RE.search(segment)
        if m and is_credential_path(m.group(1).strip("'\"")):
            return True
    return False


# Chain-level split: `&&`, `;`, `\n` — but NOT `|`, because a pipe carries
# DATA from one stage to the next within the same chain. `echo <credential
# path> | xargs cat` is one chain of two stages: the path is a bare argument
# to `echo` in stage 1, and `cat` in stage 2 has no path argument of its own
# at all — it receives the path as stdin via xargs. Splitting on `|` (as
# `_split_segments` does for the independent-segment case) loses that
# connection entirely, which was a live bypass found while testing this
# hook: neither stage alone names both "a credential path" and "a dump
# command", so `_segment_touches_credential` per SEGMENT_SPLIT-split piece
# never fires. `_command_sources_credential`'s SOURCE_RE-based check is
# unaffected by this distinction since sourcing is never usefully piped.
_CHAIN_SPLIT = re.compile(r"&&|[;\n]")
_PIPE_SPLIT = re.compile(r"\|\||\|")


def _chain_touches_credential_via_pipe(chain: str) -> str | None:
    """Return a path description if ANY stage of a `|`-joined chain names a
    credential path and ANY stage (the same one or a later one) is capable
    of dumping content — covering `cat <path> | ...` (path and dump in the
    same stage, already caught by `_segment_touches_credential`) as well as
    the indirect form `echo <path> | xargs cat` / `printf '%s' <path> | cat`,
    where the path is bare data handed to a later stage through the pipe."""
    stages = [s.strip() for s in _PIPE_SPLIT.split(chain) if s.strip()]
    if len(stages) < 2:
        return None
    cred_path = None
    for stage in stages:
        for p in _extract_paths(stage):
            if is_credential_path(p):
                cred_path = p
                break
        if cred_path:
            break
    if not cred_path:
        return None
    for stage in stages:
        if _CONTENT_DUMP_CMDS.search(stage) or _SED_AWK_RE.search(stage):
            return cred_path
        if _GREP_RE.search(stage) and not _grep_is_safe_mode(stage):
            return cred_path
    return None


def _redirected_stdin_loop_hit(command: str) -> str | None:
    """`while read ...; done < <credential path>` and `read var < <path>`
    split across MULTIPLE `;`-separated segments (`while read ...`, `do
    ...`, `done < <path>` are three different SEGMENT_SPLIT pieces), so
    neither the per-segment nor the pipe-chain check above sees both the
    loop construct and the redirected path together. Checked against the
    WHOLE command text instead, which is safe here specifically because
    both sides of the check (`_STDIN_LOOP_RE`, the `<` redirection) are
    narrow enough that a false hit would need a `while read`/`read`/`xargs`
    keyword AND a credential path literal to co-occur anywhere in the same
    command — a real bypass found in security review (ateles#1302 round 2
    follow-up), same shape as the earlier `xargs` pipe-chain fix."""
    if not _STDIN_LOOP_RE.search(command):
        return None
    for _words, redirects in _parsed_commands(command):
        for operator, operand in redirects:
            if operator in _REDIRECT_FROM_FILE and operand and is_credential_path(operand):
                return operand
    for cand in _extract_paths(command):
        if not is_credential_path(cand):
            continue
        if re.search(r"<\s*" + re.escape(cand), command):
            return cand
    return None


# ---------------------------------------------------------------------------
# Search patterns are data, not operands.
#
# The checks below match path-shaped and command-shaped TEXT anywhere in a
# command. A search for the text of a credential path or of a tripwire command
# in source code (a `rg` or `grep` whose pattern names the dotenv path or an
# `env -u NAME` form) therefore read as the credential read itself and was
# refused, which blocked diagnosing a credential defect in this very guard
# (Neotoma task ent_66d9c92e8343408876e3542b). The pattern of a
# `grep`/`rg` is data handed to the search program; what the
# program READS is its file operands, which stay fully judged.
#
# `_mask_search_patterns` replaces only the literal pattern word of a plain
# `grep` or `rg` with an inert placeholder before any check runs, and fails
# closed everywhere it is unsure (`_masking_is_safe_for` for the command,
# `_SEARCH_FLAGS` for the options). Scope was cut after three review rounds to
# what the task's false positives need: `grep -n 'text' file`, `rg -n 'text'
# dir`, with the options listed in `_SEARCH_FLAGS`, none of which takes a value.
# Everything else, including `egrep`, `fgrep`, `git grep`, valued options and
# any environment assignment, is judged as written.
# Redirection targets, file operands and everything outside the pattern word
# are untouched, so every read of a credential file stays refused.
# ---------------------------------------------------------------------------
_MASKED_PATTERN = "MASKEDSEARCHPATTERN"

# The ONLY options a masked search may carry, per tool: (short flags, long
# flags). Deliberately minimal, what a pattern-only source search needs
# (`grep -n 'text' file`, `rg -n 'text' dir`). Every option listed takes NO
# value, so the first positional word is always the pattern. Any other option,
# valued or not (`-e`, `-f`, `-A`, `-C`, `-m`, `-g`, `-o`, `--color`, ...),
# leaves the whole command judged as written: nothing here has to know a
# value-taking option's arity, which differs between grep implementations.
_SEARCH_FLAGS = {
    "grep": (
        frozenset("nirRHhwFEIs"),
        frozenset(
            {"--line-number", "--ignore-case", "--recursive", "--fixed-strings",
             "--extended-regexp", "--word-regexp", "--with-filename", "--no-filename"}
        ),
    ),
    "rg": (
        frozenset("niwFHIs"),
        frozenset(
            {"--line-number", "--ignore-case", "--fixed-strings", "--word-regexp",
             "--with-filename", "--no-filename"}
        ),
    ),
}  # fmt: skip


def _raw_word_is_literal(raw: str) -> bool:
    """True when the shell passes *raw* on as exactly its decoded text: no
    unquoted glob, brace or tilde expansion, and no parameter, command or
    arithmetic expansion anywhere (inside double quotes too). Anything this
    cannot prove literal is treated as code, never as data."""
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\":
            i += 2
        elif ch == "'":
            end = raw.find("'", i + 1)
            if end < 0:
                return False
            i = end + 1
        elif ch == '"':
            i += 1
            while i < n and raw[i] != '"':
                if raw[i] == "\\":
                    i += 2
                    continue
                if raw[i] in "$`":
                    return False
                i += 1
            if i >= n:
                return False
            i += 1
        elif ch in "*?[]{}$`~!^#":
            return False
        else:
            i += 1
    return True


# Masking is a POSITIVE precondition on the whole command, not a list of flows to
# refuse. Every rule below is "mask only if", so a shape nobody thought of is
# left judged as written. See `_masking_is_safe_for`.
#
# Words that open or close a compound command, define a function, or otherwise
# change what a later `grep` word runs or where its output goes.
_COMPOUND_WORDS = frozenset(
    {"{", "}", "!", "if", "then", "else", "elif", "fi", "for", "while", "until",
     "do", "done", "case", "esac", "select", "function", "coproc", "[[", "]]"}
)  # fmt: skip
_SHADOWING_COMMANDS = frozenset(
    {"alias", "unalias", "hash", "enable", "export", "declare", "typeset",
     "readonly", "local", "eval", "source", ".", "builtin", "unset", "set",
     "shopt", "trap"}
)  # fmt: skip
_SHADOWING_ASSIGNMENT_RE = re.compile(r"(?:PATH|BASH_ENV|ENV|SHELLOPTS|IFS|PS4)=")
# ANY environment assignment in command-prefix position declines masking. The
# search tools read their own options and config from the environment
# (`GREP_OPTIONS`, `RIPGREP_CONFIG_PATH`), which can turn the word the lexer
# calls the pattern into a file the program reads, so no list of "harmless"
# names is kept: the fall-through is the judgement the unmasked command gets.
_ASSIGNMENT_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Operators a masked command may contain. `>` forms are judged one by one
# (only `/dev/null` and `1`/`2` fd duplication are harmless); every other
# operator (grouping, `&`, `|&`, heredocs, process substitution) declines.
_MASKING_PLAIN_OPERATORS = frozenset({";", "&&", "||", "|", "\n", "<"})
_SEARCH_DIRECTORIES = ("/usr/bin/", "/bin/", "/usr/local/bin/", "/opt/homebrew/bin/")
# Pipe stages that only filter or count their input, with the EXACT options
# they may carry: (flags, flags taking a number, long flags, positionals).
# Anything outside this table, a file operand, a prefix word or an unlisted
# option makes the stage "not plain" and the search is left unmasked.
_PLAIN_FILTERS = {
    "head": (set(), set("nc"), set(), 0),
    "tail": (set(), set("nc"), set(), 0),
    "wc": (set("lwcmL"), set(), set(), 0),
    "sort": (set("nrufbdhVis"), set(), set(), 0),
    "uniq": (set("cdui"), set(), set(), 0),
    "nl": (set(), set(), set(), 0),
    "grep": (set("vicnwxFEhH"), set(), set(), 1),
    "rg": (set("vicnwxFhH"), set(), set(), 1),
}  # fmt: skip


def _is_plain_filter_stage(words: list[str]) -> bool:
    """True for a pipe stage that only filters or counts its input: a bare
    command name (no prefix word, no path), options from `_PLAIN_FILTERS`
    only, and exactly the positional operands the table allows (none, or one
    pattern for the grep family). It cannot name a file, so the text it is
    handed cannot be read back as a path."""
    if not words or words[0] not in _PLAIN_FILTERS:
        return False
    flags, numeric, longs, positionals_allowed = _PLAIN_FILTERS[words[0]]
    positionals = 0
    index = 1
    while index < len(words):
        word = words[index]
        if word == "--":
            positionals += len(words) - index - 1
            break
        if word.startswith("--"):
            if word not in longs:
                return False
        elif word.startswith("-") and word != "-":
            if re.fullmatch(r"-\d+", word) and words[0] in ("head", "tail"):
                index += 1
                continue
            cluster = word[1:]
            for position, flag in enumerate(cluster):
                if flag in numeric:
                    attached = cluster[position + 1 :]
                    if attached:
                        if not re.fullmatch(r"[0-9]+", attached):
                            return False
                    else:
                        index += 1
                        if index >= len(words) or not re.fullmatch(r"[0-9]+", words[index]):
                            return False
                    break
                if flag not in flags:
                    return False
        else:
            if any(ch in word for ch in "*?[]{}$`~!^#"):
                return False  # an unquoted-looking glob could expand to file names
            positionals += 1
        index += 1
    return positionals == positionals_allowed


def _bare_prefixes_only(words: list[str], index: int) -> bool:
    """True when every word before the command word is a shell keyword or a
    bare wrapper (`env`, `command`, `nohup`, `exec`, `sudo`, `xargs`) with NO
    option and NO environment assignment. `_command_index` skips option words
    without knowing which take a value, so a wrapper option whose value is
    spelled like a search tool would put the real program in the pattern
    slot; an assignment can change how the tool reads its own arguments."""
    for word in words[:index]:
        if word in _LEADING_KEYWORDS:
            continue
        if _basename(word) in _COMMAND_PREFIXES:
            continue
        return False
    return True


def _search_command_kind(words: list[str]) -> tuple[str | None, int]:
    """(kind, index of the first word after the command name) for a simple
    command that is plain `grep` or `rg`, else (None, 0). The command word
    must be the bare tool name or sit in a standard system directory (a
    `./grep` or `/tmp/grep` is some other program); `egrep`, `fgrep` and
    `git grep` are not handled and are judged as written."""
    index = _command_index(words)
    if index is None or not _bare_prefixes_only(words, index):
        return None, 0
    word = words[index]
    name = _basename(word)
    if word != name and not any(word == d + name for d in _SEARCH_DIRECTORIES):
        return None, 0
    if name in ("grep", "rg"):
        return name, index + 1
    return None, 0


def _search_pattern_word_indexes(words: list[str], kind: str, start: int) -> list[int]:
    """Indexes into *words* of the search PATTERN (the first positional word).
    Empty whenever an option outside `_SEARCH_FLAGS` appears anywhere on the
    line (options may follow positionals), so nothing here has to know the
    arity of any option."""
    short_flags, long_flags = _SEARCH_FLAGS[kind]
    positionals: list[int] = []
    index, n = start, len(words)
    while index < n:
        word = words[index]
        if word == "--":
            positionals.extend(range(index + 1, n))
            break
        if word.startswith("--"):
            if word not in long_flags:
                return []
        elif word.startswith("-") and word != "-":
            if not all(flag in short_flags for flag in word[1:]):
                return []
        else:
            positionals.append(index)
        index += 1
    return positionals[:1]


def _mask_search_patterns(command: str) -> str:
    """*command* with the literal pattern words of every recognised search
    command replaced by an inert placeholder. Returns *command* unchanged when
    it cannot be lexed, when anything could change what the word `grep` runs or
    what the lexer sees as a command (heredocs, functions, aliases, PATH), or
    when nothing qualifies. Never raises: a failure here must leave the
    command judged as it was written."""
    try:
        return _mask_search_patterns_unchecked(command)
    except Exception:  # noqa: BLE001 — fall back to the unmasked command
        return command


def _masking_is_safe_for(command: str, tokens: list) -> bool:
    """The positive precondition for masking ANY pattern in *command*.

    The pattern of a search can reach a reader (as `-o` output, or as a
    matching line) and the lexer reads some constructs differently from the
    shell, so masking is allowed only for a command made of plain commands
    joined by `;`, `&&`, `||`, newlines and `|`: no grouping, subshell,
    compound keyword, function, alias, `&`, heredoc, process substitution,
    coprocess or `exec`-style redirect; output redirected only to /dev/null
    or duplicated onto fd 1/2; no assignment that changes command lookup; and
    no command word that could redefine the search tool. Anything else keeps
    the command judged as written."""
    if re.search(r"(?<!<)<<(?!<)", command.replace("\\\n", "")):
        return False  # a heredoc, however it is spelled
    previous_op = None
    for index, (kind, text) in enumerate(tokens):
        if kind == "op":
            if text in _MASKING_PLAIN_OPERATORS:
                if text == "<" and previous_op == "<":
                    return False  # `<` `<` split by a line continuation
            elif text in (">", ">>", ">&"):
                operand = tokens[index + 1][1] if index + 1 < len(tokens) else ""
                harmless = (text in (">", ">>") and operand == "/dev/null") or (
                    text == ">&" and operand in ("1", "2")
                )
                if not harmless:
                    return False
            else:
                return False
            previous_op = text
            continue
        previous_op = None
        if _SHADOWING_ASSIGNMENT_RE.match(text):
            return False
    for words, _redirects in _simple_commands(command):
        if words and words[0] in _COMPOUND_WORDS:
            return False  # a keyword is only one in command position
        position = _command_index(words)
        prefix = words if position is None else words[:position]
        if any(_ASSIGNMENT_WORD_RE.match(word) for word in prefix):
            return False  # any assignment before a command, searches included
        if position is None:
            continue
        head = words[position]
        if _basename(head) in _SHADOWING_COMMANDS or _SHELL_EXPANSION_RE.search(head):
            return False
    return True


def _mask_search_patterns_unchecked(command: str) -> str:
    spans: list[tuple[int, int]] = []
    try:
        tokens = _lex(command, spans)
    except ValueError:
        return command
    if not _masking_is_safe_for(command, tokens):
        return command
    # Group word tokens into simple commands, as _simple_commands does (a
    # redirection's operand is not a command word), remembering the operator
    # that ended each group.
    groups: list[dict] = []
    current: dict = {"idx": [], "closer": ""}
    index = 0
    while index < len(tokens):
        kind, text = tokens[index]
        if kind == "word":
            current["idx"].append(index)
        elif text in _CONTROL_OPERATORS:
            if current["idx"]:
                current["closer"] = text
                groups.append(current)
            current = {"idx": [], "closer": ""}
        elif index + 1 < len(tokens) and tokens[index + 1][0] == "word":
            index += 1  # skip the redirection operand
        index += 1
    if current["idx"]:
        groups.append(current)

    replacements: list[tuple[int, int]] = []
    for position, group in enumerate(groups):
        words = [tokens[t][1] for t in group["idx"]]
        kind, start = _search_command_kind(words)
        if kind is None:
            continue
        # The pattern can be this command's OUTPUT, so it is released only
        # when every later stage of its pipeline is a plain line filter.
        if not _pipeline_ends_in_filters(groups, tokens, position):
            continue
        for word_index in _search_pattern_word_indexes(words, kind, start):
            begin, end = spans[group["idx"][word_index]]
            if _raw_word_is_literal(command[begin:end]):
                replacements.append((begin, end))
    if not replacements:
        return command
    masked = command
    for begin, end in sorted(set(replacements), reverse=True):
        masked = masked[:begin] + _MASKED_PATTERN + masked[end:]
    return masked


def _pipeline_ends_in_filters(groups: list[dict], tokens: list, position: int) -> bool:
    """True when the group at *position* is the last stage of its pipeline, or
    every later stage is a plain line filter (`_is_plain_filter_stage`)."""
    while groups[position]["closer"] == "|":
        position += 1
        if position >= len(groups):
            return False
        if not _is_plain_filter_stage([tokens[t][1] for t in groups[position]["idx"]]):
            return False
    return True


def check_bash(command: str, cwd: str | None = None):
    if not command or not isinstance(command, str):
        return None
    command = _mask_search_patterns(command)
    # Every operand check below resolves a relative path against the payload
    # directory, the hook's own, and each literal `cd` target in the command,
    # so a reader cannot reach a credential by naming it relative to a
    # directory this process does not run in.
    try:
        with _judging_from(_possible_directories(command, cwd)):
            return _check_bash(command, cwd)
    except _InspectionLimitExceeded:
        return _COMPLEX_OPERAND


def _check_bash(command: str, cwd: str | None):

    hit = _decoded_inline_credential_hit(command)
    if hit:
        return hit

    # Checked FIRST and against the WHOLE command text: a remote-exec
    # wrapper's carried command is almost always one quoted string
    # (`fly ssh console -C "env"`), so nothing here depends on segment
    # splitting or on a local `source` ever having happened — the exposure
    # is the REMOTE process's own environment, unrelated to this shell's.
    hit = _remote_shell_env_dump_hit(command)
    if hit:
        return hit

    sourced_a_credential = _command_sources_credential(command)

    hit = _redirected_stdin_loop_hit(command)
    if hit:
        return hit

    hit = _interpreter_stdin_credential_hit(command)
    if hit:
        return hit

    hit = _token_interpreter_stdin_hit(command)
    if hit:
        return hit

    hit = _territory_search_hit(command, cwd)
    if hit:
        return hit

    # No text-bearing exemption at the CHAIN level: `echo <path> | xargs
    # cat` legitimately starts with `echo`, which is the same leader this
    # hook otherwise treats as "just carrying text" for a lone segment —
    # but here it is the first stage of a pipe that hands the path to a
    # real reader. A chain is only exempt if it is not actually piping
    # anywhere (a single stage, handled separately below).
    joined = _join_line_continuations(command)
    for chain in (c for c in (s.strip() for s in _CHAIN_SPLIT.split(joined)) if c):
        hit = _chain_touches_credential_via_pipe(chain)
        if hit:
            return hit

    # Each simple command as the shell decodes it (including bodies of
    # `sh -c` and `eval`), so quoting and escaping inside a command word or an
    # operand cannot hide a reader or a credential path from the checks below.
    for words, redirects in _parsed_commands(command):
        if not words:
            continue
        rebuilt = " ".join(
            [shlex.quote(w) for w in words]
            + [f"{op} {shlex.quote(operand)}" for op, operand in redirects if operand]
        )
        if _is_text_bearing(rebuilt):
            continue
        hit = _segment_touches_credential(rebuilt)
        if hit:
            return hit

    for segment in _split_segments(command):
        normalized = " ".join(segment.split())
        if not normalized:
            continue
        if _is_text_bearing(normalized):
            continue

        hit = _ambient_process_or_service_hit(normalized)
        if hit:
            return hit

        hit = _segment_touches_credential(normalized)
        if hit:
            return hit

        # env/printenv/bare-set/declare-p/export-p/typeset-p dump, OR a
        # direct echo/printf/here-string print of a SPECIFIC variable, AFTER
        # a credential source anywhere in this command. Sourcing alone
        # (`set -a; source f; set +a`) prints nothing — only a dump or a
        # print command makes the values reach context. Running a PROGRAM
        # that consumes the sourced variables (`source f; python3 script.py`,
        # the sanctioned idiom) does not match `_VAR_PRINT_RE` at all, since
        # that pattern requires echo/printf/cat<<< specifically — a plain
        # program invocation with no such leader is unaffected.
        if sourced_a_credential and (
            _ENV_DUMP_RE.search(normalized)
            or _BARE_SET_DUMP_RE.search(normalized)
            or _DECLARE_DUMP_RE.search(normalized)
            or _VAR_PRINT_RE.search(normalized)
        ):
            return "environment dump after sourcing a credential file"

        # Shell tracing anywhere in a command that sources a credential
        # file prints the expanded assignments and commands, which is the
        # same disclosure as an environment dump. Checked in every segment
        # because `set -x` and `source` are usually separate statements.
        if sourced_a_credential and _enables_xtrace(normalized):
            return "shell tracing in a command that sources a credential file"

        # An interpreter's inline program (`-c`/`-e`) that itself NAMES a
        # credential path is refused outright, regardless of what the
        # program text does with it — this hook cannot parse arbitrary
        # Python/Perl/Ruby/JS to tell a safe access from a dump, and an
        # inline program that mentions the path at all is already the
        # hazard: it is reading that specific file on purpose. Live bypass
        # found in security review (ateles#1302 round 1): `python3 -c
        # "print(open('f.env').read())"` matched no dump-command regex
        # because the actual read happens inside the interpreter, not as a
        # shell word this hook's other checks scan for.
        hit = _interpreter_inline_credential_hit(normalized)
        if hit:
            return hit
    return None


# ---------------------------------------------------------------------------
# Read tool
# ---------------------------------------------------------------------------


def check_read(tool_input: dict, cwd: str | None = None):
    path = tool_input.get("file_path") or tool_input.get("path")
    if not isinstance(path, str):
        return None
    with _judging_from(_initial_directories(cwd)):
        if is_credential_path(path):
            return path
    return None


# ---------------------------------------------------------------------------
# Grep tool — refuse only the modes that print matched TEXT.
# ---------------------------------------------------------------------------


def _glob_alternatives(glob: str, *, budget=None, depth=0):
    """Yield *glob* with one level of ``{a,b}`` alternation expanded, so
    ``{.env,notes.txt}`` is judged as ``.env`` and ``notes.txt``."""
    budget = budget if budget is not None else _OperandBudget()
    budget.take(glob)
    if depth > _MAX_BRACE_DEPTH:
        raise _InspectionLimitExceeded
    match = re.search(r"\{([^{}]*)\}", glob)
    if not match:
        yield glob
        return
    for option in match.group(1).split(","):
        yield from _glob_alternatives(
            glob[: match.start()] + option + glob[match.end() :],
            budget=budget, depth=depth + 1,
        )


def check_grep(tool_input: dict, cwd: str | None = None):
    try:
        with _judging_from(_initial_directories(cwd)):
            return _check_grep(tool_input, cwd)
    except _InspectionLimitExceeded:
        return _COMPLEX_OPERAND


def _check_grep(tool_input: dict, cwd: str | None):
    path = tool_input.get("path")
    glob = tool_input.get("glob")
    output_mode = tool_input.get("output_mode") or "files_with_matches"
    if output_mode in ("files_with_matches", "count"):
        return None  # names or counts only — no content

    # Content mode from here on (and any unexpected mode, refused
    # conservatively rather than guessed at). -A/-B/-C context or multiline
    # widen the printed span but the base case is already unsafe.
    root = path if isinstance(path, str) and path else (cwd or os.getcwd())
    if isinstance(glob, str):
        for alternative in _glob_alternatives(glob):
            if is_credential_path(alternative):
                return glob
            # A glob is relative to the search root, so judge it there too.
            if not alternative.startswith(("/", "~")) and is_credential_path(
                os.path.join(_normalize_path(root), alternative)
            ):
                return glob
    # No path means the search starts at the working directory.
    if is_credential_territory(root):
        return root
    return None


# ---------------------------------------------------------------------------
# Glob tool — returns file NAMES only, never content, so it is not a content
# leak by construction. Nothing to refuse; kept as an explicit no-op so the
# PreToolUse matcher can legitimately include Glob without this file lying
# about what it checks.
# ---------------------------------------------------------------------------


def check_glob(tool_input: dict):  # noqa: ARG001 — intentionally unused
    return None


def main() -> int:
    payload = read_hook_input()
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input") or {}
    if tool == "exec" and isinstance(tool_input, str):
        tool_input = {"code": tool_input}
    if not isinstance(tool_input, dict):
        return 0

    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None

    if tool in {"Bash", "exec_command", "shell", "shell_command", "local_shell", "exec"}:
        # Codex code mode carries JavaScript that can call a shell tool. Its
        # literal source is useful to this accidental-read tripwire, though
        # computed paths in arbitrary JavaScript remain outside its scope.
        command = _shell_command_text(tool, tool_input)
        hit = check_bash(command, cwd=cwd)
        if hit:
            if hit == _COMPLEX_OPERAND:
                return deny(_COMPLEX_OPERAND_REASON)
            shown = _describe_hit(hit)
            log(f"blocking {tool} read of credential content: {shown}")
            return deny(_safe_alternative(shown, tool="Bash"))
        return 0

    if tool in {"Read", "read_file", "view_image"}:
        hit = check_read(tool_input, cwd=cwd)
        if hit:
            shown = _describe_hit(hit)
            log(f"blocking Read of credential file: {shown}")
            return deny(_safe_alternative(shown, tool="Read"))
        return 0

    if tool == "Grep":
        hit = check_grep(tool_input, cwd=cwd)
        if hit:
            if hit == _COMPLEX_OPERAND:
                return deny(_COMPLEX_OPERAND_REASON)
            shown = _describe_hit(hit)
            log(f"blocking Grep content-mode read of credential file: {shown}")
            return deny(_safe_alternative(shown, tool="Grep"))
        return 0

    if tool == "Glob":
        check_glob(tool_input)
        return 0

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 — fail open, never break a session
        log(f"internal error, failing open: {type(exc).__name__}")
        sys.exit(0)
