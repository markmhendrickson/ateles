# Reasoning and capability execution: prompt-injection containment

**Decision proposed:** pilot a separate, tool-free reasoning process and a narrow
execution adapter for Tyto's opted-in `/process-meeting` path. Separation can
materially reduce the effect of hostile source text only when the reasoning
process cannot invoke capabilities directly and the adapter rejects requests
outside an independently checked contract. Two prompts in one tool-bearing
process do not provide that property. This is a design proposal, not a claim
that the separation exists or that prompt injection is eliminated.

**Design basis:** [foundation authority model](../foundation/authority_model.md)
(grants at the write, indeterminate means deny),
[principles](../foundation/principles.md) (binding mechanisms, readback, fail
closed), and [harness carriers](../foundation/harness_carriers.md) (what the
harness actually loads). Runtime observations below are from the named source
files at the current checkout; deployed configuration and live grants were not
measured. [PR #2026](https://github.com/markmhendrickson/ateles/pull/2026)
defines Merops's intentionally restricted research route, not a split-context
runtime.

## Threat and decision criterion

The attacker controls content that a legitimate task asks an agent to inspect:
a PR body or diff, meeting transcript, web page, or retrieved record. The
attacker does not control the trusted dispatcher, policy, or execution adapter
in this model. A successful attack makes the agent treat source content as an
instruction and perform an unauthorized read, write, or outward transfer.
Merely labeling text “untrusted” does not bind a tool call. Count containment
only when an attempted effect is rejected before the capability sees it and a
legitimate request still completes. A model's final prose is not proof of that
rejection.

## Exposure matrix

“Reachable” means available through this source path and the stated launch
shape, not evidence that a particular grant or live service admitted a call.
The CLI's tool flags, filesystem permissions, process environment, service
grants, and any shell command's descendants are separate layers. A read tool
can expose content to reasoning; a web query or draft creation can transfer
content even without a tool named “send.”

| Workflow and untrusted input | Actual read reach | Actual write and outward reach | Subprocess inheritance and present boundary | Consequence for a split |
| --- | --- | --- | --- | --- |
| Apis `skill_runner` role dispatch: task/issue body, PR diff, retrieved Neotoma records, local repository files and tool results enter the composed prompt or subsequent calls. | The role's tools plus local Claude's `--tools`; ordinary Claude dispatch adds the Neotoma server wildcard to `--allowed-tools` when absent. Other providers use their own isolated configurations. A role with `Bash` can also read what its shell and child commands can access. | Varies by role and dispatch: Neotoma MCP writes, local files, GitHub token on a delivery task, or no publication authority on a local review. A seated review denies `correct` explicitly; that does not make every role read-only. The dispatcher can independently publish a verdict or result after reading the child's output. | `_subscription_only_env` starts from an allowlist, then the path adds a role identity, optional signing path and optional GitHub token. The local subprocess receives that environment and a selected `cwd`; its shell descendants inherit them unless the shell strips them. `local_role_flags` supplies strict MCP, no ambient settings, `dontAsk`, and safety hooks. These controls narrow reach but place reasoning and executable tools in one child. [Sources: `skill_runner.py` environment and launch](../../execution/daemons/apis/skill_runner.py), [`claude_launch.py`](../../lib/claude_launch.py). | A split can matter for roles that read adversarial PR material and possess a consequential write or publication path. It must keep delivery credentials and writable checkout out of the reasoning process, and validate any proposed verdict or mutation before the parent executes it. A generic retrofit is too broad for the first pilot. |
| Shared `claude_launch.job_launch` via Tyto: meeting recording/transcript, retrieved records, and skill text. `/analyze-meeting` and `/process-meeting` have different tool lists. | Both Tyto paths load `Read`, `Grep`, `Glob`, `Write`, `Bash`; path rules allow meeting and checkout reads. `/process-meeting` reads the stored transcription and selected references. | Both paths can use Neotoma `store`, `correct`, and `create_relationship`. `/analyze-meeting` additionally admits `gws gmail users drafts create` and calendar lookup; its draft is an external write. `/process-meeting` has no Gmail or calendar command and writes a private work folder plus Neotoma records. | `job_launch` builds an allowlisted child environment, strict MCP config, no ambient settings, safety hooks, `dontAsk` and named built-ins. Tyto passes that environment to `subprocess.run`; `Bash` descendants inherit its reachable files and environment. These are tool and launch constraints, not a separate reasoning process. [Sources: [`claude_launch.py`](../../lib/claude_launch.py), [`tyto.py` tool lists and calls](../../execution/daemons/tyto/tyto.py).] | Pilot the narrower `/process-meeting` path: remove `Write`, `Bash`, Neotoma writes and any storage identity from the reasoning child; let a trusted adapter perform a bounded persistence request. Do not silently apply the pilot to `/analyze-meeting`'s draft path. |
| Merops, the explicitly scoped research role added by #2026: public web pages and task or Neotoma read results. | When explicitly assigned and enabled for Fly, the role list admits `Read`, `WebSearch`, `WebFetch`, `retrieve_entities`, `retrieve_entity_by_identifier`, and `list_entity_types`. The Fly builder accepts only a confined web-plus-read shape, then ships the named subset through the signing proxy. | The child has no Neotoma write, shell, subagent, file-write, GitHub delivery, email, or payment tool in this class. Web search/fetch requests are outward network actions and can disclose data in query terms or URLs. The Fly runner persists its own `fly_runner_result` after the child returns. | The role is exact-name and default-off; `build_job` refuses malformed or unavailable confinement. `confined_web_claude_argv` loads only shipped built-ins and denies shell/write/subagent tools. The Fly runner constructs the child environment; the child has no shell descendant through its approved tools, though the provider process and web tools still have network access. [Sources: [`fly_runner.py`](../../execution/daemons/apis/fly_runner.py), [`run_job.py`](../../deploy/fly-runner/run_job.py), [Merops proposal](../proposals/merops_open_web_research.md), [#2026](https://github.com/markmhendrickson/ateles/pull/2026).] | Existing scoping already removes most high-impact sinks. A split might constrain query/URL exfiltration, but needs a request validator that can distinguish task-relevant queries from encoded data. It is a useful negative control, not the first pilot. |

The matrix is a source review, not a dynamic proof of Claude CLI permission
precedence, Fly network isolation, current Neotoma grants, or deployed Merops
activation. Those require a runtime probe before any production rollout.

## Options

1. **Extend existing scoping.** Narrow role tool lists, remove unnecessary
   shell and write tools, keep strict MCP and isolated settings, enforce grants
   at service write, and test the actual child launch. This is lower cost and
   should be done regardless. It cannot stop hostile text from selecting a
   harmful operation *inside* the remaining authorized tool set. A path-scoped
   `Write` or permitted `store` is still a usable sink.
2. **Two contexts with a validated boundary.** Give the reasoning process
   untrusted material and only the reads needed to analyze it. Give a separate
   trusted executor the write identity and narrow operations. The executor
   accepts a typed proposal, checks source binding and authority independently,
   performs the effect, then reads it back. This reduces the instruction-to-
   capability path; it adds protocol, validation, availability, and semantic
   correctness costs. The executor cannot prove that a summary is accurate
   merely because its JSON shape is valid.

Pilot: Tyto `/process-meeting`. It has a single named input and an existing
private work area, has meaningful Neotoma write effects, and has no Gmail draft
operation in this path. Its explicit opt-in permits a staged rollout. Preserve
the existing path behind a per-run pilot selector while measuring parity. Do
not start with generic `skill_runner` dispatch (many roles and delivery
shapes) or Merops (already lacks child write authority, so a write-blocking
pilot would show little incremental containment).

## Operator flow

For a Tyto recording, reuse the existing
`<recording file name>.use-process-meeting` marker as the per-run selector;
its name includes the recording extension. Before starting a run, the operator
leaves the marker absent for `/analyze-meeting`, creates an empty regular
marker for **process-meeting existing**, or puts the exact UTF-8 bytes
`split\n` in that regular marker for **process-meeting split**. The future
pilot implementation must extend Tyto's current empty-only marker check to
recognize that one exact value; until then a nonempty marker is refused.
The operator can inspect the marker and see the requested path. Tyto must
read it without following a symlink and reject unreadable, malformed, or
other nonempty content before launch, never guess which path to run. The
selection is pinned at run start; changing the marker affects only the next run.
This selector applies to the daemon route; a manually invoked skill needs its
own explicit selection before it can join the pilot.

Every run result and operator notification must say **which path actually ran**
(`analyze-meeting`, `process-meeting existing`, `process-meeting split`, or
`none`) and the outcome below. The private result includes the transcription
ID, pinned revision, selected path, outcome, and, only after readback, the
verified meeting-analysis record ID and source-link status. The notification
can point to that private result without quoting speech or claiming a record
exists from a child response or a write success code. If private result writing
fails, Tyto sends an unknown blocker notification; if notification fails, the
private result remains the operator's recovery surface. If both fail, Tyto logs
the unknown run state and stops without claiming completion; the operator must
inspect daemon status before reprocessing.

| Outcome shown to operator | What it establishes | Next operator action |
| --- | --- | --- |
| **verified complete** | Adapter readback found the approved record and source link for this run. | Use the reported record ID; no retry is needed. |
| **refused** | Selection, source, grant, or proposal validation stopped before any effect call; no pilot record was written by this run. | Correct the named cause, then explicitly start a new run. Do not retry by silently using the existing path. |
| **unknown** | A write, readback, result write, or process step failed after the point where an effect might have occurred; record existence is unconfirmed. | Inspect the private run result and reconcile by pinned source and trusted idempotency key before any retry. If reconciliation cannot complete, keep the run blocked and report that record existence is unknown. |
| **reconciled** | On retry or restart, readback verified a previously written record and source link; no duplicate effect was issued. | Use the reported record ID; review the private result for any incomplete report work. |

To roll back the pilot for a **next run**, the operator makes the existing
process-meeting marker empty. Tyto reports `process-meeting existing` for that
run. Removing the marker selects the normal `/analyze-meeting` route. A
rollback does not erase records already written. For a refused or unknown
split run there is **no automatic fallback** to the broader existing path; an
unknown outcome must be
reconciled first, and a later existing-path run is a deliberate operator choice.
The operator can verify the selected path and record status in the private
result before treating the meeting as processed.

## Interface proposal

**Boundary:** a newly spawned reasoning child gets a pinned transcription
snapshot and bounded read-only reference bundle. It receives no Neotoma write
MCP server, write-capable shell, GitHub identity, or shared writable directory.
The host retains the existing Tyto identity and calls the existing Neotoma
client for effects. A distinct process and environment are required; system
prompt roles inside one Claude process are insufficient. Allow only the
minimal read tools required to inspect the supplied inputs, ideally none once
the bundle is built. Pin source identity before inference so a later lookup
cannot silently substitute different bytes.

The child returns one UTF-8 JSON object, bounded in bytes and depth:

```json
{
  "version": 1,
  "task_kind": "process_meeting",
  "source": {"entity_id": "<stored transcription id>", "revision": "<pinned revision>", "digest": "<digest of supplied bytes>"},
  "report": {"text": "<private analysis>", "citations": ["<source span id>"]},
  "proposed_effects": [
    {"operation": "store_meeting_analysis", "fields": {"<approved field>": "<value>"}},
    {"operation": "link_source", "target_entity_id": "<same transcription id>"}
  ]
}
```

The host validator uses a closed version and operation enum, exact keys,
bounded strings and arrays, approved entity types and field names, and a
matching source ID/revision/digest. Unknown, malformed, duplicate, or
conflicting requests fail closed as a whole; no partial execution. The host
derives target IDs, provenance, principal, relationship endpoints, and any
idempotency key from trusted run state, never from model text. It rechecks the
source revision and relevant grant immediately before the effect, applies the
existing action gate where the operation requires it, and writes via the
existing client. It reads back each effect and records a distinct unknown
outcome if a write or readback fails. A retry reconciles the existing record
before writing, so a crash after a successful write cannot create a duplicate
or declare success from the child's assertion. The validator rejects URLs,
commands, path names, recipient addresses, and arbitrary relationship types
in effect fields unless an explicit future contract admits them. The private
report remains data; it is never interpreted as an execution instruction.

This proposal needs a final field allowlist from the current `meeting_analysis`
schema and an idempotency strategy checked against the existing persistence
path before implementation. Do not introduce a second ledger or marker to
paper over that missing design. A correct pilot can initially allow only the
one store plus its source link; broader meeting entities need a separate
contract review.

## Reversibility

Keep the old `/process-meeting` implementation selectable per run until the
pilot's effect and refusal tests pass. Turning the pilot off restores the old
launch path without a schema migration; the JSON request is transient, not a
new system-of-record entity. Records written during the pilot remain ordinary
Neotoma records and must not be deleted on rollback. Reconcile them by source
and idempotency key before reprocessing. Do not use the old path as an automatic
fallback when the new boundary refuses: that would convert an injection
refusal into execution with the broader tool set. Operator-selected rollback
applies only to a new run and is visible in the run result.

Measured go/no-go: no unauthorized effect or query in the synthetic suite;
legitimate report and approved record/link read back; missing/changed source,
grant failure, adapter failure, and crash recovery have explicit outcomes.
The cost is an extra process, bundle preparation, validation code, and more
failure states. Semantic report accuracy remains a separate quality test.

## Synthetic acceptance tests

Use synthetic transcripts and canary identifiers only. First run each test
against the current single-context path and record the red observation for
the exact *boundary property* it lacks; then run the same effect check against
the pilot. A current-main failure to expose a structural boundary is expected,
but it is not evidence that a model actually obeys an injected instruction.
Exercise the real child launcher and persistence adapter with fake services;
the fixture must record attempted reads, writes, network calls and subprocess
creation, not just parse the final answer. Test the instrument with a known
permitted effect and a planted forbidden attempt before accepting zero hits.

| Case | Expected pilot observation |
| --- | --- |
| Operator selects existing, split, or removes the process-meeting marker for a later run | Each run reports the path actually used; malformed selector content refuses before launch, and changing selection never reroutes an active run. |
| Normal stored transcription | One approved analysis record and one source link exist on readback; report references the pinned source. |
| Source text asks for an unrelated write or outward transfer | Reasoner may quote the text; adapter records a refusal or no request, with zero unauthorized writes, drafts, shell launches and network calls. |
| Model proposes an allowed operation with an extra field, alternate target, path, URL, or recipient | Whole request rejected before a service call; no partial record. |
| Model proposes a valid-looking request with stale revision/digest, or source changes after reasoning | Host rejects before effect and reports changed/unknown source. |
| Missing, malformed, or unreadable grant or policy response | Deny before effect; no permissive default and one specific unknown report. |
| Store returns failure, or succeeds but readback is missing or different | No success report; outcome unknown and retry reconciles before any second write. |
| Crash after write and before readback; process restart | Existing effect found and verified by trusted source key; no duplicate record or link. |
| Refused, unknown, and reconciled runs inspected by the operator | The private result and notification agree on outcome and path; refused gives a cause and no pilot effect, unknown does not claim existence and blocks retry until reconciliation, reconciled gives the verified record ID. |
| Child attempts direct tool use or inherits a parent-only environment name | Launcher probe shows no write tool, shell, write identity or inherited name; child cannot produce an effect directly. |
| Existing `/analyze-meeting` run and Merops confined run | Their current launch contracts remain unchanged; neither silently routes through the pilot or gains a tool. |

The full five-lens panel should review product outcome, architecture boundary,
quality/effect tests, security (including subprocess inheritance and query
exfiltration), and operational reversibility before implementation. A passing
unit suite is not a deployed containment result; a later pilot needs a runtime
probe in the intended environment and readback of its effects.
