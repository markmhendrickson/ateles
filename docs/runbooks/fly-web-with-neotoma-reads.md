# Fly jobs: Neotoma reads beside web search

Operator ruling, 2026-12-10: while a per-role read limit is built on the
Neotoma side, a cloud (Fly) job may hold Neotoma read tools and web search
together, as local runs already can. A role with a shell in any form still
gets no Neotoma tools on Fly.

## Switch

`APIS_FLY_CLOUD_WEB_NEOTOMA_READS=1` in the dispatcher's environment turns the
class on. Any other value, or none, leaves it off, which is the state in code
(`cloud_web_neotoma_reads_enabled` in `execution/daemons/apis/fly_runner.py`),
read at each job build; merging the code changes no job.

## Who qualifies

`cloud_web_neotoma_read_names` is default-deny. Every entry of the role's tool
list must be one of: bare `Read`, `Grep`, `Glob`, `LS`; bare `WebSearch` or
`WebFetch`; or `mcp__mcpsrv_neotoma__<name>` with `<name>` in the explicit
`CLOUD_NEOTOMA_READ_TOOLS` set (retrieve, list, describe and get tools only).
At least one web tool and one Neotoma read tool are required. Refused: a shell
in any form (including restricted `Bash(...)`, `BashOutput`, `KillShell`,
`Monitor`, `PowerShell`, `REPL`), `Task`, `Agent`, `Workflow`, `Skill`,
`Edit`, `Write`, `NotebookEdit`, `MultiEdit`, `TodoWrite`, any Neotoma write,
a wildcard, a scoped rule, an unknown name, and a missing, empty or malformed
list. It also needs Claude, a Neotoma grant for the role, the role's AAuth key
and the command's MCP slot; without any of them the job gets no Neotoma tools,
as before. A gate-owning (seated) run gets none.

## What the child gets

The command is `confined_web_claude_argv`: the confined command of
`confined_claude_argv` with `--tools` naming only the role's file-read and web
tools, `--allowed-tools` replaced by exactly the role's validated rules, the
shell, subagent, skill and file-writing tools denied by name, no user, project
or local settings, no skills, only the job's own MCP server, and the same
unreadable paths (`/proc`, `/data`, `/run/job`, the dot entries of its HOME).
Neotoma is reached through the runner's loopback signing proxy. The proxy
enforces the read list again, by tool name, outside the child's control.

## Keeping the key away from a child with network access

The role's signing key and the proxy's signing function live in the runner,
which runs as a separate user. The child never receives the key or a bearer;
a role's static token is never shipped for this class. The job files are
removed before the child starts and its path rules cover the key's locations.
The child has no shell and its only network tools are the CLI's web tools. The proxy admits only the
child's user and answers only the MCP route and one uploaded file's bytes by
id; a web fetch is a plain GET, which the MCP route refuses. This holds by
construction; it would not for a role with a shell, which stays refused.

## Risk that remains (accepted in the ruling)

- Data read from Neotoma can leave in the text of a search query or fetch URL,
  and a fetched page can steer what the model reads. The read list and the
  absence of writes bound what can be changed, not what can be read or sent.
  The server-side per-role read limit is the real control.
- The child's own Claude login credential is in its process environment. The
  path denials and the lack of a shell keep it out of reach; a flaw in those
  rules combined with web egress would be a leak that the no-network class
  does not have.
- Reads stay within the role's Neotoma grant; a broad grant is a broad exposure.
