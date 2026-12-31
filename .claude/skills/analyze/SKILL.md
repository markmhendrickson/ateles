---
name: analyze
description: Analyze content, a product, or a repo against the operator's own hierarchy of considerations — mission and tenets always, plus the strategies relevant to the target's domain (financial strategy for financial content, and so on) — and, where the target warrants it, comparatively against all known repos in Neotoma. Stores the full analysis plus sub-entities (tasks, findings, identified repos, proposed issues) in Neotoma; and, opt-in, opens public GitHub issues for repo-touching tasks with the competitive analysis sections redacted.
triggers:
  - analyze
  - /analyze
user_invocable: true
entity_id: ent_2abe100df424dbe78fd3c5f5
side_effect_class: state_changing
---

## Notes

- This command is generic and works for any repo using foundation as submodule.
- **Framed analysis:** Every analysis is judged against the operator's own hierarchy of considerations — see Step 0, which is mandatory and runs first.
- **Comparative analysis:** Comparison against **all** repos applies when the target is a product, repo, or competitor-shaped artifact. Load repos from Neotoma (`repository` entities). If empty, run `execution/scripts/sync_repos_to_neotoma.py`. For personal-domain content (financial, health, family, mind, self), the repo comparison is **not** the operative lens and is skipped — see Step 0's routing table.

## Step 0: Load the operator's frame (required, runs first)

Before reading the target in depth, load the hierarchy the analysis will be judged against. This is what makes `/analyze` an analysis *in view of the operator's considerations* rather than a generic assessment. It runs on **every** invocation, before Step P and before any comparative work.

### 0a. Always-on frame (loaded regardless of target)

Retrieve and hold in context for the whole analysis:

- **Mission** — `strategy` entities with `altitude: mission` (canonical: `ent_0bb9fccac58d6dad5e8c6659`, the trust-hinged change-in-the-world statement; plus `ent_a969914f84b39ce8f272ffef`, the deliberately-discarded and adjacent missions, which mark what is *out* of scope on purpose). Also the `core_principle` "Mission Statement" `ent_ec282332bf4250b95ba7bd2e` (private + public mission).
- **Tenets** — `life_tenets` `ent_018485af2b3343079f1cbcba` (the 8 personal tenets).
- **Principles** — `core_principle` entities with `altitude: principle` (`ent_08a79f9b5764191912ea57b3` Guarantees Before Reach; `ent_d1c9eace2a4d2c3d3bd9cf55` Process as Position).
- **Keystone** — `strategy` `altitude: keystone` (`ent_d2c4ce96bfdaa2d45c21292a`): the distrust-loop keystone + sustainer constraint.
- **Synthesis** — `strategy` `altitude: synthesis` (`ent_74785febb4598242dd8dccf3`): the through-line tying the segments together.

Retrieval: `retrieve_entities` on `strategy`, `core_principle`, and `life_tenets`, then filter on the `altitude` / `domain` fields **client-side** — the `filters` parameter is not honored for these fields, so a server-side filter will silently return everything.

### 0b. Classify the target's domain

Assign the target one or more domains from the controlled vocabulary used by the `domain` field:

`business | financial | health | family | mind | self | creative | swarm | gtm | product`

Classification is from the target's actual subject matter, not the channel it arrived on. State the classification explicitly in the report — it determines which frame loads, so a wrong call silently produces a misframed analysis. When a target spans domains, load all of them. When genuinely unclear, load the always-on frame only and say so in the report rather than guessing.

### 0c. Domain-conditional frame

Load `strategy` entities whose `domain` matches the classification (or is `all`). Prefer `altitude: domain_strategy` and `vertical` over `tactic` — tactics are instruments and rarely the right yardstick for judging content.

| Target domain | Load |
|---|---|
| `financial` | `ent_d90d0be13a4fd470136b848d` (financial strategy — runway, floor, sovereignty constraints) |
| `business` | `ent_2619e1e621d4b629c35ae28a` (value test), `ent_b0be169dc9cacd9b7e71e9eb` (strategic priorities) |
| `gtm` | `ent_5be85c01348841971d097272` (developer-release GTM) + `altitude: tactic` set when tactics are genuinely at issue |
| `swarm` | `ent_ad01623a1831efc522d23c41`, `ent_fb8d07e99a63027acf450dfb`, `ent_6f5512585e7628f550320865`, `ent_80364c3d30f0585a44456dd7` |
| `health`, `family`, `mind`, `self`, `creative` | `ent_99ee1fcf45cc546edea4680f` (personal-life verticals — V1 self/range, V2 health, V3 family, V4 mind, V5 creative) |
| `product` | the `repository` comparative set (the pre-existing behavior) |

Also load the domain's operating policy entities where they exist and bear on the target — e.g. `tax_profile` / `tax_preparer` for tax content, `payment_profile` for payment content, `task_policy` for workflow content, `brand_voice` for outward copy.

### 0d. Route the comparative lens

The repo comparison is now **conditional**, not universal:

- Target domain is `product`, `swarm`, `gtm`, or `business` → run the repo-comparative analysis as before. The empty-comparative-set hard stop applies.
- Target domain is `financial`, `health`, `family`, `mind`, `self`, or `creative` → **skip** the repo comparison. Judge against the domain strategy + always-on frame. Do not manufacture a competitive angle; note in the report that the comparative lens was not applicable.
- Mixed → run both, and keep the sections distinct.

### 0e. Frame-integrity rules

- **Never invent the frame.** If a domain has no strategy entity, say so explicitly in the report and judge against the always-on frame alone. Do not infer what the operator's financial (or health, or family) strategy "probably" is. A missing frame is a finding worth surfacing, not a gap to paper over.
- **Carry known-unresolved items forward.** Where a frame entity flags something as underived (e.g. the financial strategy's untouchable floor is explicitly not yet computed), surface that when a conclusion depends on it rather than assuming a value.
- **Figures in frame entities are as-of, not live.** Quantities recorded in a strategy (runway, burn, ACV) date from their elicitation. Re-derive before relying on one for a live decision, and label it as-of in the report.
- **Mission outranks strategy outranks tactic.** When a target scores well on a tactic but cuts against the mission or a tenet, that conflict IS the headline finding. Do not average the levels together.
- **Discarded missions are boundaries, not targets.** `ent_a969914f84b39ce8f272ffef` records missions deliberately not pursued. A target aligning with a discarded mission is out of scope by design — say so rather than scoring it as a fit.

### 0f. Positioning is a variable, not a constraint (competitive/partnership analyses)

Added 2026-08-01 from the QM analysis, where scoring Ateles against a framing the operator had already decided to abandon produced a phantom "high risk" verdict that was really a README edit.

Our own positioning is something we CONTROL. Never score our products against their current framing as though it were fixed — that imports a constraint which does not exist and converts a copy edit into a phantom threat. Instead:

- Score against the best REACHABLE positioning, then report the gap-to-close as work. "Reachable" means supported by capability that already exists and runs. The output of a competitive analysis is not a verdict; it is: here is the strongest defensible position, here is the distance from today, here is what closes it.
- Reachable is not aspirational. A position resting on shipped capability qualifies. A position resting on an open issue does not — that is inventing facts. When a forward-looking read is genuinely useful, label the finding as such and name the work it depends on.
- Steelman the comparator too. Score competitors at THEIR best reading. A finding that only survives against a competitor's worst reading is not a finding.
- Separate load-bearing commitments from tuning parameters. A limit a competitor could change in one commit (a cap, a default, a missing index) is not a durable contrast, and any argument built on it expires when they change it. A commitment that forecloses a capability — an identity model, a trust boundary, a storage granularity — is. Build positioning only on the latter; cite the former as evidence of a current default at most.
- Risk is per-product and per-kind. Split substitution risk (would a buyer choose them instead?) from architectural risk (can they close the gap by shipping?), and score each product separately. Where one product inherits its guarantees from another, their architectural risk shares a floor — a split verdict across that dependency is a contradiction and must be resolved, not recorded.

## Step T: Read the target

- Output documents are confidential and stored in the private docs submodule. Persistence of findings to Neotoma (Step P below) is **always** performed; opening public issues (Step I) is opt-in.
- **Resource Type Detection:** Command automatically detects if resource is a product/project (competitive/partnership analysis) or content/thought leadership (relevance analysis). This is orthogonal to Step 0b's *domain* classification: type selects the analysis template, domain selects the frame.
- Templates ensure consistent, thorough analysis across all assessments.
- For content/thought leadership, analysis focuses on extracting insights applicable to current repo rather than competitive positioning — and, per Step 0, on the operator's frame for the content's domain.
- **Web Scraper Integration:** ChatGPT and Twitter/X URLs are automatically handled via web scraper MCP server when configured (see MCP configuration).
- **Browser Tools Fallback:** Non-scraper URLs and search terms use browser tools for research.

## Step P: Persist findings to Neotoma (required, same turn)

After producing the markdown analysis document (the existing foundation-template output), persist a structured record to Neotoma in the **same turn** per the Neotoma MCP turn lifecycle and `[PROVENANCE]` rules. This applies regardless of resource type (competitive, partnership, relevance) and regardless of whether public issues are also opened.

### Entity-type reuse check (before first store in a fresh session)

Call `list_entity_types` with keywords `analysis`, `task`, `issue`, `finding`, `repository` to check for existing types. Reuse exact strings when present. Default types:

- `analysis` — the overall analysis (one per invocation). Subtype the analysis kind via a `kind` field rather than minting separate top-level types.
- `task` — Mark-internal follow-up actions extracted from the analysis.
- `proposed_github_issue` — drafted public issues for repo-touching tasks (same type as used by `/analyze-meeting`).
- `analysis_finding` — discrete findings inside the analysis (one entity per finding so they can be cross-referenced and aggregated independently). Reuse `finding`, `insight`, or similar if already present in the type registry.
- `repository` — never created here; only retrieved via `retrieve_entities` for the comparative scope.

### Retrieve first

- The Step 0 frame (mission, tenets, principles, keystone, synthesis, domain strategies). Already in context if Step 0 ran; its entity ids are recorded on the `analysis` below.
- All `repository` entities for the comparative scope — **only when Step 0d routed to the comparative lens** (paginated; cap at the full set unless the analysis explicitly narrows scope).
- Any existing `analysis` for the same target (idempotency — by `target_identifier` + `kind`). When one exists, prefer updating it (add observations) over creating a duplicate.
- Existing `task` and `proposed_github_issue` entities referring to the same target, to avoid duplicates.

### Store

Single `store` call when batchable. Entities (typical order):

1. `conversation` — current chat conversation (turn lifecycle).
2. `agent_message` — current user message, `turn_key: "{conversation_id}:{turn_id}"`.
3. `analysis` with fields:
   - `title` — short identifier (`<target> — <kind> analysis`).
   - `kind` — `competitive` | `partnership` | `relevance` | `alignment` | `mixed`. Use `alignment` when the analysis is purely against the operator's frame with no comparative leg (the normal case for personal-domain content).
   - `domain` — the Step 0b classification (one or more of `business | financial | health | family | mind | self | creative | swarm | gtm | product`).
   - `frame_entity_ids` — array of every frame entity loaded in Step 0 (always-on + domain-conditional). This is the audit trail for *what the analysis was judged against*; an analysis without it cannot be re-checked later.
   - `frame_gaps` — array of strings naming domains or considerations with no frame entity, and any frame item flagged unresolved (e.g. the untouchable floor). Empty array when none.
   - `comparative_lens_applied` — boolean; false when Step 0d skipped the repo comparison. When false, `repositories_compared_against` is an empty array and that is correct, not a degraded run.
   - `target_identifier` — canonical reference: URL, file path, repo name, product name. The idempotency key.
   - `target_type` — `product` | `repo` | `content` | `thought_leadership` | `mixed`.
   - `source_type` — `url` | `file` | `text` | `entity`.
   - `source_reference` — path, URL, or entity_id.
   - `report_path` — absolute path to the written markdown analysis (the foundation-template output).
   - `summary_bullets` — 3–5 highest-signal bullets (mirrors the report's headline section).
   - `repositories_compared_against` — array of `repository` entity_ids included in the comparison.
   - `competitive_section_text` — full competitive-analysis section verbatim (private; never expose in issues).
   - `partnership_section_text` — full partnership section verbatim (private; safe-ish but treated as private by default).
   - `relevance_section_text` — full relevance/insights section.
   - `task_descriptions` — array of strings, one per identified follow-up task (mirrors the `task` entities below).
   - `repo_touching_task_indices` — array of integers indexing into `task_descriptions` for tasks that involve repo work.
   - `pii_inventory` — object with `names`, `emails`, `customers`, `internal_projects`, `other`. Drives redaction in Step I.
   - `data_source` — e.g. `analyze.skill {timestamp} target=<…>`.
4. One `task` per identified follow-up action, with `description`, `due_date?`, `status: open`, `source: analysis`, `repo?` (when the task touches a specific repo).
5. One `analysis_finding` per discrete finding (a finding is an atomic claim or observation worth surfacing independently — typically 3–10 per analysis). Fields: `claim`, `evidence`, `confidence` (`high`|`medium`|`low`), `kind` (`competitive`|`partnership`|`relevance`|`alignment`|`market`|`technology`|`other`), plus:
   - `judged_against` — array of frame entity_ids this finding is judged against (subset of the analysis's `frame_entity_ids`). A finding asserting alignment or misalignment MUST name the specific artifact it is measured against; "aligns with the mission" without the mission's entity id is not a finding, it is an impression.
   - `altitude` — the highest level the finding engages: `mission` | `tenet` | `principle` | `keystone` | `domain_strategy` | `vertical` | `tactic`. Drives ordering in the report: mission- and tenet-level findings lead.
   - `direction` — `supports` | `conflicts` | `neutral`. A `conflicts` finding at `mission` or `tenet` altitude is always surfaced in the headline regardless of confidence.
6. One `proposed_github_issue` per repo-touching task that warrants a public issue (see Step I for the redaction filter). Fields:
   - `repo` (`owner/repo`), `title`, `labels`, `body_redacted`, `confidence`, `backed_by_task_index`, `competitive_content_stripped` (boolean — true iff at least one competitive sentence was redacted), `opened_url` (null until Step I runs).

Attach the source artifact (URL scrape payload, file content) via the combined store's `file_path` / `file_content` + `mime_type` so the raw artifact is preserved per `[PROVENANCE]`.

### Relationships

Batch in the same `store` call via `relationships`:

- `PART_OF`: `agent_message` → `conversation`.
- `REFERS_TO`: `agent_message` → `analysis`.
- `REFERS_TO`: each `task` → `analysis` (and to the relevant `repository` when the task is repo-scoped).
- `REFERS_TO`: each `analysis_finding` → `analysis`, AND → each frame entity in its `judged_against`.
- `REFERS_TO`: `analysis` → each frame entity in `frame_entity_ids` (mission, tenets, principles, keystone, synthesis, domain strategies). This makes the graph answer "what has been analyzed against my financial strategy?" — the query the hierarchy exists to support.
- `REFERS_TO`: each `proposed_github_issue` → `analysis` AND to the backing `task`.
- `REFERS_TO`: `analysis` → each `repository` in `repositories_compared_against` (batched; if the comparison set exceeds ~25, link only the repos cited in the report body and keep the full id list inside `repositories_compared_against`).

### Idempotency

- Turn idempotency key: `conversation-{conversation_id}-{turn_id}-analyze-{timestamp_ms}`.
- Per-analysis idempotency key: `analysis-<sha256(target_identifier + kind)[:12]>`. Lets reruns on the same target update the existing entity rather than duplicating.

## Step I: Open public issues for repo-touching tasks (opt-in)

Default is **off** — issues stage as `proposed_github_issue` entities only. Opening real issues is enabled by:
- `--open-issues` flag on the `/analyze` invocation, OR
- `ANALYZE_OPEN_GH_ISSUES=1` in env.

When opt-in is active, for each `proposed_github_issue` whose `repo` is in the allowlist:

### Allowlist

Allowlisted repos default to the union of:
- `markmhendrickson/neotoma`
- `markmhendrickson/personal`
- Any `repository` entity in Neotoma with `is_public: true` AND `owner: markmhendrickson` (when that field is populated).

Override via `ANALYZE_ALLOWED_REPOS` env (comma-separated `owner/repo`). Repos outside the allowlist stay as drafts and the report notes `_Out-of-scope repo: <name> — issue not opened._`.

### Redaction (mandatory before any public issue body)

Before opening any issue, the body MUST pass these redactions. A draft that fails any check is **demoted** to an internal `task` (not opened) and noted in the report.

1. **Competitive analysis stripped.** Remove all sentences that reference or compare to other repos / products / vendors:
   - Strip explicit mentions of comparator names (e.g. `Mem0`, `OpenAI Memory`, `Neotoma vs X`, `unlike Y`, `competitive with Z`).
   - Strip relative judgments ("we lead on X", "they're ahead on Y", "they don't yet support Z").
   - Strip framing language that exposes our positioning ("our wedge", "our differentiation", "our moat").
   - Keep only the *neutral problem statement* and the *acceptance criteria* phrased as a feature/bug request — the issue should read like a fresh user request, not an internal strategy memo.
   - Mark `competitive_content_stripped: true` on the stored `proposed_github_issue` entity when any of the above triggered.
2. **PII scrubbed** (same rules as `/analyze-meeting` Step 3):
   - Participant / customer names → roles (`an evaluator`, `a customer in <vertical>`).
   - Emails / phone numbers → removed (rewrite the sentence, never `[redacted]` mid-sentence).
   - Internal URLs / dashboards / prod links → removed.
   - Internal project names not already published → generalized.
3. **Source attribution.** Issue body ends with: `Surfaced via internal analysis on YYYY-MM-DD; full context kept privately.` Never link the analysis report or the source URL publicly.

### Open the issue

- Call the GitHub MCP `issue_write` (create) with `owner`, `repo`, `title`, `body` (redacted), `labels`.
- Capture the returned issue URL into the `proposed_github_issue` entity's `opened_url` field via a follow-up narrow store call.
- On failure: leave `opened_url` null and record the error in `open_error`. Continue with remaining drafts.

When opt-in is **off**: issues stay as drafts. The report surfaces the count and titles; nothing is published.

## Step S: Surface to the user

Reply with:
- One-line headline (e.g. `Analysis: <target> — <kind> — N findings, M follow-up tasks, K proposed issues.`).
- **Frame** — one line naming the domain classification and the artifacts judged against, e.g. `Framed against: mission (trust-hinged staff), 8 tenets, keystone, financial strategy. Domain: financial. Comparative lens: not applicable.` Any `frame_gaps` are stated here, not buried.
- **Mission/tenet conflicts first** — any `direction: conflicts` finding at `mission` or `tenet` altitude leads the findings, before the top-3 below.
- Top 3 findings (verbatim from the report's headline bullets).
- Follow-up tasks — short list with repo flag where applicable.
- Proposed issues — one line per issue: `<owner/repo>: <title> — <opened-URL | draft>`. Mark `competitive_content_stripped: true` ones with a `[stripped]` tag.
- Absolute report path.
- `analysis` entity id + counts of created `task` / `analysis_finding` / `proposed_github_issue` entities.

Render the `Neotoma` section per the `[COMMUNICATION & DISPLAY]` display rule (created and retrieved entities).

## Behavior rules

- **Framing is non-optional.** Step 0 runs on every `/analyze` invocation, before the target is read in depth. An analysis that does not name what it was judged against is not a valid output of this skill. If Neotoma is unreachable, fail loudly — do not fall back to an unframed generic assessment.
- **Never invent the frame.** A missing domain strategy is reported as a gap in `frame_gaps`, never inferred, reconstructed from adjacent prose, or filled with a plausible-sounding substitute. Judging financial content against a financial strategy you made up is worse than judging it against the mission alone.
- **Persistence is non-optional.** Step P runs on every `/analyze` invocation. If Neotoma is unreachable, fail loudly with the error rather than silently writing only the markdown report — partial states create stale graphs.
- **Competitive content never leaks.** Any sentence that compares our position to another repo / product / vendor is stripped before a public issue body is generated. Better to demote to internal task than to leak. When demoted, the report notes `_Demoted: competitive content could not be cleanly stripped._`.
- **No invented findings.** Every `analysis_finding` traces to specific evidence — a verbatim quote from the source, an observed code pattern, a measured metric. Speculation is labeled `confidence: low` and flagged in the report.
- **Issues opt-in.** Default is staging, not opening. The skill writes drafts and stops. The user opts in explicitly per run.
- **Reuse repositories.** Never create `repository` entities here — only retrieve. If the comparative set is empty **and Step 0d routed to the comparative lens**, prompt the user to run `execution/scripts/sync_repos_to_neotoma.py` first; do not proceed with a degraded comparison. When Step 0d skipped the comparative lens, an empty set is expected and the analysis proceeds normally.
- **Stable shape.** Sections with no content render as `_None._` in the report AND as empty arrays in the stored entities, so cross-analysis queries remain reliable.
- **Backfill-friendly.** When invoked as part of a batch backfill (`ANALYZE_BACKFILL=1` in env, or via `execution/scripts/backfill_analyze_private_docs.py`), skip the user-facing reply formatting and emit a single-line JSON status (`{"target": ..., "analysis_entity_id": ..., "tasks": N, "findings": N, "issues_drafted": N}`) so the driver can aggregate progress.

## Out of scope

- Sending public messages / posts about the analysis — kept private.
- Auto-publishing analysis reports — output documents stay in the private docs submodule.
- Modifying the comparator repos — they are read-only inputs to the comparison.
