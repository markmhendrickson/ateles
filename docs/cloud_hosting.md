# Cloud execution for the Ateles swarm

The current runner target is Fly. Apis can execute an eligible CLI job there
while keeping policy, provider selection and orchestration on its dispatcher
host. Moving a CLI job does not move the daemon fleet or make the dispatcher
independent of its current host.

The earlier VM + Tailscale recommendation and GitHub Actions routing for
Bucket C are superseded. The historical Bucket-A container utilities remain
in [`deploy/cloud/`](../deploy/cloud/README.md); they are not the Fly job image.
In particular, a runner must never use that directory's full-snapshot secret
materialization entrypoint.

## Implementation and activation are separate

| Surface | Implemented boundary |
|---|---|
| [Fly executor](../execution/daemons/apis/fly_runner.py) and [job entrypoint](../deploy/fly-runner/run_job.py) | Merged in [#1460](https://github.com/markmhendrickson/ateles/pull/1460). Supports explicitly forced Fly dispatch and vetted classes listed in `APIS_FLY_RUNNER_CLASSES`; an unset list opts in no classes. |
| Lens reviews (`lens_review:<lens>`) | Vetted for Fly and opted in per lens through `APIS_FLY_RUNNER_CLASSES`; nothing moves until a class is listed. Limits: the lens holds a read-only GitHub token and has no Neotoma tools on the run (a seated run ships no MCP server); it returns its review between `<<<DISPATCHER_REVIEW>>>` markers and the Mac posts it as the lens's own App when it has one (otherwise under the existing shared identity, like any fallback post), failing closed unless exactly one well-formed block came back; a lost or unknown run is a failed lens and is re-run by the bounded missing-lens sweep. The qa lens needs a writable worktree, so it stays on the Mac and is not listed. |
| [Repository delivery inside a job](../deploy/fly-runner/repo_delivery.py) | Merged in [#1473](https://github.com/markmhendrickson/ateles/pull/1473). A job with a delivery specification can clone, commit, push and open or update a PR. This alone does not route normal builder work to Fly. |
| Dispatcher routing for builder delivery | Merged in [#1475](https://github.com/markmhendrickson/ateles/pull/1475) (2026-10-20, `8656c9a2`). It adds the explicit `open_or_merge_pr` opt-in; merging it does not enable it, and this guide does not enable it. A delivery counts as verified only after the pull request is read back from GitHub and matches the runner's reported repository, base, branch and commit. |

The design starts at [#1456](https://github.com/markmhendrickson/ateles/issues/1456).
Later accepted rulings use a separate login per machine, stopped between
jobs, including Claude. Earlier per-job Claude and API-key recommendations
must not be treated as the current activation instructions.

A merge, an image build, a successful CLI process or an earlier pilot receipt
does not establish that an instance is deployed or that repository delivery
works. Retrieve its current `deployment_configuration` before any deployment.
It must bind the target, region, admitted source and image, command, credentials
by reference, budget, action gates and verification. Missing bindings remain
unknown; this generic guide cannot supply them.

## What runs where

- **Bucket A: daemon loop bodies.** Network-facing services can be hosted away
  from a device, but moving their SSE loops, state and webhook endpoints is a
  separate deployment. The retained VM scaffold is historical, not a current
  Fly daemon-fleet runbook. Preserve one consumer per daemon during a cutover.
- **Bucket B: device-bound work.** Screen, microphone, desktop control and local
  Google-session capabilities remain on the device that owns them. Moving a
  runner does not move those permissions or sessions.
- **Bucket C: CLI jobs.** Use the existing Fly executor and job image below.
  Each job receives its declared credentials and returns an attributed result.
  GitHub Actions still runs repository CI and its configured review workflow;
  it is not the replacement executor for these Fly jobs.

## Existing runner entrypoints

| File | Responsibility |
|---|---|
| [`deploy/fly-runner/Dockerfile`](../deploy/fly-runner/Dockerfile) | Pinned CLI/runtime image with a narrow build context, plus the repository's locked test environment (from `pyproject.toml` and `uv.lock` only) at `/opt/ateles-venv`, first on the job's `PATH`, so a builder with no network can run `python -m pytest`; no SOPS, age key, private secrets repository or daemon snapshot entrypoint. |
| [`deploy/fly-runner/fly.toml`](../deploy/fly-runner/fly.toml) | Generic image-build configuration with placeholder app and region, no public services or app-level secrets. |
| [`deploy/fly-runner/run_job.py`](../deploy/fly-runner/run_job.py) | Validates one job, prepares its constrained child, records the outcome and clears job material. |
| [`execution/daemons/apis/fly_runner.py`](../execution/daemons/apis/fly_runner.py) | Eligibility, Fly API lifecycle, login queues, budget ledger and result collection. |
| [`execution/daemons/apis/dispatch_role.py`](../execution/daemons/apis/dispatch_role.py) | Existing role-dispatch CLI, including `--runner fly`, `--provider` and `--repository`. |

An image build must use the runner Dockerfile and its adjacent
`Dockerfile.dockerignore`. After the instance binding and build authority are
verified, the existing build-only invocation can be parameterized from that
binding, from the repository root:

```bash
fly deploy \
  --app "${APIS_FLY_APP:?retrieve the instance binding}" \
  --primary-region "${APIS_FLY_REGION:?retrieve the instance binding}" \
  --config deploy/fly-runner/fly.toml \
  --dockerfile deploy/fly-runner/Dockerfile \
  --build-only --push \
  --image-label "${RUNNER_IMAGE_LABEL:?use the admitted source revision}" .
```

This builds and pushes an image; it does not deploy the dispatcher, update the
login machines or authorize running a job. Do not replace `--build-only` with
an ordinary `fly deploy`: the job lifecycle belongs to the existing Machines
API executor. The exact instance command and build arguments come from its
binding. Keep the dispatcher and runner implementation compatible; inspect the
actual machine image digest rather than inferring it from a tag or local HEAD.

### When a runner file changes

Files under `deploy/fly-runner/`, such as `run_job.py` and `repo_delivery.py`,
run inside the job image, not in the dispatcher. Merging a change to these
files does not change what jobs run. After the merge, use the build-only command
above to build and push a new image labelled with the merged commit's short SHA.
Update the dispatcher's configured image reference (`APIS_FLY_IMAGE` in the
instance binding), restart the dispatcher, and confirm that the running process
loaded the new reference. On the first job after the switch, verify that the
machine's image digest matches the pushed image and that the job's signed result
reflects the change.

Changes only to the dispatcher under `execution/daemons/apis/` need a dispatcher
restart, not an image rebuild.

Each job also states the job contract its launcher was built with
(`launch_contract` in `job.json`). The runner refuses a job that states an older
one or none, before it reads any credential: it exits 96 and records no result.
The launcher reports "no result recorded" (a delivery job shows an unknown
outcome, although nothing ran), and the refusal message is only in the machine's
log. Update the checkout that launched the job, restart any long-running process
started from it, and run it again. If a review launcher in an outdated checkout
suggests a local run instead, update the checkout first rather than running from
it.

When a launcher-side change must hold for every job, raise `LAUNCH_CONTRACT` and
`MIN_LAUNCH_CONTRACT` together, update the checkouts that launch jobs and restart
their long-running processes, then switch the image. This catches outdated
checkouts. It is not authentication: anyone who can start a machine can set the
field.

For an already admitted read-only pilot task, the existing dispatcher command
is:

```bash
uv run --python 3.13 --extra dev python execution/daemons/apis/dispatch_role.py \
  --role "${ROLE:?use the task's assigned role}" \
  --task-file "${TASK_FILE:?use the admitted task brief}" \
  --provider "${PROVIDER:?use an enabled provider}" \
  --runner fly --action-class carry_forward_check \
  --repository "${REPOSITORY:?use the admitted owner/repository}" --json
```

This is a real dispatch, not a dry-run or authentication check. It still needs
the role identity, provider login, result grants, budget and action gates.
Forcing the executor does not grant an otherwise ineligible role access.
Provider activation remains a separate setting and ruling: configuring a Claude
login does not reactivate Claude for automatic swarm work.

### Requiring one provider for a task

A PR-delivery task that Apis dispatches may carry the tag
`harness-provider:claude`, `harness-provider:codex` or
`harness-provider:cursor` (the existing `tags` field). A Claude pin also needs
exactly one `claude-reason:<text>` tag: non-empty text of at most 200 characters
without line breaks or control characters. Without it, or with malformed or
multiple reasons, Apis warns with the task id and runs unpinned. A valid pin
uses that provider only: first dispatch, watchdog retry, deferred or reconciled
dispatch, release of an approved checkpoint, the Fly job and the local run when
Fly declines it. The pin only narrows the router's choice. The provider must be
enabled and pass the same binary, cooling, usage, headroom and Fly checks;
otherwise the run is refused with the reason and nothing fails over. A near
miss (other spelling, case or value), two different pins, or a pin on a task
that is not a PR delivery refuses the dispatch. Checkpoint, action and approval
gates are unchanged, and changing the tags of a held task still requires fresh
approval. Tags are read from the task only on this path: `dispatch_role.py`
takes `--provider`, and the issue and pull-request pipelines ignore task tags.

An unjustified Claude pin is ignored; the task is selected by the configured
provider rotation (which may still include Claude).

## Planning another login machine

From a dispatcher checkout with its existing `APIS_FLY_*` settings loaded, run:

```bash
python execution/scripts/fly_add_login_machine.py plan --provider claude
python execution/scripts/fly_add_login_machine.py plan --provider codex
python execution/scripts/fly_add_login_machine.py plan --provider cursor
```

The helper reads the configured machine IDs, all current Fly machines and
volumes, and each machine's detail. It refuses an incomplete or unexpected
answer, or a source login volume whose attachment owner is not the source
machine or which is mounted by another machine. It makes only
Fly GET requests and prints no token. It creates no resource, changes no
machine or ledger, and does not check or reserve budget capacity.

Review the printed app, source image, region, machine and volume commands.
Check the monthly cap and daily machine cap against all current resources,
including an unconfigured new volume. `monthly_storage_usd()` counts only the
configured login machines, so a new machine is not counted by admission or the
monthly cap until its ID is added to `APIS_FLY_CLAUDE_MACHINE_IDS`.
The operator then runs the printed commands in order, enters each new ID at
the prompt, signs in on the new machine using the hidden token prompt, checks
`claude auth status`, stops the machine and confirms its stopped state. If a
command fails or the resulting state is uncertain, inspect Fly privately and
do not continue to the next step. Do not copy the existing login volume.

Keep the new machine out of use until it is signed in, then add its ID to the
plural setting before using it and confirm admission includes its storage.
Setting the single and plural settings together is an error, so move an
existing single `APIS_FLY_CLAUDE_MACHINE_ID` into the plural list and unset it.
The operator owns the creation and sign-in steps; this helper does not
perform them.

For Codex and Cursor, the printed plan uses the existing provider machine's
image, region, CPU and memory, and the size and encryption setting of its
volume. It refuses to plan without an existing provider machine. The operator
signs in on the new machine, checks only login file names and their count,
stops it, adds the printed plural setting line to the dispatcher settings file,
and restarts the dispatcher. The helper does none of these actions.

## Provider login and job credentials

Each provider can use one to eight login machines, each with its own persistent
login volume and its own sign-in. Set `APIS_FLY_<PROVIDER>_MACHINE_IDS` to a
comma-separated list, or keep the existing single `MACHINE_ID` setting; setting
both is an error. The owner signs in on each machine separately. Jobs take the
first free machine and wait when all are busy; the machine stops between jobs.
Do not copy one login across concurrent machines. Codex retains its own ChatGPT login,
Cursor its own plan login, and Claude its supplied OAuth token. Claude's token
belongs only on its Fly login volume as a mode-0600 file at
`/data/claude/oauth_token`; it must not be copied into the dispatcher's env file.
No metered API-key fallback is implied by a missing or failed login.

The login volume is the declared persistent exception. Job scratch and the
child's temporary home are separate from that login state. The lifecycle must
confirm the machine stopped and job material was cleared before another job
can use it; a provider-auth failure is not permission to skip that boundary.

A login claim Fly refuses (409 or 412), or accepts and then does not keep (the
settled, stopped machine carries no job), is tried again from a fresh read
after each of a bounded series of waits that never reach the run's deadline,
and then refused with a retry time and a reason label (`reverted` when the
update can no longer apply, `not_applied` when it still may). A machine that
never settles, or that holds another run's or an unattributable job, fails the
launch with no retry. When the claim is given up for host memory or because
the update was not kept, and the clean-up verifies that nothing is left and the
update can no longer apply, a run that went to Fly by its action class, with no
pinned or preferred provider, no pinned model and no `runner="fly"`, tries the
next provider on Fly without cooling this one. Forced runs, including every
repository delivery, keep the refusal.

A login claim whose update got no clear answer can be applied minutes later,
so a machine that still reads clean at the old version keeps its reservation
until the update is seen to land, the version moves, or 15 minutes pass on a
settled machine. The start that follows an accepted update is sent again, a
bounded number of times, only for Fly's 412 "machine build not ready". The
reaper and Apis's periodic step also clear a job config nothing owns: the
machine not running, the job naming its run, no ledger reservation for the
machine or run, no holder of the provider's login lock, and no holder of the
machine's lease, which the dispatcher then takes for the clear. A job that
names no run, or whose ownership cannot be read, stays for an operator.

The dispatcher retains Fly API authority and App private keys. Job credentials
arrive as machine-level files under `/run/job/`, not Fly app secrets that would
be injected into every machine. The runner consumes and removes those files
before starting the CLI, constructs its child environment from the shared
allowlist, and keeps signing/result-publishing authority out of the child.
A role needs its own Neotoma identity; the shared daemon bearer is not a Fly
fallback. Probe reports contain names and presence checks, never values.
A Fly job's model child gets Neotoma tools only when its role has neither web
access nor a shell: the provider is Claude and every entry of the role's tool
allowlist is `Read`, `Grep`, `Glob`, `LS`, `Edit`, `Write`, `NotebookEdit`,
`TodoWrite` or a `mcp__mcpsrv_neotoma__` tool
(`cloud_neotoma_tools_allowed` in `fly_runner.py`). Anything else, including a
missing or malformed list and every Codex or Cursor job, runs on Fly with no
Neotoma MCP server, no signing proxy and no static role token; its result says
so. The role's AAuth key still travels for the runner's own result record, so
such a role with a static token and no key is refused, without a local
fallback. Every Claude job on Fly carries `--strict-mcp-config`.
A child that is given Neotoma tools holds nothing else, because
`--allowed-tools` only preapproves. Its command names the role's built-in tools
with `--tools` (empty if none), denies the shell, web and subagent tools, loads
no user, project or local settings (`--setting-sources ""`) and no skills, and
is refused if it carries any other option (`confined_claude_argv`). Such a job
therefore runs without the checkout's hooks and `CLAUDE.md`. It is also denied
reading `/proc`, the login volume (`/data`), the job files (`/run/job`) and
every dot entry of its own HOME (`CLOUD_CONFINED_DENIED_PATHS`); the CLI applies
those `Read` rules to `Grep`, `Glob`, `Edit`, `Write` and `@` mentions too.
Codex jobs run with `--ignore-user-config`.

Cursor is off on Fly, because a job's command cannot exclude an MCP server
declared in Cursor's login volume. The runner refuses every Cursor job, the
router may try another provider on Fly, and nothing runs on the Mac instead,
including a build delivery's local path and a task pinned to Cursor
(shapes that only ever run on the Mac are unchanged). To enable it:

1. Sign in on each configured Cursor login machine first, then stop it. Use
   `HOME=/data/cursor cursor-agent login` inside the machine as described in
   the login-machine plan above.
2. From the dispatcher checkout with its existing `APIS_FLY_APP` and either
   `APIS_FLY_CURSOR_MACHINE_ID` or `APIS_FLY_CURSOR_MACHINE_IDS` binding loaded,
   run `bash execution/scripts/check-cursor-login-no-mcp-fly.sh`. The wrapper
   starts each configured machine, runs the read-only stdlib check over the Fly
   console, and stops it. The check inspects Cursor's documented user and
   project `.cursor/mcp.json` files under `/data/cursor` and the machine home,
   plus `.config/cursor/mcp.json` under those roots. It prints only a declared
   server count, matching file names and a final result line. Any unreadable
   or malformed location fails closed. Continue only if it exits zero and the
   final line is exactly `RESULT: no-mcp`.
3. In a separate reviewed PR, quote that result line in the PR description and
   change only `CURSOR_LOGIN_VOLUME_CONFIRMED_WITHOUT_MCP = False` to `True` in
   `execution/daemons/apis/fly_runner.py`. A Cursor job then runs without
   `--approve-mcps`. Repeat the check before enabling after a login-volume
   change. The runner separately checks project MCP files in job checkouts.

Where tools are given, the job reaches Neotoma through the runner's root-owned
signing proxy, which signs each request with the role's AAuth key; the child
never holds the key or a bearer. The role needs an active `agent_grant` that pins that key. Before a
role granted Neotoma tools is sent to Fly, the dispatcher asks Neotoma, with a
signed `GET /session`, whether the key is admitted; a refused key keeps the job
off Fly. The other way an allowed role gets its tools is the legacy path of its
own Neotoma token on Claude; no new tokens are minted for it. A seated run still
gets no Neotoma tools on Fly.

Repository delivery additionally needs a distinct PR-opener App configuration.
The [existing App helper](../lib/github_app_token.py) resolves that identity;
the delivery path requests a short-lived installation token for exactly one
repository with `contents:write` and `pull_requests:write` (plus GitHub's implicit
metadata read). Do not substitute the approving App or a shared PAT. The
delivery record's schema, the role's store grant and the dispatcher's retrieve
grant must be verified before enabling dispatcher delivery routing.

## Budget and failure readback

The [existing executor](../execution/daemons/apis/fly_runner.py) enforces numeric
configuration bounds and a local dollar ledger. Admission counts completed
spend, login-volume and stopped-rootfs storage for the singular configured
login-machine bindings, outstanding reservations and the
incoming job's maximum-duration cost against `APIS_FLY_MONTHLY_BUDGET_USD`
(default 20). Daily launch and concurrent-run limits also apply. Invalid or
unreadable ledger state refuses admission. The ledger is an estimate for this
dispatcher, not a provider invoice or proof that a billing alert exists.
A provider billing alert is a separate backstop, not the admission mechanism.

Jobs take the first unlocked machine for their provider. Each machine has a
lock file beside the ledger, `fly-login-<provider>-<machine>.lock`. The legacy
machine (the single `MACHINE_ID`, or the first machine listed in
`MACHINE_IDS`) also takes the provider-wide `fly-login-<provider>.lock` that
releases from before several machines per provider lock, first, then its own
file; it releases them in reverse order. Cutover contract: an older and a newer
dispatcher exclude each other on the legacy machine without being restarted
together, so when a provider moves from one machine to a list, put its old
machine first. The other listed machines are known only to newer dispatchers;
an older one never uses them. A waiting lens review
precedes a waiting build, and queued jobs keep arrival order within one process.
Delivering builds may wait for a login machine for up to the larger of
`APIS_FLY_BUILD_QUEUE_MAX_WAIT_SECONDS` (default 21600 seconds, range 1–86400)
and `APIS_FLY_QUEUE_MAX_WAIT_SECONDS` (default 1800 seconds). Lens reviews
and other jobs retain the ordinary queue limit. Invalid values disable Fly
admission before a delivery token is minted. The task watchdog covers the
longer queue wait before treating an in-flight build as stalled.
Task-routed builds append a queue position and estimated wait from the last
five completed runs to the task at
entry and no more often than every ten minutes. After the wait, a fresh task
read skips a build whose status or run identity changed. A queue timeout says
how long it waited, its entry position, and that nothing ran; it remains a
retryable refusal.

Fly jobs may have their own execution timeout, `APIS_FLY_DISPATCH_TIMEOUT`
(seconds), without widening `APIS_DISPATCH_TIMEOUT`, which every local run
keeps. Unset, a Fly job uses the shared timeout exactly as before. Set, a Fly
job with no timeout of its own runs with it, a caller's shorter timeout (a lens
review, for example) is kept, and a caller's longer one is lowered to it, so no
Fly job runs past it. It is resolved only once a job is bound for Fly: a job
that falls back to the Mac keeps the shared timeout. An invalid value (zero,
negative, not a plain decimal, or out of range) disables Fly like any other
invalid limit: every launch is refused before a token is minted or a machine
requested, with no local fallback, and the error names the setting, never the
value. A delivering job must still end within its one-hour GitHub token, so a
45-minute timeout fits and a 60-minute one is refused before the token is
minted. The task watchdog waits out the queue wait, the longer of the two
timeouts, the delivery reserve and the Apis grace before it treats a Fly run as
stalled.

The accepted Fly usage ruling exempts remote jobs from the dispatcher's local
subscription pace and weekly-usage ceilings because the Fly logins are separate.
Local runs retain their local usage rules. The Fly dollar cap still applies;
this does not enable a deactivated provider or authorize a new budget.

Treat launch failure, provider authentication failure, missing result and
deadline expiry as distinct evidence. The pilot's local fallback is controlled
by `APIS_FLY_LOCAL_FALLBACK`; do not describe a fallback as cloud success.
A successful run requires its exact `fly_runner_result` in Neotoma, with the
run, role, provider, machine, exit status and credential-absence report checked.
Machine exit zero alone is insufficient. After repository delivery, also
resolve the recorded remote branch, commit and PR; a missing or undeclared
delivery field is not a successful publication.

Read back the actual machine state, image and volume attachment, and verify
that only the declared provider login persists. Preserve any live review,
credential, schema, grant or activation gate. These checks establish an
instance's behavior; this document and its build template do not assert that
any instance has been deployed.

## Pausing every Fly call from this host

A production deploy can need a window in which this host makes no Fly API
call at all, without unloading Apis. One command sets, shows and clears that
pause:

```bash
python3 execution/scripts/fly_pause.py set --reason "neotoma deploy" [--minutes 60]
python3 execution/scripts/fly_pause.py show    # exit 1 while paused
python3 execution/scripts/fly_pause.py clear
```

The default is 60 minutes, and a pause over 12 hours is refused. The record
is a small file at one fixed path, `~/.config/ateles/fly-runner-pause.json` in
the account's home directory. No environment, dotenv or ledger setting
(including `APIS_FLY_LEDGER_FILE`) moves it, so the file the command writes is
the file Apis, `dispatch_role.py` and `fly_lens_review.py` read; `set` prints
the path. It holds the expiry time and the reason. The reason is shown by
`show` and in the logs only: refusals carry the expiry, never the reason, so
no reason text can read as a provider failure. Once the expiry passes, the pause is over, and
nobody needs to clear it.

While the pause is in force:

- **No Machines API request leaves this host through the Fly runner.** Every
  request goes through `FlyMachinesClient._call`, which refuses before any
  request is built. That covers the create, get, update, start, stop, lease,
  destroy, list and wait calls, so it covers launches, polls, clean-up, the
  reaper, Apis's periodic settlement and `fly_machine_status.py`.
- **New launches refuse up front** with `Fly paused until <time>`.
  This covers Apis dispatch, `dispatch_role.py --runner fly` and
  `fly_lens_review.py`. Nothing is minted, reserved or admitted, and the work
  never runs locally instead. For a task Apis dispatches, the result reads
  `fly runner refused: Fly paused until ...`. `fly_lens_review.py` exits 5 and
  stops before its next lens. Do not run those lenses locally instead.
- **Apis's periodic step and the reaper skip.** Each logs `periodic step
  skipped` or `reaper skipped`, with the pause message. Marked reservations
  stay as they are and are settled by the first periodic step after the pause
  ends. The rest of Apis's work carries on as normal.
- **A job already running on Fly is left alone.** It is not stopped, and
  nothing asks Fly about it. The caller waiting on it checks the pause every 30
  seconds, without calling Fly, and goes back to polling once the pause ends.
  If the job's deadline passes during the pause, the caller sees a timeout
  with an unknown outcome and `remote_state` `unconfirmed`. The job's
  reservation and lease are kept, marked, and are settled after the pause.
  The task's own `fly_runner_result` in Neotoma is still the record of what
  the job did.
- **Nothing is released while paused.** No path releases a lease, drops a
  reservation or reports an outcome it could not read.

**An unreadable pause record counts as a pause.** A file that exists but cannot
be read or parsed blocks every Fly call, and its message says to clear it with
`python3 execution/scripts/fly_pause.py clear`.

The pause covers code that goes through the Fly runner. A deploy you run
yourself with `fly deploy` or `flyctl` is not blocked by it: that deploy is
the reason for the window.

## Blocking one role on Fly

The pause above stops every role. To keep a single role off Fly while the rest
runs, block it by name:

```bash
python3 execution/scripts/fly_role_block.py set --role <role> --reason "<short reason>"
python3 execution/scripts/fly_role_block.py show    # exit 1 while any role is blocked
python3 execution/scripts/fly_role_block.py clear --role <role>    # or --all
```

`<role>` is the agent role name (`pavo`), not a lens name (`pm`): a name no
agent has is refused, and a lens name is answered with the role to use.

**What a block means.** While a role is blocked, that role's Fly-bound work does
not run anywhere:

- A dispatch that would go to Fly (an opted-in action class, a forced
  `--runner fly`, a delivery, a lens review) refuses and is never run locally
  instead, whether Fly would have taken it or not. A dispatch that never wanted
  Fly still runs locally, unaffected.
- A job still waiting to start (queued behind a login machine, or between its
  admission and its start) is refused too.
- A combined review pass bound for Fly leaves the blocked agent out, and that
  review is not run.
- Apis marks a task refused this way `blocked`, naming the role, and does not
  retry it. After clearing the block, dispatch it again.
- Jobs already running, reaping and settlement are left alone, and every other
  role launches as usual.

The record is a small file at one fixed path,
`~/.config/ateles/fly-runner-role-block.json`, that no environment or ledger
setting moves. Unlike the pause it has no expiry and needs no renewal: it holds
until cleared. The refusal reads `Fly blocked for role <role>`; the host-wide
pause, if set, is reported first, and `fly_pause.py show` mentions an active
role block. A record that cannot be read blocks every role, and only
`clear --all` lifts it: `set` and `clear --role` refuse (exit 2). Each role
keeps its own reason, shown by `show` and the logs, never in a refusal.

## Running the dispatcher in cloud-only mode

`APIS_CLOUD_ONLY` is an operating option of the Apis dispatcher. Unset, empty,
`0` or `false` is off, which is the ordinary behaviour; any other value is on.
Only `execution/daemons/apis/cloud_only.py` reads it. Restart the dispatcher
after changing it. At start-up the log says the mode is on and lists what it
switches off, and the start-up notice says it is on.

**No model or agent process starts on this host.** Each of these is refused
before it spawns:

- local Claude, Codex, Cursor and local-model runs, including a local build and
  its worktree;
- a local run in place of a Fly run that was not eligible or failed to launch.
  Fly launches are otherwise unchanged, with the same pause, role block, budget
  and admission checks;
- usage probes, which start a model CLI. The host's usage reading therefore
  ages, and anything that judges a host provider by it sees a stale reading;
- the confidence scorer, unless its class runs on Fly. A task it could not
  score is held for approval;
- review-prompt runs;
- release preparation and publish started by the dispatcher.

**What a refusal looks like.** The reason names the mode. A refused run cools
no provider and is not retried while the mode is on:

- a task is marked `blocked` with the reason. Dispatch it again by hand;
- a review panel stops for attention, including when its gate-inheritance check
  is the run that was refused;
- an issue-spec run records no section and signs no gate for a refused agent,
  and hands nothing to a build;
- a fix round whose builder was refused uses up none of the round budget;
- a release preparation or publish is reported and not started;
- each refused runner call writes a failed `harness_event`.

**No catch-up or clean-up.** At start-up and while running, the dispatcher does
not run the task watchdog, the task reconciliation sweep, deferred-build
recovery, the report of Fly deliveries cut off before launch, the issue-pipeline
resume, the closed-issue marker clean-up, the labelled-PR panel restore and its
repeating sweep, the review sweep (which also settles marked Fly reservations)
or the held-checkpoint sweep. A task deferred behind a running build has to be
dispatched again by hand.

Live events are still handled: the task event stream and the GitHub webhook
gateway run as usual, and so do the workflow gate-owner check, the lens-comment
identity check, the unroutable-task report and the GitHub App token refresh.
The mode limits what this dispatcher starts; it does not stop its writes to
Neotoma or GitHub, or its notifications.

**Starting older work.** Changing a task's status does not dispatch it: the
stream dispatches a newly created task, and the sweeps that would pick up an
older one are off. Resolving a held task's checkpoint is still acted on.
Otherwise dispatch the task again by hand.

**Turning the mode off.** A start with the mode off runs every catch-up over
whatever has accumulated, from before and during the mode, and some of it is
picked up again: for example the watchdog retries a failed task, and a review
panel paused for capacity keeps its resume marker. Check that backlog before you
turn the mode off.

The variable acts on the process that carries it. A command-line tool that uses
the same runner (`dispatch_role.py`, for example) follows its own environment.

## Login-machine status for supervision

Supervise from the canonical records first: the task, its `fly_runner_result`
and the dispatcher's ledger. When the live state of a provider's login machine
is needed, use the bounded status command rather than printing a machine
response. A full response carries the job's mounted files and environment, so
serializing it can put job credentials into a transcript or log.

```bash
ATELES_SKIP_DOTENV=1 .venv/bin/python execution/daemons/apis/fly_machine_status.py --provider all
```

Run it from the dispatcher's dedicated checkout with that process's existing
`APIS_FLY_APP`, `APIS_FLY_API_TOKEN` and either `APIS_FLY_<PROVIDER>_MACHINE_ID`
or `APIS_FLY_<PROVIDER>_MACHINE_IDS`
bindings. It loads no env or key file. `--provider` takes `all`, `claude`,
`codex` or `cursor`, and defaults to `all` when omitted; `--help` is static.
There are no other options. The token may be a plain token or a Fly macaroon
(`FlyV1 ` plus a token, as `fly_runner` sends it); control characters and
stray spaces are refused.

It checks every requested binding before any request: if one is missing,
malformed or shared with another provider, it reads no machine at all and
reports the faulty bindings. Otherwise it makes one `GET` per requested login
machine through the existing Machines client. With several machines the output
contains one row per machine, ordered as configured within each provider. The whole run, including
cancelling unfinished reads and closing the client, ends within one 10-second
deadline; a read still unfinished then reports `timed_out`. It takes no lease,
starts, stops, updates or destroys nothing, and reads the local ledger without
writing it. It touches no executor or Neotoma record. It only calls the official Machines API base, so a configured
override is refused. The HTTP client's own loggers, including their child
loggers, are silenced while it runs.

The output is always one JSON object of at most 32 KiB (schema version 3):

- `machines`: one row per configured machine, ordered as configured within each
  provider, with `machine_state` (a Fly machine state, `absent` for an explicit
  404, or `unknown`) and whether a run marker or any job config is present
  (`true`/`false`, or `null` when it could not be read), the current `run_id`
  when it has the runner's fixed shape, and `queued_count` plus up to 32 waiters
  with task ids and ages in seconds. The queue is per provider, so it is given
  on the provider's first row; its other rows carry `null` queue fields. Every
  row has the same closed keys, whichever binding form configured it:
  `machine_id` (the configured id for a plural `_MACHINE_IDS` binding, `null`
  for a singular `_MACHINE_ID` binding, whose id is not printed), `job_run_id`
  (the validated run id when the machine carries one), `machine_index` (its
  0-based position in the provider's configured list) and `machine_count` (that
  list's length). A singular binding is position 0 of 1. A row standing in for
  a binding that was never read (configuration refused, or the whole run timed
  out) has `machine_id` `null`, `machine_index` 0 and `machine_count` `null`.
  Rows are ordered by provider, then by configured order. Version 2, whose row
  had only the first seven keys plus two optional plural keys, is no longer
  produced; a version-2 reader must refuse a version-3 object rather than read
  it, and the command's own validator refuses version 2.
- `errors`: per provider (or `null` for the whole command), a fixed `code` and,
  for an HTTP failure, its numeric status. The codes are `missing_configuration`,
  `invalid_configuration`, `missing_binding`, `invalid_binding`,
  `duplicate_binding`, `request_failed`, `malformed_response`,
  `unrecognized_state`, `timed_out`, `invalid_arguments`, `interrupted` and
  `unexpected_error` and `queue_unavailable`. A well-formed machine whose state the command does not
  recognize reads `unknown` with `unrecognized_state`, not
  `malformed_response`: the response was fine, the state is new to the command.
- `complete`: every requested machine and the queue ledger were read. Exit 0 only when complete;
  otherwise exit 2.

Apart from the configured machine ID for plural bindings and a validated run ID,
it never prints machine or app names, versions, files, env, metadata, error
text, URLs or argument values. A complete status is an
observation, not a release: `stopped` with no job config does not mean the
machine is free or may be reused, `absent` does not mean capacity is available,
and nothing in the output authorizes a release or clears a receipt. `absent` is
read from the Machines API's 404, as the lifecycle client reads it; a misnamed
app binding could also answer 404, so an unexpected `absent` means checking
the binding, not concluding the machine is gone. The command
offers a safe path; it does not stop other tools from reading a machine.
