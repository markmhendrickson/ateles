# Agent Execution Runbook

## Purpose

Operate the agent platform safely and reliably in a local-first deployment with cloud standby failover.

## Scope

This runbook covers:

- provisioning and startup
- daily operations
- health monitoring
- incident response
- failover and failback
- backup and recovery checks

## Service Inventory

- `agent-core`: scheduler, orchestrator, policy checks
- `worker-browser`: browser automation tasks
- `worker-email`: email connector tasks
- `worker-calendar`: calendar connector tasks
- `worker-generic`: long-tail integrations
- `truth-layer`: system of record
- `cache`: low-latency reads
- `observability`: logs/metrics/alerts pipeline
- `sync-agent`: local-cloud state sync

## Runtime Assumptions

- Primary host is always-on local Mac
- Cloud standby exists and is deployable at any time
- Services run with isolated identities and scoped credentials
- No secrets stored in source control

## Local Control Scripts

Use the repo-managed scripts under:

- `execution/scripts/agent_execution/agent_stack.sh`
- `execution/scripts/agent_execution/run_service.sh`
- `execution/scripts/agent_execution/com_openclaw_agent_core.plist`
- `execution/scripts/agent_execution/com_openclaw_agent_workers.plist`
- `execution/scripts/agent_execution/env_agent_example`
- `execution/scripts/agent_execution/watchdog_health.sh`
- `execution/scripts/agent_execution/com_openclaw_agent_watchdog.plist`

One-time setup:

1. Prepare env file:
   - copy `execution/scripts/agent_execution/env_agent_example` to `execution/scripts/agent_execution/.env.agent`
   - fill `OPENCLAW_AGENT_CORE_CMD`
   - set `OPENCLAW_AGENT_WORKERS_CMD` only if you run a separate long-lived worker process
2. Make scripts executable:
   - `chmod +x execution/scripts/agent_execution/agent_stack.sh execution/scripts/agent_execution/run_service.sh execution/scripts/agent_execution/watchdog_health.sh`
3. Create logs directory:
   - `mkdir -p tmp/agent_logs`

OpenClaw Docker prerequisites (used by default command template):

1. Clone OpenClaw:
   - `git clone https://github.com/openclaw/openclaw.git /Users/markmhendrickson/repos/openclaw`
2. Create OpenClaw runtime dirs:
   - `mkdir -p /Users/markmhendrickson/.openclaw /Users/markmhendrickson/.openclaw/workspace`
3. Create `/Users/markmhendrickson/repos/openclaw/.env` with:
   - `OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:latest`
   - `OPENCLAW_GATEWAY_TOKEN=<random-hex-token>`
   - `OPENCLAW_CONFIG_DIR=/Users/markmhendrickson/.openclaw`
   - `OPENCLAW_WORKSPACE_DIR=/Users/markmhendrickson/.openclaw/workspace`
   - `OPENCLAW_GATEWAY_BIND=lan`
   - **LLM keys (required for Chat/agents):** `ANTHROPIC_API_KEY=<key>` if your default model uses Anthropic (e.g. `anthropic/claude-*`). Docker Compose passes this into the gateway (`docker-compose.yml` in the OpenClaw repo). Alternatively put the same line in `~/.openclaw/.env` for non-Docker or Node `loadDotEnv` fallback. Without it, Chat shows *No API key found for provider "anthropic"*.
4. Ensure minimal gateway config exists:
   - `/Users/markmhendrickson/.openclaw/openclaw.json`
   - set `gateway.mode=local`, `gateway.bind=lan`, and token auth enabled
5. **Control UI auth (two places):**
   - **Gateway config:** `gateway.auth.token` in `~/.openclaw/openclaw.json` must match `OPENCLAW_GATEWAY_TOKEN` in `openclaw/.env` (non-empty). Restart the gateway after editing (`docker compose restart openclaw-gateway` in the OpenClaw repo).
   - **Browser session (required for the UI):** The dashboard does **not** read that token automatically. Open **Control → Overview**, find **Access**, paste the **same** token into the **Token** field (placeholder `OPENCLAW_GATEWAY_TOKEN`), then click **Connect**. Settings persist in browser `localStorage` (`openclaw.control.settings.v1`). Until this is set, every page (including Config) can show `gateway token missing` and **Schema unavailable** even when the server config is correct.
   - Optional: a one-time `?token=...` query on the dashboard URL is applied and then stripped (see OpenClaw Control UI behavior); prefer Overview paste for routine use. CLI: `openclaw dashboard --no-open` may print a tokenized URL.

Persistent login startup (LaunchAgent):

1. Install plist:
   - `cp execution/scripts/agent_execution/com_openclaw_agent_core.plist ~/Library/LaunchAgents/com.openclaw.agent.core.plist`
2. Reload service:
   - `launchctl bootout "gui/${UID}/com.openclaw.agent.core" 2>/dev/null || true`
   - `launchctl bootstrap "gui/${UID}" ~/Library/LaunchAgents/com.openclaw.agent.core.plist`
   - `launchctl kickstart -k "gui/${UID}/com.openclaw.agent.core"`
3. Verify:
   - `launchctl print "gui/${UID}/com.openclaw.agent.core"`

### Health watchdog (optional)

Runs every 5 minutes (`StartInterval` 300) and on login (`RunAtLoad`). Checks the same URLs as smoke tests; appends successes to `tmp/agent_logs/watchdog.log` and failures to `tmp/agent_logs/watchdog.error.log`.

1. Set optional alert webhook in `execution/scripts/agent_execution/.env.agent`:
   - `OPENCLAW_WATCHDOG_WEBHOOK_URL` — Slack-compatible JSON webhook (body includes `text` and `source`)
2. Install:
   - `./execution/scripts/agent_execution/agent_stack.sh install_watchdog`
3. One-off test:
   - `./execution/scripts/agent_execution/agent_stack.sh watchdog_run`
4. Remove:
   - `./execution/scripts/agent_execution/agent_stack.sh uninstall_watchdog`

## 1) Preflight Checklist

Run before first launch and before major updates.

1. Verify host capacity
   - CPU load is stable
   - memory headroom is available
   - disk free space exceeds 20%
2. Verify credential validity
   - connector auth tokens valid
   - API keys present in secret source
3. Verify network reachability
   - outbound access to connector APIs
   - outbound access to model endpoints
4. Verify storage health
   - truth-layer writable
   - cache reachable
5. Verify cloud standby state
   - deployment healthy
   - last sync age under 5 minutes

Preflight command:

- `./execution/scripts/agent_execution/agent_stack.sh preflight`

## 2) Startup Procedure

1. Start stateful services first
   - truth-layer
   - cache
2. Start control plane
   - `agent-core`
3. Start workers in order
   - `worker-email`
   - `worker-calendar`
   - `worker-generic`
   - `worker-browser` (last, highest risk surface)
4. Start observability and sync services
   - `observability`
   - `sync-agent`
5. Run smoke tests
   - enqueue one test job per connector type
   - verify end-to-end persistence and completion

Startup commands:

1. `./execution/scripts/agent_execution/agent_stack.sh start`
2. `./execution/scripts/agent_execution/agent_stack.sh status`
3. `./execution/scripts/agent_execution/agent_stack.sh smoke`

## 3) Daily Operations

### Health Signals

- queue depth trend
- worker success/failure rate
- p95 job latency
- auth error rates per connector
- sync lag between local and cloud

Daily command set:

- status: `./execution/scripts/agent_execution/agent_stack.sh status`
- recent logs: `./execution/scripts/agent_execution/agent_stack.sh logs 150`
- smoke: `./execution/scripts/agent_execution/agent_stack.sh smoke`

### Operational Thresholds

- queue depth > 3x baseline for 15 minutes: investigate
- failure rate > 5% for 10 minutes: incident
- sync lag > 10 minutes: degrade mode and repair sync
- repeated auth failures: rotate credentials and re-auth

### Routine Cadence

- every morning:
  - review overnight failures
  - confirm sync lag and backup status
- weekly:
  - rotate high-sensitivity credentials
  - patch dependencies and restart during low traffic
- monthly:
  - run failover drill and recovery validation

## 4) Incident Playbooks

### A. Worker Crash Loop

1. Isolate failing worker (do not restart all services).
2. Pause new tasks for that worker queue.
3. Inspect recent logs and last successful job.
4. Roll back most recent config/dependency change.
5. Restart worker and process canary jobs.
6. Resume queue if canary jobs pass.

Immediate commands:

- inspect logs: `./execution/scripts/agent_execution/agent_stack.sh logs 300`
- restart stack safely: `./execution/scripts/agent_execution/agent_stack.sh restart`

### B. Connector Authentication Failure

1. Confirm scope and token expiry.
2. Rotate or refresh connector credentials.
3. Re-run connector-specific smoke test.
4. Re-enable queue consumption.
5. Document root cause and expiry timeline.

After re-auth:

- `./execution/scripts/agent_execution/agent_stack.sh smoke`

### C. Truth-Layer Write Failures

1. Enter controlled degraded mode (stop noncritical writes).
2. Validate storage connectivity and permissions.
3. Check for schema/data contract regressions.
4. Restore write path and replay queued idempotent writes.
5. Verify no data gaps from replay window.

Validation command:

- `./execution/scripts/agent_execution/agent_stack.sh smoke`

### D. Local Host Resource Saturation

1. Reduce worker concurrency.
2. Pause noncritical batch jobs.
3. Offload heavy workloads to cloud workers.
4. If saturation persists, trigger planned failover.

Failover command:

- `./execution/scripts/agent_execution/agent_stack.sh failover_to_cloud`

## 5) Failover Procedure (Local -> Cloud)

Trigger when any of:

- local health checks fail for 10 continuous minutes
- repeated unrecoverable worker failures
- host maintenance/reboot window

Steps:

1. Freeze new local queue intake.
2. Confirm final state sync checkpoint.
3. Promote cloud standby control plane.
4. Start cloud workers in standard order.
5. Run canary jobs (browser, email, calendar).
6. Switch traffic/routing to cloud endpoint.
7. Announce degraded/local-offline state in ops channel.

Runbook commands:

1. `./execution/scripts/agent_execution/agent_stack.sh failover_to_cloud`
2. `./execution/scripts/agent_execution/agent_stack.sh stop`

## 6) Failback Procedure (Cloud -> Local)

1. Stabilize local host and pass full preflight.
2. Sync cloud delta back to local truth layer.
3. Run local canary jobs and compare outputs.
4. Drain cloud queue to safe checkpoint.
5. Move routing back to local endpoint.
6. Keep cloud warm for 30-60 minutes.
7. Return cloud to standby.

Runbook commands:

1. `./execution/scripts/agent_execution/agent_stack.sh start`
2. `./execution/scripts/agent_execution/agent_stack.sh smoke`
3. `./execution/scripts/agent_execution/agent_stack.sh failback_to_local`

## 7) Backup and Recovery

### Backup Policy

- truth-layer snapshots every 15 minutes
- daily encrypted backup retention
- configuration and policy backups on each change

### Recovery Validation

- weekly restore test into isolated environment
- verify data integrity and replay consistency
- track restore duration against RTO

## 8) Security Operations

- run workers as non-admin identities
- enforce network egress allowlists
- separate browser worker from sensitive connectors
- rotate secrets and revoke stale tokens
- maintain immutable audit trail for sensitive actions

## 9) Change Management

For any production-impacting change:

1. create change record with rollback steps
2. deploy in low-traffic window
3. run connector smoke tests
4. monitor 30 minutes before declaring stable

## 10) Quick Triage Commands (Template)

Use these concrete commands:

- service status check: `./execution/scripts/agent_execution/agent_stack.sh status`
- recent logs: `./execution/scripts/agent_execution/agent_stack.sh logs 200`
- connector/truth health: `./execution/scripts/agent_execution/agent_stack.sh smoke`
- preflight verification: `./execution/scripts/agent_execution/agent_stack.sh preflight`
- controlled restart: `./execution/scripts/agent_execution/agent_stack.sh restart`

Keep command aliases in your ops shell profile so incident handling is repeatable and fast.

## Direct-task artifact completion

A harness exiting 0 is process success, not deliverable success. Until
ateles#1155 Apis wrote `status: done` on `result.ok` alone, plus a manufactured
`result` of `<skill> completed (trigger=<trigger>)` — so Cicada could exit 0
having written `[cicada] pull_request_link: BLOCKED — missing context`, or no
header at all, and the task went terminal claiming a completion Apis never
observed, in the one field a reader would check for the PR.

Apis direct-task completion and Anthus gate satisfaction now parse the **same**
header grammar, `[<role>] <artifact_kind>: <body>`, from the same declaration:
`lib/daemon_runtime/artifact_contract.py`. Anthus derives its
`GATE_SATISFACTION_RULES` from it and Apis looks up the dispatched role in it,
so the two cannot drift — a comment claiming parity is not parity (principle 9),
and `lib/daemon_runtime/test_artifact_contract_parity.py` binds it.

### Fail-closed order

Each step refuses before the next is attempted, so nothing external is called on
a body that has already failed a cheaper check.

1. Look up the contract for the dispatched role — a **miss** takes the legacy
   path unchanged (see below)
2. Parse the header — stdout is authoritative, stderr consulted only when
   stdout carries no match; the **last** match in the text wins. Parsing is
   linear-time (no `\s` gaps that span lines) and scans at most the last
   1,000,000 characters
3. Classify the body — `BLOCKED` / empty / valid
4. Check the body shape against this dispatch mode. Only a contract that
   **narrows** shapes refuses on shape: Cicada's direct dispatch accepts only a
   PR or commit ref. A contract that accepts `prose` accepts any body, because a
   docs note that links its PR is still a valid note. A bare `ENG_SPEC_SECTION`
   with nothing after it names no section and is refused as `empty_body`
5. Canonicalize the ref and resolve it out of process (`gh` via argv, never
   `shell=True`, never an HTTP URL probe) — only for contracts whose
   `resolver_policy` is `github_ref` (today, Cicada only). A full PR URL must
   name the **task's own repo**, and `dispatch_repo` must be a plain
   `owner/name` (validated before it reaches `gh` argv). A URL, bare `#N` or SHA
   on a task with no repo (or a malformed one), a URL for a different repo, and
   an abbreviated SHA cannot be checked as offered, so they are **BLOCKED**
   (`ref_unverifiable`), never FAILED. So is a **near miss**: a body that contains a
   GitHub link but is not exactly one PR URL (a wrapper sentence such as "Opened
   https://...", a `/files`, `#fragment` or `?query` suffix, an issue or commit
   link); the agent very likely opened something A commit must be a full 40-character SHA.
   The resolver answers **tri-state**: exists / absent (GitHub said not found) /
   unavailable (rate limit, 5xx, auth, timeout, `OSError`, any non-zero exit that
   is not a clear not-found), and an "unavailable" answer is retried once in-call
   (two attempts, a second apart) before the task is BLOCKED. A 404 is **not** a
   clear not-found: on the commit lookup it means the repository is missing or
   not visible to the token, which is byte-identical to a private repo, so it is
   unavailable; only a 422 "no commit found" or a GraphQL "could not resolve to a
   PullRequest" is absent. The PR number is bounded to 9 digits, and a parse error
   or any exception inside the gate is caught into a lane (`gate_error` -> BLOCKED)
   so a task is never left EXECUTING with no status The blocking `gh` call runs off the event loop (`asyncio.to_thread`) so the SSE loop keeps moving, and a 404 is not retried in-call (it cannot change on a second ask). Unavailable is **BLOCKED** (`ref_check_unavailable`),
   never FAILED, because FAILED is re-run automatically
   The stored header (and a retained BLOCKED body) is passed through the secret
   redactor first.
6. Write `result` (the agent's exact matched header line), **read it back**,
   **then** write `status: done`, **read that back**, and only then record the
   run as done and claim `job.finished` — `complete_task_with_result` fixes that
   order, because a task reading DONE with no artifact reference is terminal and
   silent about what finished it. A 2xx from `/correct` is not the evidence: an
   idempotency-key replay or a dropped field also returns 2xx. The result
   read-back must equal the header line exactly before DONE is written; the
   status read-back must read `done` while still carrying that result before the
   finished claim. A miss at any of the four steps is `record_not_saved` (BLOCKED, not retried), after one more read of the task that can turn a stale read-back into success. The reader is a required argument, so a caller cannot skip the
   check by omission.

### Known gap, deferred to #1355

`task_watchdog._reconcile_completed_task` still writes DONE through
`set_task_status` **without a read-back**. On a gated role that went through the
VERIFIED hold (run-session provenance), the watchdog's DONE write also rewrites
`result` from the interim value (header plus `run_session=…; provenance=…`)
rather than the bare header, and the completion path writes the bare header last,
so the `run_session` / provenance marker is overwritten on gated roles. Both are
tracked in ateles#1355; neither is fixed by the read-back described above, which
covers only the dispatcher's own completion.

Also tracked there: a two-failure residue. If the `result` write lands, the
`status` write is dropped, and the follow-up BLOCKED write also fails, the task
is left VERIFIED without a run_session marker, and the watchdog (which reconciles
VERIFIED tasks only through that marker) skips it forever.

### Which roles are opted in

The seeded `ARTIFACT_CONTRACTS` table opts in **15 roles**: Cicada plus **14
non-Cicada roles**. Twelve of the 14 are roster agents Apis can dispatch (Pavo,
Accipiter, Manucode, Waxwing, Phoenicurus, Buteo, Robin, Vanellus, Struthio,
Ciconia, Corvus, Regulus); the other two (`draft_lint_runner`,
`social_publisher`) are function-named producers Apis cannot dispatch. Every
non-Cicada contract accepts `prose` and has no resolver, so for those roles the
gate only requires the header and a non-empty, non-BLOCKED body. Before this
change those roles went DONE on process success alone; now a missing header
FAILS the task and pages the operator.

### Registry miss is the legacy path, deliberately

A role absent from `ARTIFACT_CONTRACTS` completes exactly as before, manufactured
result string included. Gating a role whose artifact nobody has declared would
fail every one of its dispatches — a dispatcher that refuses live work, which is
a larger outage than the false completions this closes. Adding a contract is
what opts a role in.

### Cause codes (`[ARTIFACT_GATE] <code> role=… kind=…`)

Apis task status compatibility: `todo` (case insensitive, with surrounding
whitespace ignored) is a not-started spelling of `pending`; it can enter the
normal routing and gate path, including the reconciliation sweep. `in_progress`
is recognized as parked work already in someone's hands. Apis leaves it as
filed on direct dispatch and excludes it from both sweeps; it is not an
`executing` run and has no watchdog lease or retry semantics. Other unknown
words, including `wip`, and explicit empty or whitespace-only status values
are held and reported as unrecognized. An absent status remains a new task.

Two task statuses, two very different consequences:

* **FAILED is re-run automatically.** `TaskWatchdog.classify("failed")` returns
  RETRY, so the stall watchdog re-dispatches the task with backoff (30s doubling,
  capped at 900s) up to `APIS_MAX_TASK_ATTEMPTS` attempts (default 3), then
  escalates. Every FAILED code below is therefore **auto-retried**, and its hint
  says so instead of telling the operator to re-dispatch.
* **BLOCKED is not the watchdog's job.** Nothing retries it; it waits for the
  operator. Use BLOCKED whenever a real deliverable may already exist, because
  re-running the agent could open a second PR.

Each reason has a grep-stable head (with the offered ref and the repo the task
expected where they apply), plain wording, the agent's own words on their own
line, then a `Next:` line. The wording lives in `CAUSE_HINTS` /
`CAUSE_NEXT_STEPS` in `lib/daemon_runtime/artifact_contract.py`, and a test binds
every code to both, and to its lane.

| Code | Status | Auto-retried? | Meaning | What to do |
|---|---|---|---|---|
| `missing_header` | FAILED | yes (watchdog) | Required header absent from both streams. The reason carries a secret-redacted 2KB tail of stdout | Nothing needed. If the work was actually done, record it first (command below) or the retry may duplicate it |
| `empty_body` | FAILED | yes | Header present, nothing after the colon (or a bare `ENG_SPEC_SECTION`) | Nothing needed; record the deliverable first if one exists |
| `wrong_body_for_dispatch` | FAILED | yes | The body answers a different question, e.g. prose or `ENG_SPEC_SECTION` on a generic Cicada direct-impl | Nothing needed; record the body by hand if it is the deliverable |
| `invalid_ref_shape` | FAILED | yes | The agent offered a reference on another host, or malformed text or shell metacharacters | Nothing needed; if a real PR/commit exists, record it first |
| `unresolvable_ref` | FAILED | yes | GitHub definitively answered that the PR/commit does not exist (a clear not-found, not a rate limit) | Nothing needed; record a real one first if it exists under another reference |
| `ref_unverifiable` | BLOCKED | **no** | The reference cannot be checked as offered. One hint per situation: the task has **no repo** or a **malformed** one; the URL names a **different repo**; the SHA is **abbreviated**; or the body is a **near miss** (a GitHub link that is not exactly one PR URL). A PR/commit may already exist | **Do not re-dispatch.** The alert prints a `gh` check (`gh pr view <n> --repo <owner/name>`). If the ref is a full PR URL the recording commands are printed; otherwise find the real PR/commit and record its full URL. A `repo` on the task (tracked in #1363) lets the gate check it |
| `ref_check_unavailable` | BLOCKED | **no** | GitHub could not be asked after one in-call retry (rate limit, 5xx, auth, timeout, network, or a 404 on the commit lookup). The ref is neither confirmed nor refuted | **Do not re-dispatch.** When GitHub is reachable, check the ref by hand (`Check it:` line), then record it and mark done (commands printed) |
| `record_not_saved` | BLOCKED | **no** | The deliverable was accepted, but the `result` or `status` write did not read back. The reason and alert carry the accepted ref and the step that failed. Wording differs for a PR role (the PR exists; a retry would open a second one) and a prose role (the text is in the alert; a retry would redo the work) | **Do not re-dispatch.** Record the deliverable and mark done (command below) |
| `gate_error` | BLOCKED | **no** | The gate itself raised while judging the deliverable (the error is in the `detail` field of the reason; the alert is headed `artifact gate ERROR`). Neither accepted nor judged wrong | **Do not re-dispatch.** Read the error and the dispatcher log for the task, then record or resolve the deliverable by hand |
| `blocked` | BLOCKED | **no** | The agent wrote `BLOCKED` in any of its separator forms (colon, dash, en/em dash, comma, full stop, parenthetical, or just a space) and its reason. **Not a gate failure**: the alert says the agent is asking for something. The words are redacted and capped at 800 chars | Give the agent what it says it needs, then reopen the task by setting its status back to `routed` (the alert prints the command); the stall watchdog re-dispatches a routed task after its stall window |

### Recording a deliverable by hand

Where there is a real value to record, the reason prints **three separate
copy-ready commands** (one per line, indented), never a prose sentence, with the
global `--api-only` flag. Without `--api-only` the Neotoma CLI defaults data
commands to the in-process LOCAL store, so the correction and the read-back would
both hit the wrong store and confirm falsely while the hosted task stays stuck.

```
neotoma --api-only corrections create --entity-id <task_id> --entity-type task \
    --field-name result --corrected-value '<the full ref or text>'
neotoma --api-only corrections create --entity-id <task_id> --entity-type task \
    --field-name status --corrected-value done
neotoma --api-only entities get <task_id>
```

The third command is the read-back: confirm `status` is `done` and `result` is
the value you recorded (a correction can silently no-op).

**Operator shell requirements (once, no values here):** `--api-only` talks to the
hosted instance, so the shell you run these in needs `NEOTOMA_BASE_URL` pointed at
it and a valid bearer token (`NEOTOMA_BEARER_TOKEN`) in the environment. Without
them the CLI either fails loudly or, without `--api-only`, would use the local store.

**What to record as `result`:** for the `ref_*` codes (`ref_unverifiable`,
`ref_check_unavailable`) the printed value is the **bare full reference** (a PR
URL), because that is all the gate could establish. For `record_not_saved` it is
the **exact header line** the system would have stored (`[role] kind: body`). Record
exactly what the command prints. Rules the alert follows:
a command is printed **only when the value is real** (a full PR URL, or the exact
header line the system would have stored), never a placeholder, so pasting it
unedited cannot record placeholder text; the value is **never truncated** (a
deliverable longer than 500 characters gets no command, and the alert says to copy
the full `[role] kind:` header line from the run's stdout); every argument is
shell-quoted so the printed line splits back into the same argv. FAILED codes
(auto-retried) print no command, because the value is not known yet: the words
point here. To reopen a BLOCKED task after satisfying an honest agent, the alert
prints one command that sets `status` to `routed`.

The operator alert is worded per situation so they never read alike:
`… ARTIFACT GATE FAILED … (task FAILED; the watchdog will retry it
automatically)`, `… reports it is BLOCKED … (not a gate failure)`,
`… deliverable HELD … (task BLOCKED, NOT retried; do not re-dispatch)`, and
`… deliverable ACCEPTED but the task record did NOT save …`. The dispatcher's job
log names each accurately (it does not log a persistence miss as an "artifact
gate" refusal).

Status writes for gate outcomes carry the attempt in their idempotency key
(`<trigger>-<attempt>`), because the watchdog re-dispatches with a constant
trigger and would otherwise replay attempt 1's key on attempts 2 and 3. **Known
limit (#1355):** nothing in the tree writes `snapshot["attempt"]` /
`attempt_count`, so today the attempt reads 0 and watchdog retries 2 and 3 still
share `watchdog_retry-0`; the key change is correct and inert until the watchdog
supplies a real attempt number. Before
writing BLOCKED for a persistence miss the dispatcher reads the task once more,
so a stale read-back never blocks (or overwrites) a task that is truly DONE.

**Choice, stated:** definitive `unresolvable_ref` stays FAILED (GitHub says
nothing is there, so a retry cannot duplicate anything). Everything where a real
PR/commit may exist but cannot be confirmed (no repo, a different repo, an
abbreviated SHA, GitHub unavailable, an unsaved record) is BLOCKED.

### Examples

Accepted:

- `[cicada] pull_request_link: https://github.com/markmhendrickson/ateles/pull/999`
  → `done`, with `result` set to that exact line
- `[cicada] pull_request_link: #999` with `dispatch_repo` on the snapshot →
  resolved against that repo
- `[cicada] pull_request_link: ENG_SPEC_SECTION …` → `done` **only** on an
  explicit `ordered_spec` / `eng_lens` dispatch

Refused:

- `[cicada] pull_request_link: BLOCKED — missing context` → `blocked`
- harness ok, stdout with no header → `failed`, `missing_header`
- `[cicada] pull_request_link: ENG_SPEC_SECTION …` on a generic direct-impl
  dispatch → `failed`, `wrong_body_for_dispatch`
- `[cicada] pull_request_link: https://evil.example/o/r/pull/1` → `failed`,
  `invalid_ref_shape`, and the resolver is never called
- `[cicada] pull_request_link: https://github.com/<other-org>/<other-repo>/pull/7`
  on a task with no `repo` → `blocked`, `ref_unverifiable` (nothing to check the
  URL against; the PR may exist), resolver never called, **not** retried
- a real PR when `gh` is rate limited → `blocked`, `ref_check_unavailable`, not
  retried

`dispatch_repo` is read from the task snapshot, first present of `repo`,
`dispatch_repo`, `github_repo`, `repository`; `dispatch_mode` from
`dispatch_mode`, `spawn_mode`, or an `ordered_spec` / `eng_lens` tag.

See also: `docs/smoke_test_runbook.md`, `docs/agents/cicada.md`,
`.claude/skills/cicada/SKILL.md`.

## Escalation Matrix

- Sev 1 (full outage): immediate failover and live incident channel
- Sev 2 (partial connector outage): isolate connector and continue core operations
- Sev 3 (degradation): schedule remediation, keep service live

## Definition of Done for Operational Readiness

- all services pass startup smoke tests
- monitoring and alerts are active
- failover drill completed successfully
- restore drill completed successfully
- on-call notes updated with current known risks
