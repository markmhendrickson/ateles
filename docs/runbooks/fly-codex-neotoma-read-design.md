# Fly Codex jobs with Neotoma reads: sandbox design check

**Decision: command construction is feasible; runtime confinement is not yet
proved.** This note does not authorize a role or change admission. The current
`cloud_neotoma_tools_allowed` rule still excludes Codex.

## Proposed command

For a named, default-off read role, build `codex exec` with `--sandbox
workspace-write`, `--ignore-user-config`, and these `-c` overrides:

```text
approval_policy="never"
sandbox_workspace_write.network_access=false
sandbox_workspace_write.writable_roots=[]
sandbox_workspace_write.exclude_slash_tmp=true
sandbox_workspace_write.exclude_tmpdir_env_var=true
```

Set `--cd` to the job's private checkout. Do not pass `--add-dir`; in particular,
do not use `with_workspace`, which grants the checkout's `.git` and the PR text
directory for delivery jobs. No delivery contract can be attached to this read
class. The explicit `network_access=false` constrains model-generated shell
commands; the two exclusion flags remove Codex's usual writable temporary
roots. An empty `writable_roots` avoids extra paths, but the workspace itself
remains writable. `approval_policy="never"` prevents an interactive escalation.
Codex's `read-only` sandbox denies shell writes entirely and could be used for
a job that does not need to write even in its checkout.

The dormant `codex_confined_read` command option constructs this profile. Its
test composes the command with Fly's `runner_argv` proxy overrides and checks
that even hostile tool names stay values inside the MCP tool list, not Codex
flags. It also checks that a request for network or an outer sandbox is refused.
This is an argv test, not a Linux sandbox enforcement test. The installed CLI's
`codex sandbox` could not run inside this job's already restricted container;
it failed before executing a command. Before any role is enabled, run an
integration test in the actual Fly image that allows one write in the checkout
and refuses a write to sibling, `/tmp`, and `$TMPDIR` paths, plus a direct
non-loopback connection. Fail closed if that test cannot create the sandbox.

## Limits to challenge in the security lens

- The Codex sandbox covers model-generated shell commands, not the Codex
  process, its model connection, or runner-side clone, result, and delivery
  actions. It is not a machine-level no-network boundary.
- Shell escapes, kernel or sandbox implementation defects, symlinks, and
  inherited file descriptors need an actual Fly image test. An argv assertion
  alone cannot prove those properties.
- Allowed MCP tools can send data through their arguments or results even
  when shell network is denied. Read-only tool grants must be validated by the
  proxy and Neotoma; the CLI's tool list is not an exfiltration boundary.
- The loopback signing proxy is a trusted networked component outside the
  shell sandbox. Its routing, authorization, read-only allowlist, and failure
  behavior require separate review. A shell network ban must not be mistaken
  for proxy isolation.
- Project configuration, role prompts, and tool output are untrusted. The
  `--ignore-user-config` flag removes one ambient config source; other Codex
  config and tool surfaces need confirmation in the Fly image.

Codex settings are documented in the [OpenAI configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference).
