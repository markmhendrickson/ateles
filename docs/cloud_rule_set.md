# The cloud rule set

A job that runs on a Fly runner does not get the full block of standing rules that a local run gets.
It gets a short, reviewed list of 14 rules, picked by name, from
`lib/daemon_runtime/cloud_rule_set.json`. This page says what that means for the people who run and
change it.

## What happens

When the dispatcher builds a Fly job, `fly_runner.build_job` swaps the full rule block out of the job's
system prompt (and argv or stdin, whichever carries it) for the short list. It then refuses to send the
job to Fly unless the full block is provably gone and no rule outside the list is named anywhere in the
job. A refused job is not sent to Fly. Where local fallback is allowed it runs on the Mac with the full
rules; in cloud-only mode it is refused outright. Local runs are unchanged.

## What a cloud job loses

Measured on the real rules (read-only): every Fly-eligible role carries 83 rules locally (85 or 86 for
three roles, which have role-specific extras), about 167,000 characters. After the swap each role gets
the same 14 condensed rules, about 13,600 characters. Role-specific rules are dropped, and so
are rules that only make sense in an operator session (reporting format, workboard upkeep, restart
authority). The real swap was run on all 16 roles' actual rule blocks and passed.

The list keeps what a remote job must obey: no sending, publishing, merging or deploying; no credential
handling; verify before asserting; care with third-party data; public-writing safeguards; review and gate
discipline. A rule that reads as leave to act (file an issue, waive a gate, ask for consent mid-run) is
written as "a cloud job does not do that; stop and report". A cloud job still posts the pull request or
review verdict its task names.

## The rules on the list

| # | entry | source policy | applies when |
|---|---|---|---|
| 1 | `target_the_right_memory_instance` | `ent_5ab7c7d95cd0469fb958030b` | reading or writing the operator's memory store, or deciding which instance to use |
| 2 | `record_state_changes_not_turns` | `ent_cc109b186805de3d5e141eca` | a job has memory-store tools and something changed |
| 3 | `verify_before_asserting` | `ent_c002957e2c25f392710c2f30` | about to assert a fact, finding, absence or outcome |
| 4 | `store_records_carefully` | `ent_c9762b62e4b899b47bfe08bb` | storing or retrieving records in the memory store, or receiving, downloading or producing a file or document |
| 5 | `third_party_personal_data` | `ent_c1f1be69e0bffc78d31c4067` | storing or using data about third parties |
| 6 | `public_writing_safeguards` | `ent_e774dddc392478472c3a84c6` | writing anything public, filing an issue, or handing over a command |
| 7 | `credentials_and_tool_setup` | `ent_663888501a290e9aaf60270c` | about to handle a credential or change a tool's setup |
| 8 | `git_and_code_change_conduct` | `ent_61ce86d05b55dcecf60f56f4` | committing, branching, opening a pull request or changing code |
| 9 | `verification_discipline` | `ent_0f5e4724f6bb8e60d1e65cc0` | building or reviewing code |
| 10 | `where_and_which_lens_reviews_run` | `ent_161873dfe2a269554d60187f` | running a lens review of a pull request |
| 11 | `review_gate_owner_duties` | `ent_bf7732d200868ea64d5e8182` | owning a review gate on a pull request |
| 12 | `merge_deploy_and_gate_limits` | `ent_0bff93a0c9bb449290b211f6` | reviewing or changing work that touches merges, releases, deploys, gates, or when a build, test or check fails |
| 13 | `primary_sources_before_negatives` | `ent_1268eaa4229508046a68455b` | asserting something external is absent, citing a source, or describing a person |
| 14 | `software_work_gates` | `ent_d0f1a840e549b3b299f62397` | building, reviewing or changing software |

Entries are condensed paraphrases, not copies. Cloud-only restriction sentences (what a remote job does
not do) appear in `credentials_and_tool_setup`, `merge_deploy_and_gate_limits`, `software_work_gates`,
`store_records_carefully`, `third_party_personal_data`, `public_writing_safeguards`,
`target_the_right_memory_instance` and `where_and_which_lens_reviews_run`; they restrict, and do not
appear in the canonical rule text.

## What it does not do

- It limits what the job is shown, not what it can read. A job given Neotoma tools can still read the
  canonical rules there. The tool grant is the real limit.
- It is a condensation, so it can drift. When a listed rule changes in Neotoma, local runs follow at
  once and cloud jobs keep the reviewed wording until the entry is refreshed. The check below catches a
  change to a listed rule; it cannot see a new canonical rule that should have been added.
- The hash in each entry catches accidental edits only, since it lives in the same file. The reviewed
  pull request is the control.
- Nothing runs the drift check on a schedule. It is a duty of the owner, not a mechanism.

## Drift check

```bash
set -a; source ~/.config/neotoma/.env; set +a
python3 execution/scripts/check_cloud_rule_set.py
```

The first line names the Neotoma host the check read, so a wrong instance is visible. Then one line per
entry: `ok`; `drift` (the canonical rule changed since the entry was written); `retired` (the policy is
no longer live); `missing` (Neotoma has no such policy, or the token's scope cannot see it). Each non-ok
line says what to do next. The check is read-only and prints no rule text. Exit 0 means every entry
matches, 1 means at least one does not, 2 means the check could not run.

**Owner and trigger.** The Platform lead owns the list. Run the check before every release of the
dispatcher, whenever a rule on the list is edited in Neotoma, and weekly while Fly runs are enabled.
A drift result is a task on the swarm plan, not a silent fix.

## Refreshing an entry

1. Read the changed canonical rule.
2. Re-condense the entry by hand in `cloud_rule_set.json`, keeping it public-safe (no names, figures,
   paths or instance detail) and written as what a cloud job does or does not do.
3. Record the new hashes:
   ```bash
   set -a; source ~/.config/neotoma/.env; set +a
   python3 execution/scripts/check_cloud_rule_set.py --accept-canonical <entry name>
   ```
   This reads the live policy for that entry, stores its hash as the one the entry was condensed from,
   and recomputes every entry hash. For an edit with no change to the canonical rule, use `--rehash`.
   Neither judges the wording; the reviewed pull request does.
4. Open a pull request. A change to this file touches rule text, so it takes the full lens panel.
5. Merging to main deploys, so it also needs the operator's go.

## When a job is refused

The message says what was found and where (system prompt, `argv[n]` or input), names the rule where one
is at fault, and ends with what to do. Common causes:

| Message says | Fix |
|---|---|
| `does not match its reviewed hash` | Restore the reviewed file from main, or review the change and run `--rehash` |
| `cannot be read` | The rule file is missing or not valid JSON; restore it |
| `names a rule outside the cloud rule set` | The job's input carries a foreign rule line; find where the job picked up a full rule block |
| `still carries the full rule block heading` | The job's own text quotes the block heading (for example a review of the rule renderer); run it locally |
| `part of the full rule block is still in the job` | The swap missed a copy; the job cannot go to Fly until fixed |
