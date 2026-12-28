# `.claude/hooks`

Repo-scoped Claude Code hooks, registered in `../settings.json`.

## `gh_identity_guard.py` (PreToolUse)

Checks Bash command text for `gh pr`, `gh issue`, and covered `gh api` writes.
It allows the short list of read actions and refuses covered writes when the login it would
use is the operator's, cannot be read, or cannot be compared with the default
operator profile. It also refuses when the same command changes which account or
settings `gh` uses (`gh auth switch`, `GH_CONFIG_DIR`, `GH_HOST`, `HOME`, `sudo`
and the like), because the check cannot follow that. An empty inline token is
refused, on release and `gh api` writes too. Covered API writes are REST calls
with a non-GET/HEAD method and a `pulls` or `issues` path segment, GraphQL
mutations, and calls whose address or GraphQL document cannot be read here and
could be such a write. REST writes to other paths, including repository labels,
topics, releases, and branch merges, are outside this identity check. Use a verified swarm token, for example
`GH_TOKEN="$(gh auth token --user <agent-login>)" <the same command>`.

The operator login comes from `APIS_OPERATOR_LOGIN` or a complete default
`operator_profile` read; a successful read is cached for 24 hours in hook
state. The hook stops mistakes, not a command built to get past it: it judges
command text only. It conservatively treats unknown API addresses and GraphQL
documents as writes. Direct HTTP, scripts that call `gh`, `gh` aliases and
extensions, wildcards, braces, sourced files, a host taken from the checkout's
remote, and commands on other machines are outside its scope. If the hook
itself fails, it refuses text that names `gh` and then `pr`,
`issue`, or `api`, and allows everything else.

## `ateles-session-start.sh` (SessionStart)

Makes **Ateles** — the T2 resident "primary operator interface" / orchestrator
of the Ateles swarm — the default agent for **every** session (CLI and web), not
just when `/ateles` is invoked manually or reached via Telegram.

On each SessionStart it reads `../skills/ateles/SKILL.md` (the canonical
definition, regenerated from Neotoma entity `ent_706f1432822b4a9d9d71c127`) and
prints it to stdout, which Claude Code appends to the session context. A short
directive ahead of the SOUL reinforces the two behaviors that matter most in an
interactive session:

1. **Delegate through the swarm** — route T3/T4 work to the owning agent rather
   than doing it inline.
2. **Neotoma first** — check for pending blockers before accepting new goals.

Because the hook reads the SKILL.md at runtime, it never drifts from the
Neotoma-sourced definition. If that file is missing the hook exits silently and
the session falls back to generic Claude Code.

To temporarily run a plain (non-Ateles) session, comment out the SessionStart
entry in `../settings.json` or rename this script.

## `sibling_repo_worktree_guard.py` (PreToolUse)

Blocks mutating a **sibling repo's shared main clone** — e.g. running `Edit`,
`Write`, `NotebookEdit`, or a git-mutating `Bash` command against
`~/repos/neotoma` when that path is a plain clone, not a dedicated worktree.
Motivated by a 2026-07-21 incident (see `ateles#246`): a stray `Write` plus
`git commit` landed on **another session's branch** in a shared clone, because
a prior `git checkout -b` had silently aborted on that session's uncommitted
changes.

**Fires on:** `PreToolUse`, matcher `Edit|Write|NotebookEdit|Bash`.

**Detection:** for the target path (or `Bash` cwd, honoring `-C`/`--git-dir`/a
leading `cd`), compares `git rev-parse --git-dir` against
`--git-common-dir` — equal means a main clone (shared); different means a
linked worktree (safe).

| Target | Operation | Result |
|---|---|---|
| Ateles repo itself | any | allow |
| Sibling repo, dedicated linked worktree | any | allow |
| Sibling repo, shared main clone | read-only git (`status`, `log`, `diff`, …) | allow |
| Sibling repo, shared main clone | `git worktree add` (the remedy), `git worktree remove` without `--force` (its counterpart) | allow |
| Sibling repo, shared main clone | mutating (`Edit`/`Write`/`NotebookEdit`, or git `commit`/`checkout -b`/`reset`/`merge`/`push`/…) | **deny** |

**Override:** prefix `ATELES_ALLOW_SHARED_REPO_WRITES=1` inline to that single
Bash invocation, for a deliberate, one-off case. The deny message always names
this variable. Hooks fire *before* the shell runs, so an inline `VAR=1 cmd`
prefix never reaches `os.environ` in the hook's own process — the prefix is
parsed out of the command string itself, following the gmail gate. An
exported/ambient value is deliberately ignored: one `export` would disarm the
guard for the rest of the session. The prefix is scoped to the segment it
prefixes and is re-typed per command. `Edit`/`Write`/`NotebookEdit` carry no
command text and so have no override — target a worktree path instead.

**Fail-open:** any internal error, missing `git`, or unparseable hook input
allows the call through (never blocks a session on the hook's own bug). The
git-state evaluation in `shared_main_clone_for()` — where `git` missing or any
other subprocess/path error would otherwise degrade to a silent allow — and
the top-level `main()` handler emit a non-blocking stderr notice via the
shared `log()` helper so the guard going blind is visible after the fact
rather than silent.

### Worked example — the original incident

```
$ git checkout -b my-fix        # cwd: ~/repos/neotoma (shared main clone)
```

is denied with:

```
Refused: this would mutate the SHARED main clone at /Users/you/repos/neotoma — another
session may be using it (this exact hazard landed a commit on another session's branch
on 2026-07-21, see ateles#246). Create a dedicated worktree first, then target that path:
  git worktree add ~/repos/neotoma-wt-<slug> origin/main
  cd ~/repos/neotoma-wt-<slug>
Do all edits/commits there. (Override one deliberate Bash command by prefixing it inline:
  ATELES_ALLOW_SHARED_REPO_WRITES=1 <the same command>
An exported variable is deliberately ignored, and a file edit carries no prefix — target a worktree path instead.)
```

The remedy:

```
$ git worktree add ~/repos/neotoma-wt-issue-246 origin/main
$ cd ~/repos/neotoma-wt-issue-246
$ git checkout -b my-fix        # now on a dedicated worktree — allowed
```

## `git_stash_guard.py` (PreToolUse)

Blocks every `git stash` operation that **mutates the stash stack**. The stack
lives in the *common* git dir (`.git/refs/stash` and its reflog), so the main
clone and all linked worktrees share one stack. With several Claude sessions
running concurrently against this repo, one session's `git stash` can be popped
by another — silently destroying uncommitted work in a worktree the popping
session never touched. Worktrees isolate files; they do not isolate the stash.

Motivated by two violations on 2026-09-05: two agents ran `git stash` despite an
explicit "never use git stash" instruction in their briefs. Both popped
immediately and nothing was lost, but the window was real. The instruction did
not hold, so the enforcement is mechanical.

**Fires on:** `PreToolUse`, matcher `Edit|Write|NotebookEdit|Bash` (acts only on
`Bash`).

| Subcommand | Result |
|---|---|
| bare `git stash` (implicit push), `push`, `save` | **deny** |
| `pop`, `apply`, `drop`, `clear`, `branch` | **deny** |
| `create`, `store` | **deny** |
| `list`, `show` | allow — read-only |

`list` and `show` are deliberately allowed: neither writes a ref or a reflog
entry, so neither can destroy another session's work, and blocking them would
break the recovery path (`git stash list --format='%H %gs'` is how you find an
entry left behind by a session that stashed before this hook existed). A guard
that blinds recovery makes the incident worse. `create` **is** blocked despite
not writing refs by default — it is the staging half of `store`, and feeding
`store` is its only normal use.

**Remedy named in the block message:** a temporary WIP commit, which is
per-worktree and invisible to other sessions.

```
git commit -am wip
# ... do the thing ...
git reset HEAD~1        # undo the WIP commit, keep the changes
```

**Evasion handling** (shared with `gmail_send_gate.py`): compound commands are
split on `&&`, `||`, `;`, `|`, `&`, and newlines and judged per segment;
backslash line continuations are folded first; `git -C`, `--git-dir`,
`--work-tree`, and `-c` may precede the subcommand; path-qualified binaries
(`/usr/bin/git`) match. Interpreters and heredoc readers are **not** exempt —
`python3 -c`, `node -e`, `sh -c`, and `cat` were live bypasses in an early
revision of the gmail gate. A second pattern catches the argv-list form
(`subprocess.run(['git','stash','pop'])`), where quoting rather than whitespace
separates the tokens; that was the one live bypass an adversarial pass found
against this hook's first revision.

Text-bearing leaders (`git commit -m`, `echo`, `printf`, `grep`, `rg`,
`gh pr create`) carry the pattern as prose and are skipped — but only for their
own segment, so a real invocation chained after one is still caught.

**Override:** prefix `ATELES_ALLOW_GIT_STASH=1` to that single invocation.
As with `sibling_repo_worktree_guard.py` and the gmail gate, this is parsed out
of the command string itself. Hooks fire *before* the shell runs, so an
inline `VAR=1 cmd` prefix never reaches `os.environ` in the hook's own process —
only an `export` would, and an export approves every stash for the rest of the
session. The inline prefix is scoped to the segment it prefixes and is re-typed
per command; an ambient/exported value is deliberately ignored.

**Fail-open:** any internal error or unparseable hook input allows the call
through, with a non-blocking stderr notice.

**Tests:** `test_git_stash_guard.py` — 85 cases covering every mutating
subcommand, the read-only carve-out, git-level path flags, compound chains,
interpreter and argv-list bypasses, wrapper/substitution/subshell forms,
text-bearing-leader exemptions, override scoping (including that an exported
value does not approve), and fail-open on malformed input. The suite pipes
synthetic JSON to the hook's stdin and never runs `git` — writing it does not
stash anything.

## `codex_turn_guard.py` (Codex only: SessionStart/compact, UserPromptSubmit, PreToolUse, Stop)

Stops three kinds of wasted Codex turns, measured on local rollouts 2026-10-22..27 (Neotoma tasks
`ent_cb8972677f5fe58c5934e6ed`, `ent_d61c8d051200f3805f61a688`). Installed at user scope by
`execution/scripts/install_codex_turn_guard.py`; not wired for Claude Code, which has no goals or heartbeats.

| Defect | Mechanism | Binds? |
|---|---|---|
| Re-answering the operator's last question after a compaction | `UserPromptSubmit` records the message, `Stop` marks it answered, `SessionStart` (`source=compact`) tells the model it was answered | Context only, on by default. Codex has no hook that can veto a reply, and `PostCompact` cannot inject context. The vendor-side fix is the real one. |
| Status-only goal-continuation turns | At a goal turn's first tool call, one watermark (operator message, local repository state, optional watch commands). A quiet previous turn plus an unchanged watermark inside a back-off window (5 min doubling to 1 h) means every tool call is denied, with the instruction on stderr | When enforced, for tool calls. Not for the first model sampling of the turn (Codex does not run `UserPromptSubmit` on goal turns: 0 of 349 observed) and not for how soon the next goal turn starts. **Ships in shadow.** |
| Idle scheduled heartbeats | `UserPromptSubmit` on a `<heartbeat>` prompt blocks it before the model runs, by the same watermark and back-off (10 min doubling to 1 h), keyed per automation id, only for an automation with a watch file | When enforced, if Codex honours `decision: block` on this event (schema-verified in 0.157.1, not run-verified end to end). **Ships in shadow.** |

**Modes**, per path (`answered`, `goal`, `heartbeat`): the `ATELES_CODEX_TURN_GUARD` environment variable
(`enforce`, `shadow`, `off`) wins, then `~/.codex/ateles/turn_guard/mode.json`, then the defaults (answered
enforce, goal shadow, heartbeat shadow). Shadow decides and logs but never denies or blocks. Every decision is
one line in `~/.codex/ateles/turn_guard/decisions.log` (time, thread, path, mode, decision, reason, next check);
read it before running `install_codex_turn_guard.py --enforce goal heartbeat`.

**Watermark inputs:** the hash of the last operator prompt, the repository `HEAD` and status of the turn's working
directory (read with `core.fsmonitor` off, no optional locks), and the output of read-only commands listed in
`~/.codex/ateles/turn_guard/goal_watch.json` (goal) or `.../heartbeats/<automation id>.json` (heartbeat). Examples:
`templates/codex/goal_watch.example.json`, `templates/codex/heartbeat_watch.example.json`. Without watch commands an
outside change is seen only when the back-off window lapses.

**Quiet turn:** it wrote nothing (a heuristic over tool names and command text; an unrecognised write counts as
quiet, which costs at most one back-off window), the watermark did not change during it, and its final message was
short (160 characters for a heartbeat, 2000 for a goal turn). On 639 local goal turns the classifier counted 38
(5%) as quiet-eligible; most local goal turns do real work. The shadow log gives the live rate.

**Fail-open.** Any error inside the script exits 0. A missing script is handled by the installed command
(`test -f <script> || exit 0; exec python3 <script>`), because Python itself exits 2 for a missing file and Codex
reads exit 2 as a block. A Stop gate that demands a report (#1374) must not be applied to a turn this guard ended:
`turn_ended_by_guard(session_id, turn_id)` in this module reports it. Subagent events are ignored. State is one
0600 JSON file per thread in `.claude/.session_state/`.

## `user_prompt_submit.py` (UserPromptSubmit)

Counts turns, and prints one `[held-notices] ...` line to model context when
daemons hold operator notices that are waiting undelivered (queue totals come from
`lib/notify/held_view.py`, loaded by file path). It prints only when the total
is non-zero and differs from the last total shown in the session, and the line
carries integers and regex-validated handler names only — never notice text,
which can embed attacker-influenced strings. An unreadable usage snapshot also
adds a fixed source label and repair command, derived from its keyed queue item
without copying its message into model context. Fail-open: any error prints
nothing and exits 0. Show the notices with `python3 lib/notify/held_view.py`;
clear them (after a backup) with `--clear`.
