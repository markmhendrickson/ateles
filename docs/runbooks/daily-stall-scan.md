# Daily stall scan

**Design basis:** [Work model](../foundation/work_model.md) (owned work and
operator approvals), [failure posture](../foundation/failure_posture.md)
(unknown outcomes stay visible).

The coordinator runs `python execution/scripts/daily_stall_scan.py` in its first
heartbeat after 08:00 Europe/Madrid, once per Madrid calendar day. The
coordinator follows up with the `owner=` on each finding line and records that
follow-up in its ordinary task workflow. Every finding, summaries included, has
an `owner=`. For `owner=unknown` the coordinator assigns one. Zero-count lines
only provide scan context. The script does not wake owners or schedule itself.

Configure `NEOTOMA_BASE_URL`, `NEOTOMA_PROD_BASE_URL`, `NEOTOMA_BEARER_TOKEN` and
`ATELES_STALL_REPOS` (comma-separated `owner/repo` names) in the coordinator's
existing environment. `NEOTOMA_PROD_BASE_URL` names the production server. The two
addresses must be the same, or the scan ends before it sends the token. The existing `gh` login must have read access to those
repositories. The Fly ledger uses `APIS_FLY_LEDGER_FILE` when configured, and
otherwise the runner's default ledger path. Configure
`ATELES_STALL_PROBE_TASK` to a task known to be stalled; if all results are
empty, the scan reads that task directly and refuses to report an unverified
zero. Replace the probe when its stall is resolved.

Neotoma reads go through the shared client in `lib/capabilities`, which never
follows a redirect, so the token reaches only the configured host. They use
pages of 200, one page request at a time, and a query may match at most 6,000
rows. Rows come in ID order and each page starts with the last row of the page
before it. If that row has moved, the total has changed or a row no longer
carries the values asked for, the scan reads the query again, three tries in
all, and then fails. A row that changes during the
read may be left out; the change is itself an observation, so it is not
stalled. A row without an ID or a readable snapshot ends the scan. Checkpoint
records are queried in groups of up to 200 held task IDs and goal IDs. It flags
a task in `held` or `awaiting_approval` when an approved
checkpoint names that task or a goal ID on the task record. All records for those
tasks and goals are read, whatever their status, and one without a readable
status ends the scan. Goals reached only
through a planning link are not checked yet. `blocked` tasks are not treated as
approval holds.

High or urgent open tasks quiet for 48 hours through 7 days get one line each.
Older tasks get one count and oldest ID per owner; unowned tasks get one count
line. Open, non-draft pull requests follow the same windows, using only the list
page's `updated_at` time. A push, review comment, or other comment moves that
time. Older pull requests get one count and oldest ID per author.

The Fly ledger reports `launching` receipts older than six hours and receipts
with `no_changes`, `not_delivered`, `push_failed`, `pr_failed`, `clone_failed`,
`no_time`, or `unknown` outcomes. Recent receipts get one line each; those
older than seven days get one count and oldest key per owner. The owner comes
from an already read task record when available, otherwise it is `ateles dev`. Receipt times are
Unix seconds. The scan takes a fresh time after reading the ledger; receipt
times up to five minutes after that instant have age zero. Later or nonnumeric
times and every unknown status make the result unknown.

A task is found by its stored priority and status, so a task whose priority or
status is missing or misspelled is not in this report.

Every section without findings prints `0, checked N rows`. An entirely empty
report still requires the known stalled task probe. GitHub lists are capped at
four pages. Every pull request needs a number, a draft state, an update time and an
author, and every receipt a known status and a time. A cap, malformed result, failed read, missing Fly ledger, or scan
lasting more than five minutes exits nonzero without a partial report.
